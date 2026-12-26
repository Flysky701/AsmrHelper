"""Automatic voice references, inference requests and candidate verification."""
from __future__ import annotations

from pathlib import Path
import time

import numpy as np

from .analysis_audio import link
from .cadence import adjust, landmarks, placement
from .common import SR, seed_for, save_audio, sha, sound
from .fit import trim_synthetic_padding, fit_candidate
from .generate import delivery
from .interruptions import measure_pauses, compare_pauses
from .prosody import analyze_prosody
from .reference import make_reference
from .scoring import evaluate
from .speech_body import adjust_body, compare_body, speech_body
from .translate import units

BACKEND={
    "direct":"generate", "compact":"generate", "natural":"generate",
    "continuation":"generate", "qwen_icl":"qwen_voice", "omni_icl":"omni",
    "omni_room":"omni","plain":"generate",
    "omni_zh":"omni","omni_join":"omni","omni_dual":"omni",
}


def prepare(clip,root:Path,config):
    """Collect data for synthesis without editing the original or inventing missing words."""
    x=sound(Path(clip["source"]))
    guide=sound(Path(clip["guide"]))
    near=link(guide)
    if len(near)!=len(x):
        raise ValueError("Mismatched source and guide timeline")
    for c in clip["cues"]:
        c.update(chosen=None,translation=None,candidates=[])
        if c["status"]!="speech":
            continue
        line=c.get("line")
        if not line or not line["text"]:
            # Protect vocalizations. An unexplained missing translation is a recorded failure.
            if line and line["intent"]=="sound" and len(c["source_text"])<=5:
                c.update(status="protected",reason="nonverbal_estimate")
            else:
                c.update(status="failed",reason="translation_unclear")
            continue
        lo,hi=[round(c[k]*SR) for k in ("speech_start","speech_end")]
        prompt=near[lo:hi].copy()
        level=np.max(abs(prompt))
        if not np.isfinite(level) or level<1e-7 or len(prompt)<SR//10:
            c.update(status="failed",reason="no_reference")
            continue
        c["prosody"]=analyze_prosody(prompt,SR)
        if config.get("cadence"):
            c["landmarks"]=landmarks(prompt,SR)
            c["speech_body"]=speech_body(prompt,SR)
            c["pauses"]=measure_pauses(prompt,SR)
        c["slot_frames"]=round(c["end"]*SR)-round(c["start"]*SR)
        c["duration"]=len(prompt)/SR
        d=root/"refs"/clip["id"]/c["key"]
        c["prompt_audio"]=str(d/"utterance.wav")
        save_audio(d/"utterance.wav",prompt*(.75/level))
        c["refs"]=[]
        for alternate in [0,1]:
            wav,meta=make_reference(x,guide,SR,c,variant=alternate)
            p=d/f"voice{alternate}.wav"
            save_audio(p,wav)
            c["refs"].append(dict(path=str(p),file_sha256=sha(p),meta=meta))


def generate_task(clip,cue,index,root:Path,config):
    line=cue["line"]
    a,b=line["text"],line["short"]
    routes=config.get("routes") or ("direct","continuation","compact","natural")
    strategy=routes[index%len(routes)]
    variant=int(strategy in ("compact","natural","plain"))
    target=config["target"]
    short=strategy=="compact" or (strategy not in ("direct","natural") and units(a,target)>line["budget"])
    text=b if short else a
    density=units(text,target)/line["budget"]
    style=delivery(cue["prosody"],line["intent"],density=density,retry=strategy=="compact" or index>=len(routes))
    if strategy in ("natural","plain"):
        style=""
    key=f"{clip['id']}_{cue['key']}_t{index:02d}"
    seed=seed_for(config["seed"],clip["sha256"],cue["speech_start"],index,target)
    out=root/"takes"/clip["id"]/(cue["key"]+f"_{index:02d}.wav")
    ref=cue["refs"][variant]
    ckey=cue["key"]
    seconds=cue["duration"]
    if strategy=="omni_room":
        # Use only the existing edit margins. Never move an adjacent trigger.
        # The decoder rounds down to whole codec frames.
        seconds=min(cue["slot_frames"]/SR, seconds + min(.150, .06*seconds + .060))
    return dict(key=key,cue=ckey,clip=clip["id"],seed=seed,target=target,text=text,
                output=str(out),strategy=strategy,style=style,reference=ref["path"],
                reference_hash=ref["file_sha256"],prompt_audio=cue["prompt_audio"],
                prompt_text=line.get("source") or cue["source_text"],speech_s=seconds,index=index,
                cfg={"compact":2.15,"continuation":2.05,"natural":1.8,"plain":1.8}.get(strategy,1.95))


def requests(clips,root,config,indices,*,retry=False):
    tasks=[generate_task(row,c,i,root,config) for row in clips for c in row["cues"]
            if c["status"]=="speech" and (not retry or need_retry(c,config)) for i in indices]
    from .primer import attach
    attach(clips,tasks,root)
    return tasks


def need_retry(cue,config):
    return not any(v.get("accepted") and v["score"]>=config.get("retry_score",.80)
                   for v in cue.get("candidates",[]))


