"""Make an offline sample-synchronous review page from one or more unfiltered runs."""

from __future__ import annotations

import argparse
import base64
import hashlib
import html
import json
from pathlib import Path
import re
import sys

import numpy as np

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from src.asmr_remake.common import (  # noqa: E402
    SR,
    load,
    pcm_sha,
    read_items,
    sha,
    sound,
    write,
)


def compact(item):
    cues = [
        {key: cue.get(key) for key in ("start", "end", "status", "source_text", "translation", "reason")}
        | {"index25": "index25_" in (cue.get("chosen") or "")}
        for cue in item["cues"]
    ]
    return {
        "cues": cues, "status": item["status"], "reasons": item["reasons"],
        "replaced": item["replaced"], "regions": item["regions"] - item.get("protected", 0),
        "protected": item.get("protected", 0), "missing": not item.get("output"),
        "changed": item.get("changed_frames"), "outside": item.get("outside_changed_frames"),
    }


def read_run(folder: Path):
    report = load(folder / "report.json")
    inputs = read_items(folder / "run.json")
    if [x["id"] for x in inputs] != [x["id"] for x in report["items"]]:
        raise ValueError("Review requires all items in manifest order, including failures")
    return inputs, report


def _notices(src: Path, dest: Path) -> str:
    """Validate a flat, checksummed bundle before copying or rendering it."""
    manifest = src / "sha256.json"
    if manifest.is_symlink() or src.is_symlink() or dest.is_symlink():
        raise ValueError("Unsafe notices directory")
    raw = manifest.read_bytes()
    entries = json.loads(raw.decode("utf-8-sig"))
    required = {"README.md", "DISCLAIMER", "LICENSE", "LICENSE_MODEL", "LICENSE_ZH.txt"}
    if not isinstance(entries, dict) or not required.issubset(entries):
        raise ValueError("Incomplete model notices")
    files = {manifest.name: raw}
    names = {manifest.name.casefold()}
    for name, checksum in entries.items():
        if (not re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_.-]*", name) or name.endswith(".")
                or name.casefold() in names or Path(name).is_reserved()):
            raise ValueError("Unsafe notice name")
        names.add(name.casefold())
        origin = src / name
        if origin.is_symlink() or not origin.is_file():
            raise ValueError("Unsafe notice source")
        content = origin.read_bytes()
        if hashlib.sha256(content).hexdigest() != checksum:
            raise ValueError("Notice digest mismatch")
        files[name] = content
    display = files["README.md"].decode("utf-8-sig").split("## 来源", 1)[0]
    for name, content in files.items():
        target = dest / name
        if target.is_symlink() or (target.exists() and target.read_bytes() != content):
            raise ValueError("Different notice already exists")
    dest.mkdir(exist_ok=True, parents=True)
    for name, content in files.items():
        target = dest / name
        if not target.exists():
            with target.open("xb") as stream:
                stream.write(content)
        if target.read_bytes() != content:
            raise ValueError("Notice copy mismatch")
    links = "　".join(f'<a href="notices/{name}">{name}</a>' for name in files)
    return ('<details><summary>模型使用声明与许可</summary><pre>'
            + html.escape(display.strip()) + '</pre>' + links + '</details>')


