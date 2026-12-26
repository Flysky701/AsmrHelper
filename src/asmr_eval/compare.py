"""Compare frozen masked listening verdicts with fixed, local diagnostic outputs."""
from __future__ import annotations

import argparse
from collections import Counter, defaultdict
import csv
from itertools import combinations
import math
from pathlib import Path
import statistics as st

from src.asmr_remake.common import load, sha, write

VOICE=("S_ASMR","S_WHIS","RESP","WARM","TENS","EMPH","TEMP")
EARS=("electric","tone")
ARTIFACTS=("stft_classifier","waveform_1d","mel_classifier","spectral_denoising","pitch_correction",
           "codec_compression","comb_filtering","phase_vocoder","bandwidth_limitation","clipping_distortion")
AFIELDS=tuple(f"{how}_{name}" for how in ("official","native") for name in ARTIFACTS)
PREDICTORS={
    "electric":("METL","metal_delta",*AFIELDS,"repeat_fraction"),
    "tone":("taxonomy_distance","tag_distance","pcp_distance","prosody_distance"),
}


def save_csv(path,rows):
    keys=list(dict.fromkeys(k for row in rows for k in row))
    with path.open("w",encoding="utf-8-sig",newline="") as f:
        writer=csv.DictWriter(f,fieldnames=keys)
        writer.writeheader()
        writer.writerows(rows)


def tags_distance(x,y):
    a,b=({t.strip().lower() for t in tags if t.strip()} for tags in (x,y))
    return 1-len(a&b)/len(a|b) if a and b else None


def take(rows):
    index={x["id"]:x for x in rows}
    if len(index)!=len(rows):
        raise ValueError("Repeated observation in model results")
    return index


def chinese_scope(row):
    """The Japanese/English to Mandarin subset of the sealed six-group study."""
    return row["group"] in {1,2,3,6} or (row["group"]==5 and row["track"] in {0,1})


def assemble(root, *, partial=False, include=None):
    manifest=load(root/"manifest.json")
    lock=load(root/"listening.lock.json")
    key=load(root/"key.json")
    msha=sha(root/"manifest.json")
    if (lock["manifest_sha256"]!=msha or
        key["fingerprint"]!=manifest["fingerprint"] or
        lock["protocol"]["manifest"]!=manifest["fingerprint"] or
        lock["protocol"]["blind_key_sha256"]!=sha(root/"key.json") or
        lock["protocol_sha256"]!=sha(root/"protocol.json") or
        set(key["keys"])!=set(lock["ratings"])):
        raise ValueError("Sealed listening identifiers changed")
    labels={k:{"trial":anon,**lock["ratings"][anon]} for anon,k in key["keys"].items()}
    source=take(manifest["items"])
    rated={i for i,row in source.items() if row["kind"] in {"mix","stage","later","raw"} and row["ref_id"]!=i}
    if set(labels)!=rated or len(labels)!=len(lock["ratings"]):
        raise ValueError("Missing or duplicate blinded listening rating")
    reports={}
    results={}
    model_paths={k:f"{k}/results.json" for k in ["taxonomy","tagging","artifacts","autopcp"]}
    model_paths.update(repetition="artifacts/repetition.json",prosody="prosody.json")
    for name,fp in model_paths.items():
        path=root/fp
        if not path.exists() and (partial or name in {"repetition","prosody"}):
            results[name]={}
            continue
        report=load(path)
        items=take(report.pop("items"))
        if report["manifest_sha256"]!=msha or set(items)!=set(source):
            raise ValueError("Manifest mismatch for "+name)
        for k,row in items.items():
            h=row.get("pcm_sha256",row.get("audio_sha256"))
            if h and h!=source[k]["pcm_sha256"]:
                raise ValueError(f"Model received different PCM: {name} {k}")
        reports[name]={**report,"result_sha256":sha(path),
                       "missing_or_failed":[k for k,row in items.items() if row.get("error")]}
        results[name]=items
    rows=[]
    for k,m in source.items():
        if include is not None and not include(m):
            continue
        ref=m["ref_id"]
        row={a:b for a,b in m.items() if a not in {"source","path","sha256"}}
        row["origin"]=Path(m["source"]).name
        row["sample_kind"]="source" if k==ref else "candidate"
        row["target"]=row["origin"].split("-")[-1].split(".")[0] if m["kind"] in {"mix","full"} else ""
        row["real_donor"]=bool(m["kind"] in ("mix","stem") and (
               (m["group"],m["track"])==(5,4) or (m["group"],m["track"],m["window"])==(4,3,1)))
        row.update(labels.get(k,{}))
        if "trial" in row:
            row["listening_note"]=row.pop("note")
            row["note"]=m["note"]
        for name,values in results.items():
            if k in values and values[k].get("error"):
                row[name+"_error"]=values[k]["error"]
        tax=results["taxonomy"].get(k,{}).get("prediction",{})
        tref=results["taxonomy"].get(ref,{}).get("scores",{})
        if tax and tref:
            for dim,z in tax.items():
                row[dim]=z["mean"]
                row["class_"+dim]=z["value"]
            row["metal_delta"]=row["METL"]-tref["METL"]
            row["taxonomy_distance"]=st.mean(abs(row[d]-tref[d]) for d in VOICE)
        pcp=results["autopcp"].get(k,{}).get("score")
        if pcp is not None:
            row["autopcp"]=pcp
            row["pcp_distance"]=-pcp
        tag=results["tagging"].get(k,{})
        if tag and not tag.get("error"):
            row["tags"]=tag.get("raw","")
            row["tag_distance"]=tags_distance(tag["tags"],results["tagging"].get(ref,{}).get("tags",[]))
        a=results["artifacts"].get(k,{})
        for view,field in [("official","scores"),("native","scores_native")]:
            for band,val in (a.get(field) or {}).items():
                row[view+"_"+band]=val
        row["repeat_fraction"]=results["repetition"].get(k,{}).get("score")
        row["prosody_distance"]=results["prosody"].get(k,{}).get("score")
        rows.append(row)
    return rows,reports


