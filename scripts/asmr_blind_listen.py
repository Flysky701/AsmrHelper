"""Package paired WAV results for anonymous, offline listening.

Run with --manifest manifest.json --results run/report.json --out audition --seed 42.
Open Listen.html locally. Keep key.json separate from Listen.html and audio/ until
scoring is done. Listening order and A/B button assignment are randomized.
After scoring, use --key key.json --ratings ratings.json --out joined.json.
No automatic pass/fail judgement is derived from the listening scores.
"""

from __future__ import annotations

import argparse
import base64
import gzip
import hashlib
import json
import random
import re
import tempfile
from pathlib import Path

import numpy as np
import soundfile as sf

SCHEMA = "asmr-listen-v1"
STATUSES = {"complete", "partial", "review", "no_speech", "failed"}


def digest(path: Path) -> str:
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def read_items(path: Path):
    data = json.loads(path.read_text(encoding="utf-8-sig"))
    if not isinstance(data, dict) or not isinstance(data.get("items"), list):
        raise ValueError(f"{path.name} must contain an items array")
    index = {}
    for row in data["items"]:
        ident = row.get("id") if isinstance(row, dict) else None
        if not isinstance(ident, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,60}", ident):
            raise ValueError(f"Invalid item id in {path.name}")
        if ident in index:
            raise ValueError(f"Duplicate item {ident}")
        index[ident] = row
    return data, index


def resolve_media(root: Path, raw) -> Path:
    if not isinstance(raw, str) or not raw.strip():
        raise ValueError("Missing media path")
    p = Path(raw)
    if p.is_absolute() or p.drive:
        raise ValueError("Expected a relative media path")
    p = (root / p).resolve()
    if not p.is_relative_to(root.resolve()):
        raise ValueError("Media must be under its manifest or report folder")
    return p


def read_pcm(path: Path):
    info = sf.info(path)
    if info.format not in {"WAV", "WAVEX"} or info.channels not in {1, 2} or info.frames == 0:
        raise ValueError("Expected a nonempty mono or stereo WAV")
    if info.samplerate < 8000 or info.samplerate > 96000:
        raise ValueError("Unsupported sample rate")
    samples, rate = sf.read(path, always_2d=True, dtype="float32")
    if not np.isfinite(samples).all():
        raise ValueError("Non-finite audio")
    return samples, rate


def replacement(report_root, row, ref, rate):
    """Never invent a result or time-stretch a length mismatch to fit the reference."""
    if row is None:
        return None, "unreported"
    if row["status"] == "failed":
        return None, "failed"
    if not row.get("output"):
        return None, "absent"
    path = resolve_media(report_root, row["output"])
    if not path.is_file():
        return None, "file_missing"
    try:
        y, sr = read_pcm(path)
    except (ValueError, OSError, RuntimeError):
        return None, "unreadable"
    if sr != rate or ref.shape != y.shape:
        return None, "unaligned"
    return y, None


def pack_pair(path: Path, a: np.ndarray, b: np.ndarray, rate: int):
    """Bit-exact float32 PCM. Strip all RIFF metadata before publishing.

    Byte planes + XOR exploit untouched regions. A file:// script tag loads one
    pair on demand; local fetch of neighboring WAV files is often blocked.
    """
    first = a.T.astype("<f4", copy=False).view("<u4")
    second = b.T.astype("<f4", copy=False).view("<u4")
    words = np.ascontiguousarray(np.concatenate((first, first ^ second), axis=0))
    planes = words.view(np.uint8).reshape(-1, 4).T.tobytes()
    payload = base64.b64encode(gzip.compress(planes, compresslevel=2, mtime=0))
    header = f"window.listenPacket=[{rate},{len(a)},{a.shape[1]},'"
    path.write_bytes(header.encode("ascii") + payload + b"'];\n")


