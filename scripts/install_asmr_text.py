"""Install the pinned local language model and isolated llama.cpp CLI for translation."""
from __future__ import annotations

import argparse
import hashlib
from pathlib import Path
import sys
from zipfile import ZipFile

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from scripts.setup_asmr_remake_models import DEST, get  # noqa: E402

BASE=DEST/"qwen35-text"
BIN=BASE/"bin"
ARCHIVE="llama-b13368-bin-win-vulkan-x64.zip"
MODEL="Qwen3.5-9B-Q6_K.gguf"
REVISION="3885219b6810b007914f3a7950a8d1b469d598a5"


def cli(offline:bool):
    package=BASE/ARCHIVE
    get("https://github.com/ggml-org/llama.cpp/releases/download/b13368/"+ARCHIVE,
        package,30696248,"77549767d85ad0fa04d8c5823394baad7b24ee032e2f444b065c65d51e125a07",
        offline=offline)
    with ZipFile(package) as archive:
        for info in archive.infolist():
            name=Path(info.filename).name
            if not name.lower().endswith(".dll") and name not in ("llama-completion.exe","llama-cli.exe","LICENSE"):
                continue
            if not name.isascii() or not all(c in "._-+" or c.isalnum() for c in name):
                raise ValueError(f"Unsafe internal name {name!r}")
            path=BIN/name
            if not path.resolve().is_relative_to(BIN.resolve()):
                raise ValueError(name)
            data=archive.read(info)
            if not path.exists() and not offline:
                BIN.mkdir(parents=True,exist_ok=True)
                with path.open("xb") as out:
                    out.write(data)
            if hashlib.sha256(data).digest()!=hashlib.sha256(path.read_bytes()).digest():
                raise ValueError(f"Modified dependency: {path}")
    if not (BIN/"llama-completion.exe").is_file():
        raise FileNotFoundError("Expected llama-completion.exe in the official release")


def main():
    ap=argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--offline",action="store_true")
    ap.add_argument("--cli-only",action="store_true")
    args=ap.parse_args()
    cli(args.offline)
    if not args.cli_only:
        get(f"https://huggingface.co/unsloth/Qwen3.5-9B-GGUF/resolve/{REVISION}/"+MODEL,
            BASE/MODEL,7458301152,"91898433cf5ce0a8f45516a4cc3e9343b6e01d052d01f684309098c66a326c59",
            offline=args.offline)


if __name__=="__main__":
    main()
