"""Batch dialogue replacement. Silence and unverified takes are never backfilled with guesses."""
from __future__ import annotations

from collections import Counter
import csv
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import sys
import time

import numpy as np

from . import takes
from .common import (SR, LANGUAGES, SCHEMA, digest, load, pcm_sha, read_items,
                     save_audio, seed_for, sha, sound, write)
from .quality import quality_report
from .runtime import Jobs
from .scoring import _normalize, _edits
from .spatial import render_replacement
from .timeline import language_for, regions, resolve, key_text, sparse_conflict
from .translate import valid_text


def settings(target="zh",device="cuda",seed=197,*,steps=12,variants=2,retries=1,
             qwen_voice=False,hymt=False,stems=False,routes=None,
             ownsei=False,cadence=False,ambience=False,q35=False,reconcile=False,rain=False,
             refinement=False,onsets=False,continuity=False):
    if target not in LANGUAGES or device not in {"cuda","cpu"}:
        raise ValueError("Unsupported target or compute device")
    if not (1<=variants<=4 and 0<=retries<=3 and 5<=steps<=40 and 0<=seed<2**31):
        raise ValueError("Check seed, variant count, retries or generation steps")
    if routes is None:
        routes=["direct","qwen_icl","compact","natural"] if qwen_voice else ["direct","compact","natural"]
    if not routes or any(name not in takes.BACKEND for name in routes):
        raise ValueError("Unknown voice route. Available: "+", ".join(takes.BACKEND))
    routes=list(routes[:variants+retries])
    if qwen_voice and "qwen_icl" not in routes:
        raise ValueError("An enabled Qwen voice requires at least one qwen_icl route")
    augmented={"omni_dual","omni_zh","omni_join"}
    if augmented.intersection(routes) and target!="zh":
        raise ValueError("Mandarin primers require a Chinese target")
    if augmented.intersection(routes[:variants]):
        raise ValueError("Mandarin primer routes require an earlier generation round")
    if onsets and not cadence:
        raise ValueError("Onset diagnostics require cadence placement")
    if (ownsei or q35) and target!="zh":
        raise ValueError("Ownsei and Q35 require a Chinese target")
    return dict(schema=SCHEMA,target=target,device=device,seed=seed,tts_steps=steps,
                variants=variants,retries=retries,routes=routes,qwen_voice="qwen_icl" in routes,
                omni=any(takes.BACKEND[name]=="omni" for name in routes),
                omni_steps=32,hymt=hymt,hymt_compact=hymt,
                ownsei=ownsei,ownsei_compact=ownsei,ownsei_batch_size=10,ownsei_threads=4,
                cadence=cadence,ambience=ambience,rain=rain,q35=q35,q35_threads=4,
                reconcile=reconcile,refinement=refinement,onsets=onsets,continuity=continuity,
                retry_score=.80,stems=stems,whisper_cpu_fallback=False)


def _issue(clip,reason,*,error=False):
    if reason not in clip["reasons"]:
        clip["reasons"].append(reason)
    if error:
        clip["error"]=True


def _usable(clip):
    return not clip.get("error") and not clip.get("bypass")


def _save(root,name,clips):
    write(root/"state"/(name+".json"),clips)


def _task(clip,seed,stage,**kwargs):
    return dict(key=clip["id"],seed=seed_for(seed,clip["sha256"],stage),source_hash=clip["sha256"],**kwargs)


def _results(clips,records,stage,required=True):
    for row in clips:
        rec=records.get(row["id"])
        if not rec:
            continue
        row["seconds"]+=rec["seconds"]
        if rec["status"]!="ok":
            _issue(row,stage+"_failed",error=required)
            row["failures"][stage]=rec["result"]
        else:
            row[stage]=rec["result"]


