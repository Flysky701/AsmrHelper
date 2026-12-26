"""Infer natural utterance boundaries from the guide and independent ASR observations."""
from __future__ import annotations

from difflib import SequenceMatcher
import re
import unicodedata

import numpy as np
from scipy import ndimage

from .analysis_audio import highpass, db
from .common import SR, LANGUAGES, clean_text


def key_text(t:str)->str:
    # Japanese transcribers frequently alternate between the two kana scripts.
    # Preserve voicing and small kana. Long-vowel marks are unreliable in ASMR.
    return "".join(chr(ord(c)-96) if "ァ"<=c<="ヶ" else c
                   for c in unicodedata.normalize("NFKC",t.casefold()) if c.isalnum() and c!="ー")


def agreement(x,y):
    a,b=key_text(x),key_text(y)
    return SequenceMatcher(None,a,b,autojunk=False).ratio() if a and b else 0.


def _word_time(word):
    # Whisper often assigns a silence to the *start* of the following token.
    a,b=word["start"],word["end"]
    return float(b-min(.12,max(0,b-a)*.36))


def _level(y):
    hop=SR//100
    a=highpass(y,175).astype("f8")
    if len(a)%hop:
        a=np.pad(a,((0,hop-len(a)%hop),(0,0)))
    power=(a.reshape(-1,hop,2)**2).mean(axis=1)
    return db(ndimage.uniform_filter1d(power,3,axis=0,mode="nearest"))


def _runs(mask):
    edges=np.flatnonzero(np.diff(np.r_[0,np.asarray(mask,dtype="i1"),0]))
    return [(int(a),int(b)) for a,b in edges.reshape(-1,2)]


def _split(lo,hi,level,words):
    while hi-lo>705:
        points=[round(100*w["end"]) for w in words if lo+270<=100*w["end"]<=lo+635]
        choices=np.asarray(points if points else list(range(lo+340,lo+610)))
        envelope=ndimage.minimum_filter1d(level,size=9)
        anchor=choices[np.argmin(envelope[choices]+np.abs(choices-lo-505)*.035)]
        edge=int(anchor-5+np.argmin(level[anchor-5:anchor+6]))
        yield lo,edge
        lo=edge
    yield lo,hi