def same_window(a,b):
    return (a["group"],a["window"])==(b["group"],b["window"])


def available(x):
    return isinstance(x,(int,float)) and math.isfinite(x)


def rank_score(x,y):
    if abs(x-y)<1e-8:
        return .5
    return float(x>y)


def stats(rows,label,metric):
    """Compare severity order only where the masked listener could decide."""
    data=[x for x in rows if x.get(label,-1)>=0 and available(x.get(metric))]
    high=[x[metric] for x in data if x[label]>=2]
    low=[x[metric] for x in data if x[label]<2]
    auc=st.mean(rank_score(x,y) for x in high for y in low) if high and low else None
    scores=[]
    tied=0
    windows=set()
    for x,y in combinations(data,2):
        if not same_window(x,y):
            continue
        if x[label]==y[label]:
            tied+=1
            continue
        if x[label]<y[label]:
            x,y=y,x
        scores.append(rank_score(x[metric],y[metric]))
        windows.add((x["group"],x["window"]))
    levels={k:sum(s==v for s in scores) for k,v in [("agree",1.),("opposite",0.),("model_tie",.5)]}
    out=dict(dimension=label,metric=metric,n_total=len(rows),n_scored=len(data),
             n_unrated=sum(x.get(label,-1)<0 for x in rows),n_positive=len(high),n_negative=len(low),
             pairs=len(scores),decidable_windows=len(windows),rating_ties=tied,**levels,
             concordance=st.mean(scores) if scores else None,auroc=auc)
    if metric in AFIELDS:
        out.update(hits=sum(x>=.5 for x in high),false_alerts=sum(x>=.5 for x in low),
                   misses=sum(x<.5 for x in high),true_negatives=sum(x<.5 for x in low))
    return out


def grouped(rows,label,metric,groups):
    groupsizes=[]
    for group in groups:
        r=stats([x for x in rows if x["group"]==group],label,metric)
        groupsizes.append(dict(group=group,**r))
    decision=[g["concordance"] for g in groupsizes if g["concordance"] is not None]
    total=stats(rows,label,metric)
    total["groups_with_comparisons"]=len(decision)
    total["group_macro"]=st.mean(decision) if decision else None
    return total,groupsizes


def collapse_pcm(rows):
    """Exact duplicate waveform sensitivity check. Do not count replicates as new evidence."""
    groups=defaultdict(list)
    for x in rows:
        groups[(x["group"],x["window"],x["pcm_sha256"])].append(x)
    result=[]
    for rep in groups.values():
        row=rep[0].copy()
        for label in EARS:
            values=[r[label] for r in rep if r.get(label,-1)>=0]
            row[label]=st.median(values) if values else -1
        result.append(row)
    return result


def summarize(rows):
    primary=[r for r in rows if r["kind"]=="mix" and r["track"]>0]
    sources=[r for r in rows if r["kind"]=="mix" and r["track"]==0]
    controls=[r for r in rows if r["kind"]=="control"]
    donor=[r for r in primary if r["real_donor"]]
    checks={
        "main":primary,
        "unique":collapse_pcm(primary),
        "no06":[r for r in primary if r["group"]!=6],
        "zh":[r for r in primary if r["target"]=="zh"],
        "diagnosis_mix":[r for r in rows if r["kind"] in {"mix","later"} and r["group"]==6 and
                        r["window"] in [3,4] and r["track"]>0],
        "diagnosis_stages":[r for r in rows if r["kind"] in {"stage","raw"} and r["ref_id"]!=r["id"]],
    }
    report={"n":len(rows),"kinds":dict(Counter(r["kind"] for r in rows)),"rated":sum("trial" in r for r in rows),
            "primary":len(primary),"unique":len(checks["unique"]),"tables":{},"groups":{},"controls":{}}
    data=[]
    for scope,subset in checks.items():
        report["tables"][scope]={}
        ids=sorted({r["group"] for r in subset})
        for label,metrics in PREDICTORS.items():
            for name in metrics:
                total,groups=grouped(subset,label,name,ids)
                report["tables"][scope][name]=total
                if scope=="main":
                    report["groups"][name]=groups
                for entry in [dict(group="all",**total),*groups]:
                    data.append(dict(scope=scope,**entry))
    for what,samples in [("reference",sources),("control",controls),("real_donor",donor)]:
        report["controls"][what]={name:dict(n=sum(available(r.get(name)) for r in samples),
                        alerts=sum(available(r.get(name)) and r[name]>=.5 for r in samples)) for name in AFIELDS}
    return report,data