def create_clips(spec,root):
    clips=[]
    for item in spec:
        key=item["id"]
        path=Path(item["path"])
        try:
            x=sound(path)
            if len(x)>27*SR:
                from .chunk import divide
                ranges=divide(x,SR)
            else:
                ranges=[dict(start_frame=0,end_frame=len(x),risk=False)]
            for n,interval in enumerate(ranges):
                src=path
                clip_id=key
                if len(ranges)>1:
                    clip_id=f"block_{digest([key,item['sha256']])[:16]}_{n:05}"
                    src=root/"parts"/(clip_id+".wav")
                    save_audio(src,x[interval["start_frame"]:interval["end_frame"]])
                clip=dict(id=clip_id,parent=key,source=str(src),sha256=sha(src),language=item["language"],
                          guide=str(root/"guides"/(clip_id+".wav")),interval=interval,
                          reasons=[],failures={},cues=[],seconds=0.)
                if interval.get("risk"):
                    _issue(clip,"split_without_quiet_pause")
                part=x[interval["start_frame"]:interval["end_frame"]]
                if float(np.max(np.abs(part)))<=1e-7:
                    clip["bypass"]="silence"
                elif len(part)<SR//10:
                    clip["bypass"]="fragment"
                    _issue(clip,"input_shorter_than_100ms")
                clips.append(clip)
        except (RuntimeError,ValueError,OSError) as exc:
            clips.append(dict(id=key,parent=key,source=str(path),sha256=item["sha256"],
                language=item["language"],guide="",interval={},reasons=["decode_error"],seconds=0.,
                failures={"input":str(exc)},cues=[],error=True))
    if len({x["id"].casefold() for x in clips})!=len(clips):
        raise ValueError("Clip identifiers collide with generated block names")
    return clips


def transcribe(clips,jobs,root):
    seed=jobs.config["seed"]
    def batch(stage,selector):
        return jobs.run(stage,stage,[_task(c,seed,stage,**selector(c)) for c in clips if _usable(c)])
    guides=batch("isolate",lambda c:dict(source=c["source"],output=c["guide"]))
    _results(clips,guides,"isolation")
    def observe(c):
        return dict(source=c["source"],guide=c["guide"],language=c["language"])
    _results(clips,batch("whisper",observe),"whisper",False)
    _results(clips,batch("recognize",observe),"recognize",False)
    local=[]
    for c in clips:
        if not _usable(c):
            continue
        w=c.get("whisper",{})
        views=c.get("recognize",{}).get("views",{})
        if not w and not any("error" not in v for v in views.values()):
            _issue(c,"all_recognizers_failed",error=True)
            continue
        if w.get("fallback"):
            _issue(c,"recognizer_device_fallback")
        if views and not any("error" not in v for v in views.values()):
            _issue(c,"aligner_failed")
        lang=language_for(c["language"],w,views)
        text=w.get("text","")+"".join(v.get("text","") for v in views.values())
        if not key_text(text):
            c["bypass"]="no_transcript"
            if w.get("vad") or w.get("source_vad"):
                _issue(c,"unrecognized_activity")
            continue
        if lang not in LANGUAGES:
            _issue(c,"unable_to_identify_language",error=True)
            continue
        c["language"]=lang
        if lang==jobs.config["target"]:
            c["bypass"]="same_language"
            _issue(c,"same_language")
            continue
        start=time.monotonic()
        c["islands"]=regions(sound(Path(c["guide"])),w)
        c["seconds"]+=time.monotonic()-start
        if not c["islands"]:
            uncertain=sparse_conflict(w,views)
            _issue(c,"transcript_without_supported_region",error=not uncertain)
            if uncertain:
                c["bypass"]="no_supported_speech"
            continue
        local.append(_task(c,seed,"localize",guide=c["guide"],language=lang,regions=c["islands"]))
    _results(clips,jobs.run("localize","localize",local),"localize",False)
    for c in clips:
        if not _usable(c):
            continue
        c["cues"]=resolve(c["islands"],c.get("whisper",{}),c.get("recognize",{}).get("views",{}),
                          c.get("localize",{}).get("views",{}),c["language"])
        if all(q["status"]=="protected" for q in c["cues"]):
            c["bypass"]="protected_or_no_words"
            if key_text(c.get("whisper",{}).get("text","")):
                _issue(c,"unverified_speech")
        for q in c["cues"]:
            if q.get("reason")=="asr_disagreement":
                _issue(c,"asr_disagreement")
    _save(root,"recognition",clips)


def _entries(c, config=None):
    from . import dialogue
    options = config or {}
    if options.get("q35") and c["language"]=="en":
        return dialogue.build(c)
    items=[]
    for s in c["cues"]:
        if s["status"]!="speech":
            continue
        text=s["source_text"]
        if options.get("reconcile") and c["language"]=="ja":
            text=dialogue.reconcile(s,"ja")
            if text!=s["source_text"]:
                s["reconciled_text"]=text
        items.append(dict(key=s["key"],text=text,speech_s=s["speech_end"]-s["speech_start"]))
    return items