def regions(guide:np.ndarray,whisper:dict) -> list[dict]:
    if guide.ndim!=2 or guide.shape[1]!=2 or not np.isfinite(guide).all():
        raise ValueError("Expected finite stereo guide")
    if len(guide)<SR//10 or abs(guide).max()<1.e-6:
        return []
    words=whisper.get("words",[])
    lr=_level(guide)
    level=lr.max(axis=1)
    floor,peak=np.percentile(level,[12,96])
    ref=max(peak,level.max()-17)
    threshold=max(-100.,min(ref-12,max(ref-27,floor+9)))
    active=level>threshold
    mask=ndimage.binary_closing(active,np.ones(9),border_value=1)
    sounds=[(a,b) for a,b in _runs(mask)
            if b-a>=5 and (level[a:b].max()>threshold+3 or b-a>12)]
    merged=[]
    for a,b in sounds:
        if merged:
            c,d=merged[-1]
            side1=np.median(lr[max(c,d-25):d,0]-lr[max(c,d-25):d,1])
            side2=np.median(lr[a:min(a+25,b),0]-lr[a:min(a+25,b),1])
            switch=(abs(side1)>5 and abs(side2)>5 and side1*side2<0)
            if a-d<= (15 if switch else 46):
                merged[-1]=(c,b)
                continue
        merged.append((a,b))
    spans=[pair for a,b in merged if b-a>=12 for pair in _split(a,b,level,words)]
    if not spans:
        return []
    bins=[[] for _ in spans]
    for w in words:
        t=100*_word_time(w)
        dist=[max(a-t,t-b,0) for a,b in spans]
        j=int(np.argmin(dist))
        if dist[j]<=43:
            bins[j].append(w)
    output=[]
    duration=len(guide)/SR
    for ix,((a,b),group) in enumerate(zip(spans,bins,strict=True)):
        left=(spans[ix-1][1]+a)//2 if ix else 0
        right=(spans[ix+1][0]+b)//2 if ix+1<len(spans) else len(level)
        # A breath followed by a linguistic phrase can form one island. If a
        # long leading gap agrees with ASR, keep the preceding breath outside.
        if group:
            onset=group[0]["start"]*100
            end=group[-1]["end"]*100
            gaps=_runs(~active[a:b])
            for u,v in gaps:
                if v-u>=17 and u>=12 and a+v<=onset+8 and a+v<=100*_word_time(group[0]):
                    left=max(left,a+(u+v)//2)
            for u,v in gaps:
                if v-u>=17 and a+u>=end-4 and b-(a+v)>10:
                    right=min(right,a+(u+v)//2)
        start=max(left,a)
        stop=min(right,b)
        within=np.flatnonzero(active[start:stop])
        if not len(within):
            continue
        first=start+int(within[0])
        last=start+int(within[-1])+1
        if last-first<9:
            continue
        start=max(left,first-9)
        stop=min(right,last+13)
        speech_start=first/100
        speech_end=min(duration,last/100)
        centered=lr[first:last][active[first:last]]
        ld=float(np.median(centered[:,0]-centered[:,1]))
        text=clean_text("".join(w["text"] for w in group))
        conf=[float(w["confidence"]) for w in group if w.get("confidence") is not None]
        output.append(dict(key=f"s{len(output):04}",start=start/100,end=min(duration,stop/100),
            speech_start=speech_start,speech_end=speech_end,ild_db=round(ld,3),
            audible_s=round(len(centered)/100,3),threshold_db=round(float(threshold),2),
            peak_db=round(float(centered.max()),3),
            whisper_text=text,word_confidence=round(float(np.mean(conf)),5) if conf else None))
    return output


def _script(t,language):
    return clean_text(t) if language not in ("zh","ja") else re.sub(r"\s+","",t)


def _project(regions, transcript, language):
    """Transfer reliable transcript corrections using complete words across pauses.

    Global ASR timing cannot reliably delimit quiet breaths. Project its *text*
    only onto utterances with independent word-level evidence.
    """
    pieces=[key_text(r["whisper_text"]) for r in regions]
    a="".join(pieces)
    tokens=[w["text"].strip() for w in transcript["words"] if key_text(w["text"])]
    b="".join(key_text(t) for t in tokens)
    seq=SequenceMatcher(None,a,b,autojunk=False)
    aligned=[""]*len(pieces)
    if not a or not b or seq.ratio()<.60:
        return aligned
    anchors={}
    for op,i,j,u,v in seq.get_opcodes():
        if op in {"insert","delete"}:
            continue
        for k in range(i,j+1):
            anchors[k]=u+(k-i)*(v-u)/(j-i)
    boundaries=np.cumsum([0]+[len(t) for t in pieces])
    points=np.interp(boundaries,list(anchors.keys()),list(anchors.values()))
    points[0],points[-1]=0,len(b)
    off=0
    for token in tokens:
        size=len(key_text(token))
        pos=int(np.searchsorted(points,off+.5*size,side="right")-1)
        if 0<=pos<len(pieces) and pieces[pos]:
            aligned[pos]+=" "+token
        off+=size
    return [_script(s,language) for s in aligned]


def language_for(requested,whisper,views):
    if requested in LANGUAGES:
        return requested
    languages={name.lower():k for k,name in LANGUAGES.items()}
    ballots=[languages.get(v.get("language","").lower()) for v in views.values() if v.get("text")]
    if whisper.get("language") in LANGUAGES and whisper.get("text"):
        ballots.extend([whisper["language"]]*2)
    codes=[x for x in ballots if x in LANGUAGES]
    return max(codes,key=codes.count) if codes else None


def _timed_text(r,v,lang):
    here=[]
    for word in v.get("words",[]):
        if word["end"]-word["start"]>2.2:
            continue
        t=word["start"]+.37*(word["end"]-word["start"])
        if r["start"]-.10<=t<=r["end"]+.065:
            here.append(word["text"])
    return _script(" ".join(here),lang)


def _vocalization(t):
    s=key_text(t)
    # Preserve non-lexical sounds. Do not filter spoken acknowledgements by length.
    return not s or bool(re.fullmatch(r"(?:[ふフウうハはぁあァっッぇへんンヒひホほフー]{1,8}|h+a+h*a*|heh+|hmm+|mh+m*|uhh+|ahaha+|eh+|oh+)",s))


def _degenerate(t):
    cleaned=key_text(t)
    return len(cleaned)>9 and re.search(r"(.{1,8})\1{4,}",cleaned) is not None


def _vad_overlap(r, whisper):
    a,b=r["speech_start"],r["speech_end"]
    coverages=[]
    for channel in ("vad","source_vad"):
        spans=whisper.get(channel,[])
        overlap=sum(max(0.,min(b,t["end"])-max(a,t["start"])) for t in spans)
        coverages.append(min(1.,overlap/max(1e-6,b-a)))
    return max(coverages)


def sparse_conflict(whisper,views):
    """Flag long single-system transcripts over near-empty independent decodes.

    A forced-language recognizer can invent confident sentences on breathing,
    and another decoder can yield a short acknowledgement on the same noise.
    This check uses no phrase blacklist. Local and temporal support can still
    recover genuinely spoken words in the recording.
    """
    source=whisper.get("text","")
    others=[v.get("text","") for v in views.values() if not v.get("error")]
    if len(others)<2 or len(key_text(source))<4:
        return False
    ratio=max(len(key_text(t)) for t in others)/len(key_text(source))
    return ratio<.35 and max(agreement(source,t) for t in others)<.33


def resolve(regions:list[dict],whisper:dict,views:dict,local:dict,lang:str):
    """Return one conservative read or an explicit protected/unclear decision per region."""
    projections={k:_project(regions,v,lang) for k,v in views.items() if v.get("words")}
    sparse=sparse_conflict(whisper,views)
    result=[]
    for j,r in enumerate(regions):
        raw=clean_text(r["whisper_text"])
        isolated=clean_text(local.get(r["key"],{}).get("text",""))
        projected=[a[j] for a in projections.values() if a[j]]
        timed=[_timed_text(r,v,lang) for v in views.values()]
        timed=[t for t in timed if t]
        global_words=projected or timed
        def vote(s,candidates):
            return float(np.mean([agreement(s,k) for k in candidates])) if candidates else 0.
        def score(s):
            base=(.34 if projected else .50)*agreement(s,raw)
            trust=.47 if projected else .22
            return min(1.,base+trust*vote(s,global_words)+.19*agreement(s,isolated)+.03*vote(s,timed))
        candidates=[t for t in dict.fromkeys([raw,*global_words,isolated]) if key_text(t) and not _degenerate(t)]
        chosen=max(candidates,key=score,default="")
        support=max([agreement(isolated,t) for t in timed],default=0.)
        vad=_vad_overlap(r,whisper)
        # A local forced decoder will often invent a word in a breath. A single
        # unconstrained local prediction consequently never opens a new edit.
        reason=""
        status="speech"
        if (sparse and not projected and vad<.10
                and (not key_text(raw) or max(agreement(raw,isolated),vote(raw,timed))<.42)):
            chosen=""
            status,reason="protected","no_word_consensus"
        elif not key_text(raw) and (support<.60 or not key_text(isolated)):
            chosen=""
            status,reason="protected","no_independent_words"
        elif not chosen or _vocalization(chosen):
            status,reason="protected","vocalization"
        elif not key_text(raw) and len(key_text(chosen))<2:
            status,reason="protected","unconfirmed_interjection"
        elif len(key_text(chosen))>max(7,32*(r["end"]-r["start"])):
            status,reason="unclear","improbable_character_rate"
        elif not projected and agreement(raw,isolated)<.18 and vote(raw,timed)<.16 and (r["word_confidence"] or 0)<.36:
            status,reason="unclear","weak_asr_agreement"
        elif _degenerate(raw) and not projected:
            status,reason="unclear","asr_repetition"
        elif not projected and raw and agreement(raw,isolated)<.36 and vote(raw,timed)<.36:
            reason="asr_disagreement"
        # If only the forced aligner changed a word in a long silence, defer to local evidence.
        if status=="speech" and raw and chosen!=raw and agreement(raw,isolated)>.49 and agreement(chosen,isolated)<.28:
            chosen=raw
        # Projection can pull a neighbour into a confidently transcribed short
        # word. A second decoder's agreement with itself is not another vote.
        if (status=="speech" and raw and chosen!=raw and (r["word_confidence"] or 0)>=.9
                and agreement(raw,chosen)<.40 and vote(raw,timed)<.30):
            chosen=raw
            reason="asr_disagreement"
        if status=="speech" and score(chosen)<.52:
            reason="asr_disagreement"
        result.append({**r,"source_text":chosen,"status":status,"reason":reason,
                       "evidence":{"whisper":raw,"local":isolated,"aligned":timed,
                       "projected":projected,"confidence":round(score(chosen),4),
                       "vad_overlap":round(vad,4),"sparse_conflict":sparse}})
    return result