def verification_tasks(generated,requests,config):
    """ASR is done on complete untouched generated takes, prior to any editing or mixing."""
    by_clip={}
    for req in requests:
        result=generated[req["key"]]
        if result["status"]=="ok" and not result["result"].get("likely_truncated"):
            key=req["clip"]
            by_clip.setdefault(key,[]).append(dict(key=req["key"],path=req["output"],
                                         sha256=result["result"]["file_sha256"]))
    return [dict(key=k,files=values,language=config["target"]) for k,values in by_clip.items()]


def score_one(c,req,record,heard):
    result={"id":req["key"],"index":req["index"],"strategy":req["strategy"],
            "path":req["output"],"text":req["text"],"heard":heard,"seed":req["seed"],
            "style":req.get("style",""),"synthesis_s":record["seconds"],
            "accepted":False,"score":0.,"retry":True}
    for field in ("fallback","planned_strategy","primer"):
        if field in req:
            result[field]=req[field]
    if "second" in req:
        result["primer"]=req["second"]["primer"]
    if record["status"]!="ok":
        return dict(result,reasons=["synthesis_failure"],exception=record.get("result"))
    if record["result"].get("likely_truncated"):
        return dict(result,reasons=["generation_limit"])
    result["file_sha256"]=record["result"].get("file_sha256")
    if result["file_sha256"] and sha(Path(req["output"]))!=result["file_sha256"]:
        return dict(result,reasons=["changed_audio"])
    x=sound(Path(req["output"]),mono=True)
    y,trim=trim_synthetic_padding(x,SR,c["slot_frames"],detect_padding="landmarks" in c)
    result["trim"]=trim
    if trim["silent"] or len(y)<int(.08*SR):
        return dict(result,reasons=["silent_or_fragment"])
    features=analyze_prosody(y,SR)
    result["prosody"]=features
    result.update(evaluate(c["prosody"],features,expected=req["text"],heard=heard,
                           lang=req["target"],audio=y,sr=SR,slot_s=c["slot_frames"]/SR,
                           speech_s=c["duration"]))
    if "landmarks" in c:
        plan=placement(c["landmarks"],landmarks(y,SR),round(c["speech_start"]*SR)-round(c["start"]*SR),
                       c["slot_frames"],SR)
        adjust(result,plan)
        if "speech_body" in c and result["accepted"]:
            leading=round(c["speech_start"]*SR)-round(c["start"]*SR)
            detail=compare_body(c["speech_body"],speech_body(y,SR),plan["offset"],c["slot_frames"],leading,SR)
            adjust_body(result,detail)
        if "pauses" in c and result["accepted"]:
            leading=round(c["speech_start"]*SR)-round(c["start"]*SR)
            info=compare_pauses(c["pauses"],measure_pauses(y,SR),plan["offset"],c["slot_frames"],leading,SR)
            result["pauses"]=info
            result["score_before_pauses"]=result["score"]
            result["score"]=max(0.,result["score"]-.09*info["cost"])
            if info["reasons"]:
                result.update(accepted=False,retry=True,score=.49*result["score"])
                result["reasons"].extend(info["reasons"])
    return result


def add_scores(clips,requests,generated,verification):
    cues={(t["id"],c["key"]):(t,c) for t in clips for c in t["cues"]}
    for req in requests:
        clip,c=cues[req["clip"],req["cue"]]
        key=req["key"]
        heard=(verification.get(req["clip"],{}).get("result",{}).get("views",{})
                              .get(key,{}).get("text",""))
        start=time.monotonic()
        try:
            candidate=score_one(c,req,generated[key],heard)
        except (ValueError,RuntimeError,OSError) as e:
            candidate=dict(id=key,index=req["index"],strategy=req["strategy"],text=req["text"],
                           accepted=False,score=0.,retry=True,reasons=["analysis_error"],error=str(e))
        c["candidates"].append(candidate)
        clip["seconds"]=clip.get("seconds",0.)+generated[key]["seconds"]+time.monotonic()-start
    for clip in clips:
        clip["seconds"]=clip.get("seconds",0.)+verification.get(clip["id"],{}).get("seconds",0.)


def choose(cue):
    """Return the best eligible whole take or keep the original if none qualifies."""
    good=[v for v in cue["candidates"] if v["accepted"]]
    if not good:
        cue.update(status="failed",reason="no_accepted_take")
        return None
    best=max(good,key=lambda v:(v["score"],-v["index"]))
    if cue.get("sequence"):
        preferred=cue["sequence"]["chosen"]
        matches=[t for t in good if t["id"]==preferred]
        if len(matches)!=1:
            raise ValueError("Sequence decision no longer has a unique eligible take")
        best=matches[0]
    if best.get("file_sha256") and sha(Path(best["path"]))!=best["file_sha256"]:
        raise ValueError("Selected take changed after scoring")
    y,meta=trim_synthetic_padding(sound(Path(best["path"]),mono=True),SR,cue["slot_frames"],
                                detect_padding="landmarks" in cue)
    if meta!=best["trim"]:
        raise ValueError("Candidate timing changed after scoring")
    audio,fit=fit_candidate(y,SR,cue["slot_frames"])
    cue.update(chosen=best["id"],translation=best["text"],fit=fit,status="replaced",
               selected_score=best["score"])
    timing={}
    if "cadence" in best:
        fit["cadence"]=best["cadence"]
        timing["offset_frames"]=best["cadence"]["offset"]
    return {**{k:cue[k] for k in ("start","end","speech_start","speech_end")},"audio":audio,**timing}