def translate(clips,jobs,root):
    config=jobs.config
    target=config["target"]
    tasks=[]
    for x in clips:
        if not _usable(x):
            continue
        try:
            entries=_entries(x,config)
        except (ValueError,TypeError,KeyError) as exc:
            _issue(x,"transcript_input_failed",error=True)
            x["failures"]["translation_input"]=str(exc)
            continue
        if entries:
            tasks.append(_task(x,config["seed"],"translate",source_lang=x["language"],target=target,
                               entries=entries))
    if config.get("q35"):
        en=[t for t in tasks if t["source_lang"]=="en"]
        tasks=[t for t in tasks if t["source_lang"]!="en"]
        if en:
            if config.get("reconcile"):
                from .acoustic_evidence import apply
                apply(clips,en,jobs)
            _results(clips,jobs.run("q35","q35",en),"mt")
    backend="hymt" if config["hymt"] else "translate"
    if config.get("ownsei"):
        ja=[t for t in tasks if t["source_lang"]=="ja"]
        tasks=[t for t in tasks if t["source_lang"]!="ja"]
        if ja:
            _results(clips,jobs.run("ownsei","ownsei",ja),"mt")
    if tasks:
        _results(clips,jobs.run(backend,backend,tasks),"mt")
    for c in clips:
        if not _usable(c):
            continue
        mapping={r["key"]:r for r in c.get("mt",{}).get("lines",[])}
        for q in c["cues"]:
            line=mapping.get(q["key"])
            if line and line.get("text") and not valid_text(line["text"],target):
                q.update(status="failed",reason="invalid_target_script")
            if line and q.get("reconciled_text"):
                line=dict(line,source=q["reconciled_text"])
            if line and line.get("warnings"):
                _issue(c,"translation_review")
            q["line"]=line
        start=time.monotonic()
        try:
            takes.prepare(c,root,config)
        except (RuntimeError,ValueError,OSError,IndexError) as exc:
            _issue(c,"reference_error",error=True)
            c["failures"]["prepare"]=str(exc)
        c["seconds"]+=time.monotonic()-start
    _save(root,"prepared",clips)


def generate(clips,jobs,root):
    config=jobs.config
    eligible=[c for c in clips if _usable(c)]
    count=config["variants"]
    waves=[list(range(count))]
    if config.get("refinement") and config["retries"]:
        waves.append(list(range(count,count+config["retries"])))
    else:
        waves.extend([count+i] for i in range(config["retries"]))
    for turn,indices in enumerate(waves):
        tasks=takes.requests(eligible,root,config,indices,retry=bool(turn) and not config.get("refinement"))
        if not tasks:
            break
        records={}
        for stage in dict.fromkeys(takes.BACKEND[t["strategy"]] for t in tasks):
            todo=[r for r in tasks if takes.BACKEND[r["strategy"]]==stage]
            records.update(jobs.run(stage,f"takes_{turn}_{stage}",todo))
        checks=takes.verification_tasks(records,tasks,config)
        heard=jobs.run("verify",f"readback_{turn}",checks)
        takes.add_scores(eligible,tasks,records,heard)
        _save(root,f"graded_{turn}",clips)
    if config.get("onsets"):
        from .onsets import attach
        attach(eligible,jobs)
        _save(root,"onsets",clips)