def package(manifest: Path, results: Path, out: Path, seed: int):
    """Build a complete bundle or abort without replacing any existing files."""
    _, inputs = read_items(manifest)
    report, renders = read_items(results)
    target = str((report.get("config") or {}).get("target") or "zh").lower().replace("_", "-")
    if not re.fullmatch("[a-z]{2,3}(-[a-z0-9]{2,8})*", target):
        raise ValueError("Expected a language code in config.target")
    if not inputs:
        raise ValueError("Empty manifest")
    if renders.keys() - inputs.keys():
        raise ValueError("Result IDs outside input manifest")
    for row in renders.values():
        if row.get("status") not in STATUSES:
            raise ValueError(f"Unknown status in report for {row['id']}")
    seal = manifest.with_suffix(".sha256")
    manifest_hash = digest(manifest)
    if seal.exists() and seal.read_text(encoding="ascii").split()[:1] != [manifest_hash]:
        raise ValueError("Manifest digest mismatch")
    if out.exists() and (not out.is_dir() or any(out.iterdir())):
        raise ValueError("Output directory must be new or empty")
    rng = random.Random(seed)
    order = sorted(inputs)
    rng.shuffle(order)
    # Balance A/B assignment even for a small trial.
    sides = [0, 1] * (len(order) // 2)
    if len(order) % 2:
        sides.append(rng.randrange(2))
    rng.shuffle(sides)
    key = {
        "schema": SCHEMA,
        "seed": seed,
        "target": target,
        "manifest_sha256": manifest_hash,
        "results_sha256": digest(results),
        "items": [],
    }
    out.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=out.parent, prefix=".listen-") as tmp:
        stage = Path(tmp)
        media = stage / "audio"
        media.mkdir()
        for i, (ident, side) in enumerate(zip(order, sides, strict=True), 1):
            row = inputs[ident]
            src = resolve_media(manifest.parent, row["path"])
            if digest(src) != row["sha256"]:
                raise ValueError(f"Input hash mismatch for {ident}")
            x, rate = read_pcm(src)
            result = renders.get(ident)
            y, reason = replacement(results.parent, result, x, rate)
            if y is None:
                labels = ["原声", "原声"]
                original = "both"
                y = x
            else:
                labels = ["原声", "替换"] if side == 0 else ["替换", "原声"]
                original = "AB"[side]
            a, b = (x, y) if side == 0 else (y, x)
            pack_pair(media / f"{i}.js", a, b, rate)
            entry = {
                "pair": i,
                "id": ident,
                "reference": original,
                "labels": labels,
                "status": result["status"] if result else "unreported",
                "fallback_reason": reason,
                "source_sha256": row["sha256"],
                "output_sha256": None
                if reason
                else digest(resolve_media(results.parent, result["output"])),
                "same_pcm": bool(np.array_equal(x, y)),
                "sample_rate": rate,
                "frames": len(x),
            }
            key["items"].append(entry)
        bundle = hashlib.sha256(json.dumps(key, sort_keys=True).encode("utf8")).hexdigest()[:20]
        key["bundle"] = bundle
        public = {"schema": SCHEMA, "bundle": bundle, "count": len(order), "target": target}
        (stage / "Listen.html").write_text(
            HTML.replace("__LISTEN_CONFIG__", json.dumps(public)), encoding="utf-8", newline="\n"
        )
        (stage / "key.json").write_text(
            json.dumps(key, ensure_ascii=False, indent=2) + "\n", encoding="utf-8", newline="\n"
        )
        if out.exists():
            for p in list(stage.iterdir()):
                p.rename(out / p.name)
        else:
            stage.rename(out)
    return {
        "page": str(out / "Listen.html"),
        "key": str(out / "key.json"),
        "pairs": len(order),
        "fallbacks": sum(x["fallback_reason"] is not None for x in key["items"]),
    }


def join_ratings(key: Path, ratings: Path, out: Path):
    """Join anonymous answers after listening. Keep every item and abstention."""
    private = json.loads(key.read_text(encoding="utf-8-sig"))
    public = json.loads(ratings.read_text(encoding="utf-8-sig"))
    bundle = private.pop("bundle")
    check = hashlib.sha256(json.dumps(private, sort_keys=True).encode("utf8")).hexdigest()[:20]
    if (
        check != bundle
        or public.get("bundle") != bundle
        or private.get("schema") != SCHEMA
        or public.get("schema") != SCHEMA
        or private["target"] != public.get("target")
    ):
        raise ValueError("Key and answers must be from the same listening package")
    votes = public.get("items", [])
    if not isinstance(votes, list) or len(votes) != len(private["items"]):
        raise ValueError("Expected one row for every pair, including unanswered pairs")
    rows = []
    for mapped, vote in zip(private["items"], votes, strict=True):
        if not isinstance(vote, dict) or vote.get("pair") != mapped["pair"]:
            raise ValueError("Missing, reordered or repeated pair")
        expected = {"A": "B", "B": "A", "both": None}[mapped["reference"]]
        candidate = (
            expected is not None
            and mapped["fallback_reason"] is None
            and not mapped["same_pcm"]
            and mapped["status"] == "complete"
        )
        identified = candidate and vote.get("side") == expected
        rows.append(
            {
                **mapped,
                "ratings": vote,
                "changed_complete_output": candidate,
                "correct_blind_identification": identified and vote.get("after_reveal") is False,
            }
        )
    data = {
        "schema": SCHEMA,
        "bundle": bundle,
        "target": private["target"],
        "ratings_sha256": digest(ratings),
        "items": rows,
    }
    with out.open("x", encoding="utf-8") as stream:
        json.dump(data, stream, ensure_ascii=False, indent=2, allow_nan=False)
    return {
        "joined": str(out),
        "pairs": len(rows),
        "changed_complete_outputs": sum(x["changed_complete_output"] for x in rows),
    }


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--manifest", type=Path)
    parser.add_argument("--results", type=Path)
    parser.add_argument("--seed", type=int)
    parser.add_argument("--key", type=Path)
    parser.add_argument("--ratings", type=Path)
    parser.add_argument("--out", required=True, type=Path)
    args = parser.parse_args(argv)
    if args.key or args.ratings:
        if (
            not (args.key and args.ratings)
            or args.manifest
            or args.results
            or args.seed is not None
        ):
            parser.error("Use --key KEY --ratings RATINGS --out FILE after listening")
        info = join_ratings(args.key, args.ratings, args.out)
    else:
        if not (args.manifest and args.results) or args.seed is None:
            parser.error("Use --manifest INPUT --results REPORT --seed SEED --out DIRECTORY")
        info = package(args.manifest, args.results, args.out, args.seed)
    print(json.dumps(info, ensure_ascii=False, indent=2))


