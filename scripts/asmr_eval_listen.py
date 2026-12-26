"""Build an offline comparison of the frozen recordings, grouped by language pair."""
from __future__ import annotations
import argparse
import base64
import json
from pathlib import Path
import sys

ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT))
from src.asmr_eval.compare import assemble, summarize, chinese_scope, dry_checks  # noqa: E402
from src.asmr_remake.common import load, sha, write  # noqa: E402

TRACKS=[
    ["日语原声","中文 · 辛苦啦","中文 · 累了吧","中文 · 按下去","中文 · 上一版"],
    ["日语原声","中文 · 换气与动作","中文 · 错开碰响","中文 · 自动定位"],
    ["日语原声","中文 · 连读","中文 · 原停顿","中文 · 另一种说法"],
    ["意大利语原声","中文 · 移动耳语","英语 · 合成","英语 · 首句实录"],
    ["英语原声","中文 · 耳语","日语 · 耳语","意语 · 合成","意语 · 实录"],
    ["日语原声","中文 · 吸气","中文 · 吸","中文 · 握紧哦","调整语调","原速","连读","保留长音","完整短句"]
]
STAGE={
    "jp":"日语原声","raw_L1":"TTS 直出 L1","raw_L4":"TTS 直出 L4","raw_R2":"TTS 直出 R2",
    "raw_R4":"TTS 直出 R4","cut":"原速拼接","duration":"只改时长",
    "duration_pitch":"时长和音高","mixed":"旧中文成品"
}
CONTROL={"rub":"揉擦","breath":"换气","object":"呼吸和细响","exhale":"呼气",
         "breath_object":"呼吸和瓶盖","laugh":"轻笑","mouth_breath":"唇音和呼吸","movement":"移动声",
         "tap":"连续轻叩","breath_gap":"间隔中的气声","breath_rub":"呼吸和揉擦"}


def display_name(row):
    kind=row["kind"]
    if kind=="raw":
        row["note"]="raw_"+row["note"]
    if kind in {"stage","raw"}:
        return STAGE[row["note"]]
    if kind=="control":
        return CONTROL[row["note"]]
    prefix={"stem":"人声轨 · ","dry":"干声 · ","later":"后续 · "}.get(kind,"")
    return prefix+TRACKS[row["group"]-1][row["track"]]


def build(root,out,*,legacy=False):
    rows,models=assemble(root, include=None if legacy else chinese_scope)
    summary,_=summarize(rows)
    comparisons={}
    for pair,ids in [("ja-zh",[1,2,3,6]),("en-zh",[5]),("g06",[6])]:
        subset=[r for r in rows if r["group"] in ids and chinese_scope(r)]
        report,_=summarize(subset)
        report["dry"]=dry_checks(subset)
        comparisons[pair]=report
    tracks={x["id"]:x for x in load(root/"manifest.json")["items"]}
    payload={}
    for r in rows:
        r["name"]=display_name(r)
        k=r["id"]
        p=Path(tracks[k]["path"])
        if sha(p)!=tracks[k]["sha256"]:
            raise ValueError("Changed waveform for "+k)
        if r.get("kind")=="stage" and r["note"]=="jp":
            r["source_note"]="与旧样片同一原声，保留近耳通道。"
        r["clip"]=r["pcm_sha256"]
        payload.setdefault(r["clip"],p)
    data=dict(rows=rows,summary=summary,comparisons=comparisons,sealed=sha(root/"listening.lock.json"),
            model_files={k:r["result_sha256"] for k,r in models.items()})
    template=Path(__file__).with_suffix(".html").read_text("utf-8")
    out.mkdir(exist_ok=True,parents=True)
    write(out/"metrics.json", {k:v for k,v in data.items() if k!="rows"})
    page=out/"Listen.html"
    js=json.dumps(data,ensure_ascii=False,allow_nan=False,separators=(",",":")).replace("<",r"\u003c")
    # File-URL playback without external servers, CORS requests, network or lossy compression.
    first,last=template.replace("/*INJECT_DATA*/",js).split("<!--PAYLOAD-->")
    with page.open("w",encoding="utf8",newline="\n") as f:
        f.write(first)
        for dig,p in payload.items():
            f.write('<script type="application/octet-stream" id="clip-'+dig+'">')
            f.write(base64.b64encode(p.read_bytes()).decode("ascii"))
            f.write("</script>\n")
        f.write(last)
    print(len(rows),"rows,",len(payload),"distinct recordings,",page.stat().st_size,"bytes")


if __name__=="__main__":
    ap=argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--root",type=Path,required=True)
    ap.add_argument("--out",type=Path,required=True)
    ap.add_argument("--legacy",action="store_true",help="Reconstruct the historical six-group view")
    args=ap.parse_args()
    build(args.root,args.out,legacy=args.legacy)