def mix_clip(c,root,config):
    if c.get("error"):
        return
    x=sound(Path(c["source"]))
    segments=[]
    if config.get("continuity"):
        from .continuity import attach
        attach(c)
    for q in c["cues"]:
        if q["status"]=="speech":
            try:
                chosen=takes.choose(q)
                if chosen is not None:
                    segments.append(chosen)
                    for item in q.get("sequence",{}).get("alerts",[]):
                        _issue(c,item)
                    if config.get("onsets"):
                        used=next(t for t in q["candidates"] if t["id"]==q["chosen"])
                        q["lead_in"]=used.get("lead_in")
                        if (q["lead_in"] or {}).get("flag") is True:
                            _issue(c,"added_lead_in")
            except (OSError,ValueError,RuntimeError) as exc:
                q.update(status="failed",reason="fit_failure",failure=str(exc))
        if q["status"] in {"failed","unclear"}:
            _issue(c,q["reason"] or q["status"])
    c["rendered"]=len(segments)
    if not segments:
        # Pass-through is clearly distinguished in the report. Do not mark a rejected
        # translation as an ASMR replacement even when the source is perfectly intact.
        c["mixed"]=c["source"]
        if c["cues"] and all(q["status"]=="protected" for q in c["cues"]):
            c.setdefault("bypass","protected_only")
        return
    guide=sound(Path(c["guide"]))
    y,bed,voice,spatial=render_replacement(x,guide,SR,segments,ambience=config.get("ambience",False))
    if config.get("rain"):
        from .rain import protect_rain
        bed,diag=protect_rain(x,guide,bed,c["cues"],SR,voice=voice)
        for region in diag["segments"]:
            if region["changed"]:
                sl=slice(region["start_frame"],region["end_frame"])
                y[sl]=bed[sl].astype("f8")+voice[sl]
        spatial.update(rain=diag,peak=float(np.max(abs(y))))
    edits=[(s["start"],s["end"]) for s in segments]
    qa=quality_report(x,y,SR,edits,bed=bed,new_voice=voice)
    c["spatial"]=spatial
    c["quality"]=qa
    if qa["errors"]:
        _issue(c,"unsafe_output",error=True)
        c["failures"]["quality"]=qa["errors"]
        return
    for flag in qa["warnings"]:
        _issue(c,flag)
    base=root/"blocks"
    mix=base/(c["id"]+".wav")
    save_audio(mix,y)
    c["mixed"]=str(mix)
    c["mix_sha256"]=sha(mix)
    if config["stems"]:
        save_audio(root/"layers"/(c["id"]+"-bed.wav"),bed)
        save_audio(root/"layers"/(c["id"]+"-voice.wav"),voice)


def final_check(clips,jobs):
    tasks=[]
    for c in clips:
        if c.get("error") or not c.get("rendered"):
            continue
        replaced=[s for s in c["cues"] if s.get("status")=="replaced"]
        tasks.append(dict(key=c["id"],guide=c["mixed"],mix_sha256=c["mix_sha256"],
                     language=jobs.config["target"],regions=[
                         {k:s[k] for k in ("key","start","end")} for s in replaced]))
    _results(clips,jobs.run("localize","check_mix",tasks),"final_asr",False)
    lang=jobs.config["target"]
    for c in clips:
        if c.get("error") or not c.get("rendered"):
            continue
        for cue in c["cues"]:
            if cue.get("status")!="replaced":
                continue
            voice=c.get("final_asr",{}).get("views",{}).get(cue["key"],{}).get("text","")
            want=_normalize(cue["translation"],lang)
            got=_normalize(voice,lang)
            cue["mixed_transcript"]=voice
            cue["mixed_cer"]=_edits(want,got)/max(len(want),1)
            if want!=got:
                _issue(c,"mixed_transcript_mismatch")


def _condense(c,offset):
    brief=[]
    for q in c["cues"]:
        x={k:q.get(k) for k in ("key","status","reason","source_text","translation","chosen",
               "mixed_transcript","mixed_cer","fit","selected_score","sequence","reconciled_text")}
        for k in ("start","end","speech_start","speech_end"):
            x[k]=round(offset+q[k],9)
        x["block"]=c["id"]
        x["trials"]=[{k:t.get(k) for k in ("id","strategy","text","heard","seed","accepted","reasons",
                                              "cer","prosody_distance","score")} for t in q.get("candidates",[])]
        brief.append(x)
    return brief


