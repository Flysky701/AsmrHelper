"""Verify or fetch Ownsei SFT48 Q5_K_M for Japanese to Chinese translation.

    python scripts/install_asmr_ownsei.py --download
    python scripts/install_asmr_ownsei.py --from-dir D:/offline/ownsei
    python scripts/install_asmr_ownsei.py --offline

The default is offline verification, including the project's shared official
llama.cpp b13368 Vulkan package. Use --weights-only when provisioning just the
model directory. No Python, executables or adapters from the model repo are run.
"""

from __future__ import annotations

import argparse
from pathlib import Path

if __package__:
    from .install_asmr_text import cli
    from .setup_asmr_remake_models import DEST, get, verify
else:
    from install_asmr_text import cli
    from setup_asmr_remake_models import DEST, get, verify

REPO = "yzk9/index-translate-asmr-9B"
REVISION = "260747b5571a480f9418b7f3d641ee6af75f34c8"
MODEL = "Ownsei-Index-Translate-9B-SFT48.Q5_K_M.gguf"
BASE = DEST / "ownsei-mt"
# Apache-2.0. The model checksum matches both the LFS object and the author's
# SHA256SUMS in this revision. Keep the source notices with the GGUF.
FILES = {
    "LICENSE": (11358, "cfc7749b96f63bd31c3c42b5c471bf756814053e847c10f3eb003417bc523d30"),
    "NOTICE": (480, "7cb5847530df7d3ab568cf7d94f198052ae379f45ccce8d6d441a4d29fb39944"),
    "README.md": (6396, "23777fe9ef22cd1f98cf8490ed40556c185d58e1cef5e7ab233ff742d6881226"),
    "SHA256SUMS": (1675, "53a2b95c9e7e92e5538b72a0a347f594c928a40e44211f2a639f12d7f4621d16"),
    MODEL: (6642544064, "143e5886bfa8e5fd5d47b4fd4a5f2f1cc67ba5d93be99176955eb5dee37264fb"),
}


def install(destination: Path, *, source: Path | None = None, download: bool = False) -> None:
    """Install only pinned weights and their notices, or check them in place."""
    if source is not None and download:
        raise ValueError("Select one installation source")
    for name, (size, digest) in FILES.items():
        target = destination / name
        if not target.resolve().is_relative_to(destination.resolve()):
            raise ValueError(f"Target escapes model directory: {target}")
        url = f"https://huggingface.co/{REPO}/resolve/{REVISION}/{name}"
        if source is not None:
            local = (source / name).resolve()
            if not target.exists() and not verify(local, size, digest):
                raise ValueError(f"Missing or corrupt source file: {name}")
            url = local.as_uri()
        get(url, target, size, digest, offline=not download and source is None)


def main() -> None:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--offline", action="store_true", help="Only verify local files")
    mode.add_argument("--download", action="store_true", help="Download missing pinned files")
    mode.add_argument("--from-dir", type=Path, help="Copy from a local model snapshot")
    parser.add_argument("--weights-only", action="store_true", help="Skip the shared llama.cpp CLI")
    args = parser.parse_args()
    if not args.weights_only:
        cli(offline=not args.download)
    install(BASE, source=args.from_dir, download=args.download)


if __name__ == "__main__":
    main()