HTML = r"""<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<meta http-equiv="Content-Security-Policy" content="default-src 'none'; script-src file: 'unsafe-inline'; style-src 'unsafe-inline'; connect-src 'none'; img-src data:">
<title>ASMR 盲听室</title>
<style>
*{box-sizing:border-box}
:root{color-scheme:light;--paper:#f3f5ef;--panel:#fff;--ink:#182d26;--sub:#53665f;--line:#d4dfd8;
 --accent:#12664c;--fill:#d9eee3;--focus:#a46413;--player:#102d27;--mint:#9be8ca}
body{margin:0;background:var(--paper);color:var(--ink);font:15px/1.5 "Segoe UI","Microsoft YaHei",sans-serif}
main{max-width:1130px;margin:auto;padding:26px 22px 38px}
header,.row,.tools,.transport,footer,.switch,.pairTitle{display:flex;align-items:center;gap:10px}
header,.row,footer,.pairTitle{justify-content:space-between}
header{margin-bottom:23px}
h1,h2,p{margin:0}
h1{font-size:25px;letter-spacing:.02em}
h2{font-size:18px;font-weight:650}
p,small,.muted{font-size:13px;color:var(--sub)}
button,input,textarea,select{font:inherit;color:inherit}
button,select{border:1px solid var(--line);border-radius:9px;background:transparent;cursor:pointer;
 min-height:37px;padding:6px 12px;line-height:1.25;transition:background-color .12s,border-color .12s}
button:disabled,.wait{opacity:.55;cursor:default}
button:hover:not(:disabled),select:hover:not(:disabled){border-color:var(--accent)}
button.current,.primary,.choice[aria-pressed=true]{background:var(--accent);color:white;border-color:var(--accent)}
button:focus-visible,select:focus-visible,textarea:focus-visible,input:focus-visible{outline:3px solid var(--focus);outline-offset:3px}
.primary{font-weight:650}
progress{accent-color:var(--accent);width:116px;height:8px;display:block;margin-top:5px}
.nums,.clock,output,button[data-pair]{font-variant-numeric:tabular-nums}
.layout{display:grid;grid-template-columns:minmax(0,1.21fr) minmax(0,1fr);gap:18px;align-items:start}
.left{display:grid;gap:15px;min-width:0}
.card{background:var(--panel);border:1px solid var(--line);border-radius:20px;padding:21px;min-width:0}
.player{background:var(--player);color:#f0faf5;border-color:var(--player);--sub:#c1d9d1;--line:#55726a;
 --focus:#efba71;--accent:var(--mint)}
.player p{color:var(--sub)}
.player .row{margin:15px 0 12px}
.player h2{font-size:21px}
.player button,.player select{border-color:var(--line)}
.player select{color-scheme:dark;background:var(--player)}
fieldset{border:0;padding:0;margin:0;min-width:0}
.switch{gap:6px}
.switch button{font-weight:650;font-size:17px;padding:6px 30px}
.switch button[aria-pressed=true],#play{color:#0c3328;background:var(--mint);border-color:var(--mint);font-weight:700}
#play{min-width:76px}
.clock{font-size:14px;font-weight:500;color:#c2dcd3}
.clock strong{color:white;font-size:18px}
.wave{position:relative;height:112px;border:1px solid #43665d;border-radius:10px;overflow:hidden;
 background:#08251f;margin-bottom:15px}
canvas{width:100%;height:100%;display:block}
.wave input{position:absolute;inset:0;width:100%;height:100%;margin:0;opacity:0;cursor:pointer}
.wave:focus-within{outline:2px solid var(--focus);outline-offset:2px}
#head{position:absolute;height:100%;top:0;width:2px;background:#f3b976;pointer-events:none}
#head:before{content:"";display:block;width:9px;height:9px;background:inherit;border-radius:50%;margin-left:-3.5px}
.transport,.tools{flex-wrap:wrap;gap:8px}
.volume{display:flex;align-items:center;gap:6px;margin-left:auto;font-size:13px}
.volume input{width:96px;accent-color:var(--mint);cursor:pointer}
.volume output{min-width:31px;text-align:right}
.tools{padding-top:14px;margin-top:14px;border-top:1px solid #385750}
.tools button,.tools select{font-size:14px;min-height:34px;padding:5px 9px}
#interval{color:#c2dcd3;font-size:13px;margin-left:auto}
#state{margin-top:12px;min-height:20px}
#map{border-top:1px solid #385750;padding-top:12px;margin-top:10px;color:var(--mint)}
#pairs{display:grid;grid-template-columns:repeat(9,minmax(0,1fr));gap:7px;margin-top:13px}
#pairs button{position:relative;padding:5px 0;min-height:38px}
#pairs .rated:not(.current){background:var(--fill)}
#pairs .rated:after{content:"";position:absolute;right:4px;top:4px;width:5px;height:5px;background:currentColor;border-radius:50%}
#questions{margin-top:13px}
.question{display:grid;grid-template-columns:minmax(86px,1fr) minmax(0,2.35fr);align-items:center;
 gap:7px;padding:11px 0;border-top:1px solid var(--line)}
.question:first-child,.question:last-child{display:block}
.question:first-child .choices,.question:last-child .choices{margin-top:7px}
.choices{display:flex;gap:5px;flex-wrap:wrap}
.choice{min-width:30px;font-size:14px;flex:auto;padding:6px 5px}
.choice:last-child{font-size:13px}
label[for=notes]{display:block;margin:7px 0}
textarea{border-radius:10px;width:100%;resize:vertical;min-height:80px;background:var(--paper);
 border:1px solid var(--line);padding:10px;display:block;margin-bottom:12px}
#saved{font-size:12px;color:var(--sub);max-width:60%}
footer{flex-wrap:wrap;margin-top:18px}
#notice{font-size:13px;color:var(--sub);flex:1}
#reveal{font-size:13px}
@media(max-width:1000px){
 .layout{grid-template-columns:minmax(0,1.1fr) minmax(0,1fr);gap:12px}
 .card{padding:16px}.volume input{width:69px}.question{display:block}.choices{margin-top:7px}
 #pairs{grid-template-columns:repeat(6,minmax(0,1fr))}
}
@media(max-width:810px){
 main{padding:16px 13px}.layout{display:flex;flex-direction:column;align-items:stretch}
 .left{display:contents}.picker{order:3}.card{border-radius:16px}
 #pairs{grid-template-columns:repeat(9,minmax(0,1fr))}
 header{margin-bottom:15px;flex-wrap:wrap}h1{font-size:22px}
}
@media(max-width:515px){
 .card{padding:14px}#pairs{grid-template-columns:repeat(6,minmax(0,1fr))}
 .switch button{padding:6px 20px}.volume{margin-left:0;flex:1}.volume input{flex:1;min-width:46px}
 .pairTitle{flex-wrap:wrap}.pairTitle button{padding:5px 9px}
 .tools{gap:6px}.tools button,.tools select{padding:6px 7px;font-size:13px}
 .wave{height:88px}.player h2{font-size:18px}.clock strong{font-size:15px}
 #interval{margin-left:0}.clock{font-size:12px}progress{width:90px}
}
@media(prefers-color-scheme:dark){
 :root{color-scheme:dark;--paper:#101a16;--panel:#1b2b25;--ink:#e7f4ed;--sub:#b5c9bf;
 --line:#43584e;--accent:#166b50;--fill:#264d40;--focus:#efba71}
}
</style>
</head>
<body>
<main>
<header>
 <h1>ASMR 盲听室</h1>
 <div class="row">
  <div><span id="progressText" class="nums"></span><progress id="progress" value="0"></progress></div>
  <button class="primary" id="export">导出评分</button>
 </div>
</header>
<div class="layout">
<div class="left">
<section class="card player">
 <div class="pairTitle">
  <h2 class="nums" id="pairTitle"></h2>
  <div class="switch"><button id="prev">上一组</button><button id="next">下一组</button></div>
 </div>
 <fieldset id="controls" disabled>
  <div class="row">
   <div class="switch" role="group" aria-label="同步试听版本">
    <button id="sideA" aria-pressed="true">A</button>
    <button id="sideB" aria-pressed="false">B</button>
   </div>
   <div class="clock"><strong id="now">0.00</strong> / <span id="dur">0.00</span> 秒</div>
  </div>
  <div class="wave">
   <canvas id="wave" aria-hidden="true"></canvas><div id="head"></div>
   <input id="seek" type="range" min="0" max="1" step="0.001" value="0" aria-label="播放位置，单位秒">
  </div>
  <div class="transport">
   <button id="play">播放</button><button id="restart">从头听</button>
   <label class="volume">音量<input id="volume" type="range" min="0" max="100" value="54"><output id="amount">54%</output></label>
  </div>
  <div class="tools">
   <select id="loop" aria-label="循环方式">
    <option value="off">不循环</option><option value="all">整段循环</option><option value="part">选段循环</option>
   </select>
   <button id="markIn">设为起点</button><button id="markOut">设为终点</button>
   <output id="interval"></output>
  </div>
 </fieldset>
 <p role="status" id="state"></p>
 <div id="map" hidden></div>
</section>
<section class="card picker">
 <div class="row"><h2>试听顺序</h2><small>圆点表示本组已评完</small></div>
 <nav id="pairs" aria-label="选择试听组"></nav>
</section>
</div>
<section class="card">
 <h2>本组听感</h2>
 <p id="guide"></p>
 <fieldset id="form" disabled>
  <div id="questions"></div>
  <label for="notes">备注 <small>可选</small></label>
  <textarea id="notes" rows="3" placeholder="可以记下具体秒数、听不清的字或声效变化"></textarea>
  <div class="row"><span id="saved"></span><button id="advance" class="primary">下一组未评</button></div>
 </fieldset>
</section>
</div>
<footer>
 <span id="notice" role="status">评分仅保存在本机浏览器，请在关闭页面前导出 JSON。</span>
 <button id="reveal">载入密钥揭晓</button><input type="file" id="keyFile" hidden accept=".json,application/json">
</footer>
</main>
<script>

"use strict";
const config=__LISTEN_CONFIG__;
const $=id=>document.getElementById(id), pad=n=>String(n).padStart(2,"0");
const language=({zh:"中文",cmn:"中文",ja:"日语",en:"英语",it:"意大利语",fr:"法语",de:"德语",
  es:"西班牙语",ko:"韩语",ru:"俄语",pt:"葡萄牙语",ar:"阿拉伯语"})[config.target.split("-")[0]]
  ||config.target.toUpperCase();
const hint="空格播放或暂停，按 A、B 同步切换。拖动波形可定位。";
let index=1,side=0,buffers=[],duration=0,left=0,right=0,peaks=[];
let ctx,master,nodes=[],gains=[],startTime=0,offset=0,frame=0;
let queue=Promise.resolve(),ticket=0,request=0;
function readPacket(n){
  // file:// restricts fetch. A local, disposable script loads only the active pair.
  return new Promise((resolve,reject)=>{
    const script=document.createElement("script");
    script.src="audio/"+n+".js";
    script.onload=()=>{
      const packet=window.listenPacket;
      delete window.listenPacket;
      script.remove();
      if(packet) resolve(packet); else reject(new Error("音频数据不完整"));
    };
    script.onerror=()=>{script.remove();reject(new Error("找不到本组音频，请保留同目录的 audio 文件夹"));};
    document.head.appendChild(script);
  });
}
async function unpack([rate,frames,channels,b64]){
  if(typeof DecompressionStream==="undefined") throw new Error("请使用新版 Chrome、Edge 或 Firefox 打开");
  const text=atob(b64), packed=new Uint8Array(text.length);
  for(let j=0;j<text.length;j++)packed[j]=text.charCodeAt(j);
  const stream=new Blob([packed]).stream().pipeThrough(new DecompressionStream("gzip"));
  const raw=new Uint8Array(await new Response(stream).arrayBuffer());
  const size=2*frames*channels;
  if(size*4!==raw.length)throw new Error("本组音频数据长度异常");
  function word(i){return raw[i]|(raw[i+size]<<8)|(raw[i+size*2]<<16)|(raw[i+size*3]<<24);}
  const pair=[0,1].map(()=>new AudioBuffer({length:frames,sampleRate:rate,numberOfChannels:channels}));
  const a=new Uint32Array(frames),b=new Uint32Array(frames);
  for(let c=0;c<channels;c++){
    for(let j=0;j<frames;j++){
      const k=c*frames+j;
      a[j]=word(k);b[j]=a[j]^word(k+size/2);
    }
    pair[0].copyToChannel(new Float32Array(a.buffer),c);
    pair[1].copyToChannel(new Float32Array(b.buffer),c);
  }
  return pair;
}
function overview(){
  peaks=new Float32Array(Math.min(280,buffers[0].length));
  for(const audio of buffers){
    for(let c=0;c<audio.numberOfChannels;c++){
      const v=audio.getChannelData(c);
      for(let i=0;i<peaks.length;i++){
        const end=Math.floor((i+1)*v.length/peaks.length);
        let peak=peaks[i];
        for(let j=Math.floor(i*v.length/peaks.length);j<end;j++)peak=Math.max(peak,Math.abs(v[j]));
        peaks[i]=peak;
      }
    }
  }
}
function draw(){
  const wave=$("wave"),dpr=window.devicePixelRatio||1;
  const w=wave.width=Math.round(wave.clientWidth*dpr),h=wave.height=Math.round(wave.clientHeight*dpr);
  if(!peaks.length||!duration)return;
  const pen=wave.getContext("2d");
  if($("loop").value==="part"){
    pen.fillStyle="#345c50";pen.fillRect(w*left/duration,0,w*(right-left)/duration,h);
  }
  const dx=w/peaks.length,m=Math.max(1e-6,...peaks);
  pen.fillStyle="#9be8ca";
  peaks.forEach((v,i)=>{
    const dy=Math.max(dpr,h*.87*Math.sqrt(v/m));
    pen.fillRect(i*dx,(h-dy)/2,Math.max(1,dx*.72),dy);
  });
}
window.addEventListener("resize",draw);
function choose(i){
  side=i;
  $("sideA").setAttribute("aria-pressed",String(!i));
  $("sideB").setAttribute("aria-pressed",String(!!i));
  gains.forEach((g,k)=>{
    const gain=g.gain,t=ctx.currentTime;
    if(gain.cancelAndHoldAtTime)gain.cancelAndHoldAtTime(t);
    else{gain.cancelScheduledValues(t);gain.setValueAtTime(gain.value,t);}
    gain.linearRampToValueAtTime(k===i?1:0,t+.015);
  });
}
function bounds(){return $("loop").value==="part"?[left,right]:[0,duration];}
function time(){
  if(!nodes.length)return offset;
  const t=offset+Math.max(0,ctx.currentTime-startTime),[lo,hi]=bounds();
  return $("loop").value!=="off" && t>=hi?lo+(t-lo)%(hi-lo):Math.min(t,duration);
}
function clock(){
  const t=time();
  $("now").textContent=t.toFixed(2);
  $("seek").value=t;
  $("head").style.left=(duration?Math.min(99.65,100*t/duration):0)+"%";
}
function tick(){clock();if(nodes.length)frame=requestAnimationFrame(tick);}
function stop(){
  request++;
  offset=time();
  cancelAnimationFrame(frame);
  for(const node of nodes){node.onended=null;node.stop();node.disconnect();}
  for(const gain of gains)gain.disconnect();
  nodes=[];gains=[];
  $("play").textContent="播放";clock();
}
async function start(){
  if(!buffers.length)return;
  stop();
  const id=request;
  try{
    if(!ctx){
      ctx=new AudioContext();
      master=ctx.createGain();master.connect(ctx.destination);
      master.gain.value=Number($("volume").value)/100;
    }
    if(ctx.state!=="running")await ctx.resume();
    if(id!==request || !buffers.length)return;
    const [lo,hi]=bounds();
    if(offset<lo||offset>=hi)offset=lo;
    startTime=ctx.currentTime+.015;
    // Both buffers share one clock, one start sample and one loop region.
    for(const [i,buf] of buffers.entries()){
      const node=ctx.createBufferSource(),gain=ctx.createGain();
      node.buffer=buf;node.loop=$("loop").value!=="off";
      node.loopStart=lo;node.loopEnd=hi;
      gain.gain.value=i===side?1:0;
      node.connect(gain);gain.connect(master);
      nodes.push(node);gains.push(gain);node.start(startTime,offset);
    }
    nodes[0].onended=()=>{if(id===request){stop();offset=duration;clock();}};
    $("play").textContent="暂停";tick();
  }catch(err){stop();$("state").textContent="音频设备启动失败，请重新播放。";}
}
function move(t,play=nodes.length>0){
  stop();offset=Math.max(0,Math.min(duration,t));clock();
  if(play)start();
}
function loopView(){
  $("interval").textContent=left.toFixed(2)+" – "+right.toFixed(2)+" 秒";
  draw();
}
function mark(begin){
  const t=time(),wasPlaying=nodes.length>0,limit=Math.min(.05,duration);
  if(begin?right-t<limit:t-left<limit){
    $("state").textContent="起点需早于终点，至少留出 0.05 秒。";return;
  }
  stop();
  if(begin)left=t;else right=t;
  $("loop").value="part";loopView();move(left,wasPlaying);$("state").textContent=hint;
}
$("sideA").onclick=()=>choose(0);$("sideB").onclick=()=>choose(1);
$("play").onclick=()=>nodes.length?stop():start();
$("restart").onclick=()=>move(bounds()[0],true);
$("markIn").onclick=()=>mark(true);$("markOut").onclick=()=>mark(false);
$("seek").oninput=e=>{
  const t=Number(e.target.value),wasPlaying=nodes.length>0;
  stop();
  if($("loop").value==="part" && (t<left||t>=right)){$("loop").value="off";loopView();}
  move(t,wasPlaying);
};
$("volume").oninput=e=>{
  $("amount").textContent=e.target.value+"%";
  if(master)master.gain.setTargetAtTime(Number(e.target.value)/100,ctx.currentTime,.01);
};
$("loop").onchange=()=>{
  const [lo,hi]=bounds(),t=Number($("seek").value);
  loopView();move(t>=hi||t<lo?lo:t);
};
document.addEventListener("keydown",event=>{
  if($("controls").disabled||event.altKey||event.metaKey||event.ctrlKey)return;
  if(event.target.matches("input,textarea,select") && event.target!==$("seek"))return;
  if(event.code==="Space"&&!event.repeat){event.preventDefault();$("play").click();}
  if(event.code==="KeyA")choose(0);if(event.code==="KeyB")choose(1);
});

const scale=[[1,"1"],[2,"2"],[3,"3"],[4,"4"],[5,"5"],["na","不适用"]];
const fields=[
 ["side","哪边能听到"+language+"？",[["A","A"],["B","B"],["both","两边都有"],["neither","都没有"],["unsure","分不清"]]],
 ["naturalness","自然度",scale],["voice","语气与声线",scale],["clarity",language+"清晰度",scale],
 ["triggers","触发音保留",scale],
 ["electric","能听到电音或机械颤动吗？",[["none","没有明显电音"],["slight","轻微"],["clear","明显"],["unsure","无法判断"]]]
];
$("guide").textContent="两边都听过后，给"+language+"版本打分。1 分最低，5 分最高。语气、声线和触发音与另一边越接近，分数越高。";
const storage="listen-"+config.bundle;
const blank=i=>({pair:i,side:null,naturalness:null,voice:null,clarity:null,triggers:null,
  electric:null,notes:"",after_reveal:false});
let votes=Array.from({length:config.count},(_,i)=>blank(i+1));
let revealed=false,key=null,local=true;
try{
  const cache=JSON.parse(localStorage.getItem(storage)||"null");
  if(cache && cache.bundle===config.bundle && cache.items.length===config.count &&
      cache.items.every((v,i)=>v.pair===i+1)){
    votes=cache.items;revealed=cache.revealed===true;
  }
}catch(err){local=false;}
const current=()=>votes[index-1];
function full(v){return fields.every(([name,_,choices])=>choices.some(([value])=>v[name]===value));}
function publicScores(){
  return {schema:config.schema,bundle:config.bundle,target:config.target,revealed,items:votes};
}
function save(){
  try{localStorage.setItem(storage,JSON.stringify(publicScores()));local=true;}catch(err){local=false;}
  refreshProgress();
}
function edited(){
  if(revealed)current().after_reveal=true;
  save();
}
function refreshProgress(){
  const count=votes.filter(full).length;
  $("progress").max=config.count;$("progress").value=count;
  $("progressText").textContent="已评 "+count+" / "+config.count;
  $("progress").setAttribute("aria-label",$("progressText").textContent);
  $("saved").textContent=!local?"浏览器未保存，请及时导出":(revealed?"已揭晓，后续修改会标记":"本机自动保存");
  $("advance").disabled=count===config.count;
  $("advance").textContent=count===config.count?"已全部评完":"下一组未评";
  for(const [i,b] of Array.from($("pairs").children).entries()){
    const rated=full(votes[i]);
    b.classList.toggle("rated",rated);
    b.classList.toggle("current",index===i+1);
    b.setAttribute("aria-current",index===i+1?"true":"false");
    b.setAttribute("aria-label","第 "+(i+1)+" 组，"+(rated?"已评完":"未评完"));
  }
}
function updateMap(){
  $("map").hidden=!key;
  if(key){
    const row=key.items[index-1];
    $("map").textContent="A "+row.labels[0]+"　 B "+row.labels[1]+"　 编号 "+row.id+
      (row.fallback_reason?"　未提供可对齐的替换音频":row.same_pcm?"　两边音频相同":"");
  }
}
function drawForm(){
  $("notes").value=current().notes;
  for(const element of $("questions").querySelectorAll("button")){
    element.setAttribute("aria-pressed",String(current()[element.dataset.name])===element.dataset.value?"true":"false");
  }
  refreshProgress();updateMap();
}
for(const [name,label,options] of fields){
  const group=document.createElement("div"),title=document.createElement("div"),answers=document.createElement("div");
  group.className="question";group.setAttribute("role","group");group.setAttribute("aria-label",label);
  title.textContent=label;answers.className="choices";group.append(title,answers);
  for(const [value,text] of options){
    const b=document.createElement("button");b.textContent=text;b.className="choice";
    b.dataset.name=name;b.dataset.value=value;
    b.onclick=()=>{
      current()[name]=current()[name]===value?null:value;
      edited();drawForm();
    };
    answers.append(b);
  }
  $("questions").append(group);
}
$("notes").oninput=e=>{current().notes=e.target.value;edited();};
$("export").onclick=()=>{
  const file=new Blob([JSON.stringify(publicScores(),null,2)],{type:"application/json"});
  const a=document.createElement("a");
  a.href=URL.createObjectURL(file);a.download="ratings-"+config.bundle+".json";
  document.body.appendChild(a);a.click();a.remove();
  setTimeout(()=>URL.revokeObjectURL(a.href),30000);
  $("notice").textContent="已生成本机评分文件，含全部 "+config.count+" 组，未评项保留空值。";
};
$("reveal").onclick=()=>$("keyFile").click();
$("keyFile").onchange=async e=>{
  const file=e.target.files[0];e.target.value="";
  if(!file)return;
  try{
    const data=JSON.parse(await file.text());
    if(data.schema!==config.schema || data.bundle!==config.bundle || data.target!==config.target ||
        data.items.length!==config.count || !data.items.every((v,i)=>v.pair===i+1 && typeof v.id==="string" &&
        Array.isArray(v.labels)&&v.labels.length===2 && v.labels.every(s=>["原声","替换"].includes(s))))throw new Error();
    key=data;revealed=true;save();updateMap();
    $("notice").textContent="已揭晓对应关系。之后新增或修改的评分会标记为揭晓后填写。";
  }catch(err){$("notice").textContent="密钥与本包不匹配，请选择本次试听的 key.json。";}
};
function load(n){
  if(n<1||n>config.count)return;
  const id=++ticket;
  stop();buffers=[];peaks=[];index=n;offset=duration=left=right=0;choose(0);
  $("controls").disabled=true;$("form").disabled=true;
  $("now").textContent=$("dur").textContent="0.00";
  $("state").textContent="正在打开本组音频…";$("loop").value="off";
  $("pairTitle").textContent="第 "+pad(index)+" 组 / "+config.count;
  $("prev").disabled=index===1;$("next").disabled=index===config.count;
  loopView();clock();drawForm();
  queue=queue.then(async()=>{
    if(id!==ticket)return;
    const packet=await readPacket(n);
    if(id!==ticket)return;
    const nextPair=await unpack(packet);
    if(id!==ticket)return;
    buffers=nextPair;duration=right=buffers[0].duration;
    $("seek").max=duration;$("dur").textContent=duration.toFixed(2);
    overview();loopView();clock();
    $("state").textContent=hint;$("controls").disabled=false;$("form").disabled=false;
  }).catch(err=>{if(id===ticket)$("state").textContent="本组无法播放。"+err.message;});
}
for(let n=1;n<=config.count;n++){
  const button=document.createElement("button");
  button.textContent=pad(n);button.dataset.pair=n;button.onclick=()=>load(n);$("pairs").append(button);
}
$("prev").onclick=()=>load(index-1);$("next").onclick=()=>load(index+1);
$("advance").onclick=()=>{
  for(let i=0;i<config.count;i++){
    const next=(index+i)%config.count;
    if(!full(votes[next])){load(next+1);return;}
  }
};
load(1);
</script>
</body>
</html>
"""


if __name__ == "__main__":
    main()