def finish_item(spec,blocks,root):
    item_id=spec["id"]
    tic=time.monotonic()
    details=root/"details"/(item_id+".json")
    write(details,blocks)
    reasons=list(dict.fromkeys(r for b in blocks for r in b["reasons"]))
    langs={b["language"] for b in blocks if b["language"]!="auto"}
    lang=next(iter(langs)) if len(langs)==1 else "multi" if langs else spec["language"]
    row=dict(id=item_id,language=lang,input_sha256=spec["sha256"],output=None,output_sha256=None,
             pcm_sha256=None,reasons=reasons,details=details.relative_to(root).as_posix(),
             status="failed",seconds=round(sum(x["seconds"] for x in blocks),4),cues=[],
             regions=0,replaced=0,protected=0,transcript_checks_passed=0)
    if not blocks:
        row["reasons"].append("missing_block")
        return row
    try:
        if sha(Path(spec["path"]))!=spec["sha256"]:
            raise ValueError("Original changed during run")
        x=sound(Path(spec["path"]))
        pieces=[]
        ranges=[]
        lost=0
        for b in blocks:
            if not b["interval"]:
                raise ValueError("No valid audio extent")
            offset=b["interval"]["start_frame"]/SR
            spans=_condense(b,offset)
            valid=not b.get("error") and bool(b.get("rendered"))
            if not valid:
                for q in spans:
                    if q["status"]=="replaced":
                        q.update(status="failed",reason="render_unusable",chosen=None)
            row["cues"].extend(spans)
            w=[(q["start"],q["end"]) for q in b["cues"] if q["status"]=="replaced" and valid]
            ranges.append(dict(**b["interval"],edit_windows=w))
            if valid and sha(Path(b["mixed"]))!=b["mix_sha256"]:
                raise ValueError("Intermediate PCM changed")
            pieces.append(sound(Path(b["mixed"])) if valid else None)
            if b.get("error"):
                lost+=1
        if len(blocks)>1:
            from .chunk import join
            y=join(x,pieces,ranges,SR)
        else:
            y=pieces[0] if pieces[0] is not None else x
        if x.shape!=y.shape or not np.isfinite(y).all():
            raise ValueError("Waveform length or channel count changed")
        replaced=[q for q in row["cues"] if q["status"]=="replaced"]
        missing=[q for q in row["cues"] if q["status"] not in ("replaced","protected")]
        row["replaced"]=len(replaced)
        row["transcript_checks_passed"]=sum(q["mixed_cer"]==0 for q in replaced)
        row["regions"]=len(row["cues"])
        row["protected"]=sum(q["status"]=="protected" for q in row["cues"])
        row["frames"]=len(x)
        row["duration_s"]=len(x)/SR
        row["source_pcm_sha256"]=pcm_sha(x)
        outside=np.ones(len(x),dtype=bool)
        for q in replaced:
            outside[round(q["start"]*SR):round(q["end"]*SR)]=False
        changed=(x.view(np.uint32)!=y.view(np.uint32)).any(axis=1)
        row["outside_frames"]=int(outside.sum())
        row["outside_changed_frames"]=int((outside & changed).sum())
        row["changed_frames"]=int(changed.sum())
        if row["outside_changed_frames"]:
            raise ValueError("Out-of-window change")
        if (replaced and not changed.any()) or not np.isfinite(x).all():
            raise ValueError("Invalid rendered payload")
        if replaced:
            row["status"]="partial" if missing or lost else "review" if row["reasons"] else "complete"
        elif missing or lost:
            row["status"]="failed"
        else:
            row["status"]="no_speech" if not row["reasons"] else "review"
        row["pass_through"]=not bool(replaced)
        file=root/"audio"/(item_id+".wav")
        save_audio(file,y)
        readback=sound(file)
        if not np.array_equal(y.view("u4"),readback.view("u4")):
            raise RuntimeError("Output file verification failed")
        row["output"]=file.relative_to(root).as_posix()
        row["pcm_sha256"]=pcm_sha(readback)
        row["output_sha256"]=sha(file)
    except (ValueError,RuntimeError,OSError,IndexError) as exc:
        row["status"]="failed"
        row["reasons"].append("assembly_failure")
        row["error"]=str(exc)
    row["seconds"]=round(row["seconds"]+time.monotonic()-tic,5)
    return row


def stats(items):
    counts=Counter(x["status"] for x in items)
    active=sum(t.get("replaced",0) for t in items)
    candidates=[q for x in items for q in x["cues"] if q["status"]!="protected"]
    return {"inputs":len(items),"statuses":dict(counts),"complete":counts["complete"],
            "complete_fraction":counts["complete"]/len(items) if items else 0.,
            "items_with_changes":sum(bool(x.get("changed_frames")) and x["output"] is not None for x in items),
            "audio_seconds":round(sum(x.get("duration_s",0.) for x in items),4),
            "attempted_or_unclear_regions":len(candidates),"replaced_regions":active,
            "unchanged_outside_verified":sum(x.get("outside_changed_frames")==0 and bool(x["output"]) for x in items),
            "transcript_checks_passed":sum(x.get("transcript_checks_passed",0) for x in items),
            "generated_takes":sum(len(q.get("trials",[])) for q in candidates),
            "issue_counts":dict(Counter(r for x in items for r in x["reasons"]))}