def build(folders, dest: Path, labels=(), start=None, names=None, credits=None, notices=None):
    """Each comparison uses the same common gain. Page embeds stereo float samples exactly."""
    if not 1 <= len(folders) <= 6:
        raise ValueError("Supply between one and six runs")
    if not labels:
        labels = [f"自动替换 {n+1}" for n in range(len(folders))]
    if len(labels) != len(folders):
        raise ValueError("Label count does not match the number of runs")
    runs = [read_run(f) for f in folders]
    inputs = runs[0][0]
    for data, _ in runs[1:]:
        if [(x["id"], x["sha256"]) for x in data] != [(x["id"], x["sha256"]) for x in inputs]:
            raise ValueError("Runs have different inputs")
    names = names or {}
    credits = credits or {}
    payload = {}
    items = []
    for index, spec in enumerate(inputs):
        name = spec["id"]
        source = sound(Path(spec["path"]))
        source_hash = pcm_sha(source)
        payload[source_hash] = source
        versions = []
        peak = float(np.max(abs(source)))
        for folder, (_, report) in zip(folders, runs, strict=True):
            item = report["items"][index]
            if item["input_sha256"] != spec["sha256"]:
                raise ValueError("Source mismatch for " + name)
            if not item.get("output") and item["status"] == "failed":
                # Retain the manifest entry. Do not pass off the original as a rendered version.
                versions.append(dict(clip=None, **compact(item)))
                continue
            if item.get("source_pcm_sha256") != source_hash or not item.get("output"):
                raise ValueError("Missing mix or source PCM mismatch for " + name)
            path = (folder / item["output"]).resolve()
            if not path.is_relative_to(folder.resolve()) or sha(path) != item["output_sha256"]:
                raise ValueError("Invalid mix for " + name)
            audio = sound(path)
            key = pcm_sha(audio)
            if source.shape != audio.shape or key != item["pcm_sha256"]:
                raise ValueError("Wrong timeline or PCM digest for " + name)
            expected = np.zeros(len(source), dtype=bool)
            for c in item["cues"]:
                if c["status"] == "replaced":
                    low, high = (round(c[k] * SR) for k in ("start", "end"))
                    if not 0 <= low < high <= len(source):
                        raise ValueError("Invalid edit bounds for " + name)
                    expected[low:high] = True
            changed = (source.view("u4") != audio.view("u4")).any(axis=1)
            if ((changed & ~expected).any() or item["outside_changed_frames"] != 0
                    or int(changed.sum()) != item["changed_frames"]):
                raise ValueError("Unexpected audio changes for " + name)
            payload[key] = audio
            peak = max(peak, float(np.max(abs(audio))))
            versions.append(dict(clip=key, **compact(item)))
        items.append(dict(id=name, name=names.get(name, name), language=spec["language"],
                          source=source_hash, seconds=len(source)/SR, versions=versions,
                          gain=min(1, .94/max(.001,peak)), credit=credits.get(name, "")))
    if start and start not in {x["id"] for x in items}:
        raise ValueError("Unknown starting file")
    data = dict(items=items, start=start or items[0]["id"], rate=SR,
                runs=[dict(name=label, fingerprint=r["fingerprint"], summary=r["summary"])
                      for label, (_, r) in zip(labels, runs, strict=True)])
    dest.mkdir(exist_ok=True, parents=True)
    if not notices and any(c["index25"] for item in items for v in item["versions"] for c in v["cues"]):
        raise ValueError("Missing IndexTTS model notices")
    disclosure = _notices(notices, dest/"notices") if notices else ""
    write(dest/"index.json", data)
    page = dest/"Listen.html"
    js = json.dumps(data,ensure_ascii=False,allow_nan=False,separators=(",",":")).replace("<",r"\u003c")
    template = Path(__file__).with_suffix(".html").read_text("utf8")
    first,last=template.replace("/*DATA*/",js).replace("<!--NOTICES-->",disclosure).split("<!--PCM-->")
    with page.open("w",encoding="utf8",newline="\n") as f:
        f.write(first)
        for key,a in payload.items():
            f.write('<script type="application/octet-stream" id="pcm-'+html.escape(key)+'">')
            f.write(base64.b64encode(np.ascontiguousarray(a,dtype="<f4")).decode("ascii"))
            f.write("</script>\n")
        f.write(last)
    print(page, len(items), "recordings", len(payload), "stereo signals", page.stat().st_size, "bytes")
    return data


if __name__ == "__main__":
    ap=argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--run",type=Path,action="append",required=True)
    ap.add_argument("--name",action="append")
    ap.add_argument("--out",type=Path,required=True)
    ap.add_argument("--start")
    ap.add_argument("--names",type=Path)
    ap.add_argument("--credits",type=Path)
    ap.add_argument("--notices",type=Path,help="Local model notices with sha256.json")
    args=ap.parse_args()
    build(args.run,args.out,args.name,args.start,
          load(args.names) if args.names else None,
          load(args.credits) if args.credits else None, args.notices)
