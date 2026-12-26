"""Install the pinned local Tencent Hy-MT2-1.8B translator or check it offline.

From the project root using Python 3.11 or 3.12:

    python scripts/install_hymt.py --download
    python scripts/install_hymt.py --from-dir D:/offline/Hy-MT2-1.8B
    python scripts/install_hymt.py --offline

Use either of the first two commands to populate models/asmr_remake/Hy-MT2-1.8B.
The second reads an unpacked copy of the same revision from disk. The last only
checks installed files, which is also the default. No model Python code is
fetched or evaluated. The translator uses the existing qwen_asr runtime.
"""

from __future__ import annotations

import argparse
from pathlib import Path

if __package__:
    from .setup_asmr_remake_models import DEST, get, verify
else:
    from setup_asmr_remake_models import DEST, get, verify


MODEL = "Hy-MT2-1.8B"
REVISION = "2518b5470cae9c6752518a7b2d2cdbebcde2e622"
# Fixed public Tencent revision, Apache-2.0. Never fetch the training scripts.
FILES = {
    "config.json": (1348, "da40c514cc74a5748a2e591b1b95fca4b7e94de05349abe4ea4164a82641de1a"),
    "generation_config.json": (
        221,
        "0e28667f1cb4c7b880b9223b2d87978f88e79ed7ae037de1021f826c18d4ed6f",
    ),
    "tokenizer_config.json": (
        165815,
        "53bd8581b601a8ee9caefeb988207de50b3fc0b733295bdf5ad68dec4cc0b07c",
    ),
    "chat_template.jinja": (
        654,
        "b7491ec0e9c869dfce20f2176758099bf248d979dd05530ede99deb21698acee",
    ),
    "special_tokens_map.json": (
        488,
        "bb9f59990034dae326581b9c62471523975417869f78a244b7ae2ce8cbb085eb",
    ),
    "tokenizer.json": (9527287, "b475bbef1b0b2fd57dcb865332b546475bd1ede2deb3bb91bafd0c047a8a530a"),
    "LICENSE.txt": (11629, "1af3c6dc0c697277cbb6b68720787c1caa43a79c5626bf9f19cd8c00de9c8cd4"),
    "README_CN.md": (13987, "ee8c3ada36155f2f6870e4a797ed99157e77c8634fc86cff12ed22e4320f5011"),
    "README.md": (15036, "75108245fe962dbcf0e95ca8f90d9ef7fa5515eb61a605fd4017ad5bb8ce4201"),
    "model.safetensors": (
        4077072784,
        "29e9117a44c79f81857613601968ff482d8a23c2d6736a1710bba9e5ca4762e5",
    ),
}


def install(destination: Path, *, source: Path | None = None, download: bool = False) -> None:
    """Check every file, refusing to overwrite unrecognized local weights."""
    if source is not None and download:
        raise ValueError("Select an offline source or a download")
    for name, (size, digest) in FILES.items():
        target = destination / name
        url = f"https://huggingface.co/tencent/{MODEL}/resolve/{REVISION}/{name}"
        if source is not None:
            candidate = source / name
            if not target.exists() and not verify(candidate, size, digest):
                raise ValueError(f"Missing or corrupt offline source file: {candidate}")
            url = candidate.resolve().as_uri()
        get(url, target, size, digest, offline=not download and source is None)


def main() -> None:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--offline", action="store_true", help="Verify only, without network access")
    mode.add_argument(
        "--download",
        action="store_true",
        help="Fetch missing pinned files from Tencent's Hugging Face repository",
    )
    mode.add_argument("--from-dir", type=Path, help="Copy missing files from a local snapshot")
    args = parser.parse_args()
    install(DEST / MODEL, source=args.from_dir, download=args.download)


if __name__ == "__main__":
    main()