def export_summary(root,report):
    counts=report["summary"]
    rows=report["items"]
    with (root/"summary.csv").open("w",encoding="utf-8-sig",newline="") as f:
        w=csv.writer(f)
        w.writerow(["id","language","status","replaced","protected","outside_changed_frames",
                    "seconds","output","output_sha256","reasons"])
        for row in rows:
            w.writerow([row.get(k) for k in ["id","language","status","replaced","protected",
             "outside_changed_frames","seconds","output","output_sha256"]]+[" ".join(row["reasons"])])
    summary=["# 自动替换记录","",f"本轮共处理 {len(rows)} 段，累计 {counts['audio_seconds']:.2f} 秒，"
             f"本次运行耗时 {report['seconds']:.1f} 秒。工程检查全部通过 {counts['complete']} 段，"
             f"有实际音频改动 {counts['items_with_changes']} 段。","",
             "工程检查覆盖波形、编辑范围、候选和自动转写。翻译含义、表演、声线和触发音仍需复听。"
             "标记为 partial 的文件保留未替换的原话。review 有待核验项。"
             "failed 和 no_speech 可能附有未改动原音。","",
             f"流程指纹 `{report['fingerprint']}`。","","| 录音 | 语言 | 状态 | 换入 / 待处理 | 窗外改动帧 | 说明 |",
             "| --- | --- | --- | ---: | ---: | --- |"]
    for r in rows:
        name=f"[{r['id']}]({r['output']})" if r["output"] else r["id"]
        issues=", ".join(r["reasons"]) or "—"
        target=sum(c["status"]!="protected" for c in r["cues"])
        summary.append(f"| {name} | {r['language']} | {r['status']} | {r['replaced']} / {target} | "
                       f"{r.get('outside_changed_frames','—')} | {issues} |")
    (root/"report.md").write_text("\n".join(summary)+"\n",encoding="utf8")


def run(manifest:Path,root:Path,lock:dict,*,resume=False):
    start=time.monotonic()
    root=root.absolute()
    config=lock["config"]
    spec=read_items(manifest)
    labels=dict(lock=lock["fingerprint"],manifest_sha256=sha(manifest),items=spec)
    marker=root/"run.json"
    if marker.exists():
        if not resume or load(marker)!=labels:
            raise ValueError("Existing run. Use --resume with matching sources, settings and code.")
    elif root.exists() and any(root.iterdir()):
        raise ValueError("Expected an empty experiment output directory")
    else:
        write(marker,labels)
    write(root/"pipeline.json",lock)
    jobs=Jobs(root,config,lock["fingerprint"])
    clips=create_clips(spec,root)
    transcribe(clips,jobs,root)
    translate(clips,jobs,root)
    generate(clips,jobs,root)
    for c in clips:
        tick=time.monotonic()
        try:
            mix_clip(c,root,config)
        except (ValueError,OSError,RuntimeError) as exc:
            _issue(c,"render_error",error=True)
            c["failures"]["mix"]=str(exc)
        c["seconds"]+=time.monotonic()-tick
    final_check(clips,jobs)
    outputs=[finish_item(item,[c for c in clips if c["parent"]==item["id"]],root) for item in spec]
    report={"schema":SCHEMA,"fingerprint":lock["fingerprint"],"config":config,
            "manifest_sha256":labels["manifest_sha256"],"manifest":str(manifest.absolute()),
            "items":outputs,"summary":stats(outputs),"events":jobs.events,
            "seconds":round(time.monotonic()-start,5),"utc_finished":datetime.now(timezone.utc).isoformat(),
            "command":[sys.executable,*sys.argv],"cwd":os.getcwd(),"resumed":bool(resume)}
    write(root/"report.json",report)
    export_summary(root,report)
    print("Result",root/"report.json",round(report["seconds"],1),"sec",flush=True)
    print(json.dumps(report["summary"],ensure_ascii=False,indent=2),flush=True)
    return report