def dry_checks(rows):
    """Compare the voice-only and mixed scores against the *same* final-mix verdict.
    No additional human labels are inferred for the dry tracks.
    """
    primary={(x["group"],x["track"],x["window"]):x for x in rows if x["kind"]=="mix" and x["track"]>0}
    matched=[]
    isolated=[]
    for x in rows:
        if x["kind"] not in {"dry","stem"}:
            continue
        y=primary[x["group"],x["track"],x["window"]]
        matched.append(y)
        isolated.append({**x,**{d:y[d] for d in EARS}})
    out={"matched_windows":len(matched),"source_kinds":dict(Counter(x["kind"] for x in isolated))}
    for label,metrics in PREDICTORS.items():
        for metric in metrics:
            differences=[y[metric]-x[metric] for x,y in zip(matched,isolated,strict=True)
                    if available(x.get(metric)) and available(y.get(metric))]
            out[metric]=dict(same_mix=stats(matched,label,metric),stem_as_predictor_of_mix=stats(isolated,label,metric),
                           median_abs_shift=st.median([abs(q) for q in differences]) if differences else None)
    return out


def binary_comparisons(rows,label,metric):
    """Matched pairs crossing the prespecified severity 2 boundary."""
    data=[r for r in rows if r.get(label,-1)>=0 and available(r.get(metric))]
    scores=[]
    for x,y in combinations(data,2):
        if not same_window(x,y) or (x[label]>=2)==(y[label]>=2):
            continue
        if x[label]<2:
            x,y=y,x
        scores.append(rank_score(x[metric],y[metric]))
    return dict(pairs=len(scores),agree=scores.count(1.),wrong=scores.count(0.),ties=scores.count(.5))


def compare_table(rows,label,metric):
    pairs=[]
    for x,y in combinations(rows,2):
        if not same_window(x,y) or not all(k.get(label,-1)>=0 and available(k.get(metric)) for k in (x,y)):
            continue
        if x[label]==y[label]:
            continue
        if x[label]<y[label]:
            x,y=y,x
        pairs.append(dict(group=x["group"],window=x["window"],dimension=label,metric=metric,
                          worse=x["id"],better=y["id"],listening_worse=x[label],listening_better=y[label],
                          pred_worse=x[metric],pred_better=y[metric],credit=rank_score(x[metric],y[metric])))
    return pairs


def main():
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument("--root",type=Path,required=True)
    p.add_argument("--out",type=Path,required=True)
    p.add_argument("--partial",action="store_true")
    args=p.parse_args()
    rows,reports=assemble(args.root,partial=args.partial)
    summary,rankings=summarize(rows)
    summary["voice_only_sensitivity"]=dry_checks(rows)
    mix=[r for r in rows if r["kind"]=="mix" and r["track"]>0]
    summary["binary_same_window"]={m:binary_comparisons(mix,k,m) for k,ms in PREDICTORS.items() for m in ms}
    pairs=[p for k,ms in PREDICTORS.items() for m in ms for p in compare_table(mix,k,m)]
    args.out.mkdir(exist_ok=True,parents=True)
    save_csv(args.out/"scores.csv",rows)
    save_csv(args.out/"decisions.csv",pairs)
    save_csv(args.out/"comparisons.csv",rankings)
    write(args.out/"evaluation.json",dict(seal=sha(args.root/"listening.lock.json"),
          models=reports,summary=summary))
    print("Verified real outputs:",list(reports))
    print("Frozen ratings:",summary["rated"],"primary:",summary["primary"],"unique:",summary["unique"])
    for k,r in summary["tables"]["main"].items():
        if not r["n_scored"]:
            continue
        pcts=" ".join("---" if r[f] is None else f"{r[f]:.3f}"
                      for f in ("concordance","group_macro","auroc"))
        alerts=f"{r['hits']}/{r['n_positive']} +{r['false_alerts']}/{r['n_negative']}" if "hits" in r else ""
        print(k,r["agree"],r["opposite"],r["model_tie"],pcts,alerts)


if __name__=="__main__":
    main()
