"""Fetch the pinned local MT and speech isolation models, validating each download."""
from __future__ import annotations

import argparse
import hashlib
import shutil
import time
import urllib.request
from pathlib import Path
from zipfile import ZipFile

ROOT = Path(__file__).resolve().parents[1]
DEST = ROOT / "models" / "asmr_remake"
MT_REF = "cdbee75f17c01a7cc42f958dc650907174af0554"
MT = "Qwen3-4B-Instruct-2507"
VOICE_REF = "9b0285b3fe8403aa8e2f1dbb2165a80a4294c970"
WHEEL = "inworld_voice_isolation-1.0.0-py3-none-any.whl"
PACKAGES = {
    "https://files.pythonhosted.org/packages/71/2c/b6ca545c08adbbb877367bf8c7228390f787f18c9d2730877216fdc05b2e/" + WHEEL:
        (WHEEL, 58080, "0691e3a536f6f66dd32163355dd16324bfbe01a50c23fd3294df28b01ce3df0b"),
    f"https://huggingface.co/inworld/voice-isolator/resolve/{VOICE_REF}/denoiser.safetensors":
        ("denoiser.safetensors", 256260128, "647335a6aeb4dc706b895532c209d51e0e84a4849d17b339f00d4392a050ae53"),
}
# Regular HF files use their git blob identifier. Large objects use SHA-256.
QWEN = [
    ("LICENSE", 11343, "6634c8cc3133b3848ec74b9f275acaaa1ea618ab"),
    ("config.json", 727, "6988f134db143052042f2bd6e0c897bc6a605189"),
    ("generation_config.json", 238, "432531a002c181a19de338313d2375e9d7494d7e"),
    ("merges.txt", 1671839, "20024bfe7c83998e9aeaf98a0cd6a2ce6306c2f0"),
    ("model-00001-of-00003.safetensors", 3957900840, "75311d91bb08cf0b882913da464a1e722a31fb44db35208663487efb7a3d8ed6"),
    ("model-00002-of-00003.safetensors", 3987450520, "0b48adbb1f60e901153d91907ba11ce63bd4b8b584482e730f48808d055dfba1"),
    ("model-00003-of-00003.safetensors", 99630640, "7dd39ccca5e4de123c74c14af44c9bf2eb75df33b4614382af0134528e060d5d"),
    ("model.safetensors.index.json", 32819, "4747b0297d3109f14db49886972e3369c9a00b2a"),
    ("tokenizer.json", 11422654, "aeb13307a71acd8fe81861d94ad54ab689df773318809eed3cbe794b4492dae4"),
    ("tokenizer_config.json", 9377, "51c1be0d9192e7f6e6596de71d0f07d58fbc32ac"),
    ("vocab.json", 2776833, "4783fe10ac3adce15ac8f358ef5462739852c569"),
]


def verify(path: Path, length: int, digest: str) -> bool:
    if not path.is_file() or path.stat().st_size != length:
        return False
    h = hashlib.sha256() if len(digest) == 64 else hashlib.sha1(usedforsecurity=False)
    if len(digest) == 40:
        h.update(f"blob {length}\0".encode())
    with path.open("rb") as f:
        while data := f.read(4 * 1024**2):
            h.update(data)
    return h.hexdigest() == digest


def get(url: str, path: Path, length: int, digest: str, *, offline: bool) -> None:
    if path.exists():
        if not verify(path, length, digest):
            raise ValueError(f"Unrecognised or corrupt file, left intact: {path}")
        print("verified", path.name, flush=True)
        return
    if offline:
        raise FileNotFoundError(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".partial")
    for attempt in range(5):
        if verify(tmp, length, digest):
            break
        if tmp.exists() and tmp.stat().st_size >= length:
            raise ValueError(f"Invalid temporary download, expected {digest}: {tmp}")
        start = tmp.stat().st_size if tmp.exists() else 0
        headers = {"User-Agent": "ASMRHelper-offline-setup/1.0", "Accept-Encoding": "identity"}
        if start:
            headers["Range"] = f"bytes={start}-"
        req = urllib.request.Request(url, headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=75) as response:
                if response.status == 206:
                    crange = response.headers.get("Content-Range", "")
                    if not crange.startswith(f"bytes {start}-"):
                        raise ValueError(f"Unexpected content range for {path.name}")
                else:
                    start = 0
                with tmp.open("ab" if start else "wb") as f:
                    prev = start
                    while block := response.read(2**20):
                        if f.tell() + len(block) > length:
                            raise ValueError(f"Unexpected length: {path.name}")
                        f.write(block)
                        if f.tell() - prev >= 256 * 2**20:
                            print(path.name, f.tell(), "/", length, flush=True)
                            prev = f.tell()
        except (OSError, TimeoutError) as exc:
            print(path.name, type(exc).__name__, attempt + 1, flush=True)
            if attempt == 4:
                raise
            time.sleep(2**attempt)
        if tmp.exists() and tmp.stat().st_size == length:
            break
    if not verify(tmp, length, digest):
        raise ValueError(f"Checksum error: {path.name}")
    tmp.replace(path)
    print("downloaded + verified", path.name, flush=True)


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--offline", action="store_true", help="Verify local files only")
    ap.add_argument("--only", choices=["mt", "voice", "both"], default="both")
    args = ap.parse_args()
    if args.only != "mt":
        for url, (name, n, sha) in PACKAGES.items():
            get(url, DEST / name, n, sha, offline=args.offline)
        with ZipFile(DEST / WHEEL) as archive:
            for item in archive.namelist():
                if item.startswith("inworld/") and item.endswith(".py"):
                    out = DEST / "lib" / item
                    if not out.resolve().is_relative_to((DEST / "lib").resolve()):
                        raise ValueError(item)
                    if out.exists():
                        if out.read_bytes() != archive.read(item):
                            raise ValueError(f"Unrecognised local module: {out}")
                        continue
                    if args.offline:
                        raise FileNotFoundError(out)
                    out.parent.mkdir(parents=True, exist_ok=True)
                    with archive.open(item) as r, out.open("xb") as w:
                        shutil.copyfileobj(r, w)
    if args.only != "voice":
        for name, n, sha in sorted(QWEN, key=lambda p: p[1]):
            url = f"https://huggingface.co/Qwen/{MT}/resolve/{MT_REF}/{name}"
            get(url, DEST / MT / name, n, sha, offline=args.offline)


if __name__ == "__main__":
    main()
