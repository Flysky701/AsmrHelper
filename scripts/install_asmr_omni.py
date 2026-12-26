"""Install the optional, non-commercial OmniVoice experiment into a private overlay.

Use the project's 64-bit Windows .venv (torch and torchaudio 2.10). No package
manager or package build runs. The only downloads are this fixed official model
revision and the hash-pinned wheels from PyPI. --offline checks existing files.
"""
from __future__ import annotations

import argparse
from importlib import metadata
from pathlib import Path
import sys
import sysconfig
from zipfile import ZipFile

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from scripts.setup_asmr_remake_models import DEST, ROOT, get  # noqa: E402


BASE = ROOT / ".tmp" / "asmr-bench" / "omni"
LIB = BASE / "lib"
REVISION = "3fc979d1cd72492cd679c5ac2611e0d7ac047ba1"
# SHA-256 of the files at https://huggingface.co/k2-fsa/OmniVoice
FILES = (
    ("README.md", 9424,
     "b5d645a1874baa96a460a0e3a7d5a262811d682d04ce235878a16d5fed287fd3"),
    ("audio_tokenizer/LICENSE", 9171,
     "ac933dc084d119bd20401956b90d11ae87c248b2da62622cd580d82cdf2fa049"),
    ("audio_tokenizer/README.md", 734,
     "e812bef85f582c8e6f54364d699ff74f0e9eb137a9e71bf2ebc1525198f09c4f"),
    ("audio_tokenizer/config.json", 2531,
     "eefb20806f7104e77c9a5277c9df0f9bb8826b08eb1d4e8ab2b9829b6ef9fac1"),
    ("audio_tokenizer/model.safetensors", 805665628,
     "fe7c5e8785e0a05833e1bfc3e002ec7f55af21e306b2e7154a448c1f54ccfb0d"),
    ("audio_tokenizer/preprocessor_config.json", 206,
     "ae61eea88558608ee2fa86d2aec9fce8d99a5ff75d09cb7651ccce21ae1d9084"),
    ("chat_template.jinja", 4168,
     "a55ee1b1660128b7098723e0abcd92caa0788061051c62d51cbe87d9cf1974d8"),
    ("config.json", 2238,
     "5e359117e13b420c5e0c925d4aba650d624767131f1d1746928f8b850d5dc372"),
    ("model.safetensors", 2450344112,
     "730839316de585f4c8298ec0e1712efc10fb19c6fa4e36eb741cb8d51ebcf6aa"),
    ("tokenizer.json", 11423986,
     "408f669b7e2b045fdf54201d815bd364e6667dbd845115da81239c40bc6dcfd1"),
    ("tokenizer_config.json", 533,
     "49f78845596a82bf15c83673794bdf9f76f812b11f60ab6a2239d9be65b00676"),
)
# PyPI release metadata, including the exact Windows ABI for native extensions.
WHEELS = (
    ("accelerate-1.16.0-py3-none-any.whl", 389390,
     "29/8e/d77aa769cf76472ede10e73e5c27ed22587ff12091fdd7408bc390f41af7",
     "180885b6d7b05a19dc2dd6f722c5ce930f615e81e9e5f79d3ca910ddb9e6859e"),
    ("braceexpand-0.1.7-py2.py3-none-any.whl", 5923,
     "fa/93/e8c04e80e82391a6e51f218ca49720f64236bc824e92152a2633b74cf7ab",
     "91332d53de7828103dcae5773fb43bc34950b0c8160e35e0f44c4427a3b85014"),
    ("click-8.5.1-py3-none-any.whl", 126163,
     "31/7d/164b7ffc8624fe9efb4221bf9af485d5c1e41b9ae118045d2b6dc5457d8b",
     "8bb5376d2006950386f8c6427613334a2acadc5f559cb80e638d00b4df957e37"),
    ("hf_xet-1.8.2-cp38-abi3-win_amd64.whl", 4147924,
     "1c/6a/4339ce338aac94277456b0e9fd6dde4c5673fce39980c23c62847777b704",
     "314b8ad7f03acfa754cbe42f4e3776da9b5f5e53ee833a5de529ed098cceaaa2"),
    ("huggingface_hub-1.33.0-py3-none-any.whl", 846435,
     "fc/16/963096d224b80909432dc16561a615fd33d2d13beef3ce4c63fa25e40867",
     "04e434b06e100eddbce9a6e817d72693a7884b10a79bd67ab48080d5c07eb899"),
    ("psutil-7.2.2-cp37-abi3-win_amd64.whl", 137737,
     "b4/90/e2159492b5426be0c1fef7acba807a03511f97c5f86b3caeda6ad92351a7",
     "eb7e81434c8d223ec4a219b5fc1c47d0417b12be7ea866e24fb5ad6e84b3d988"),
    ("transformers-5.3.0-py3-none-any.whl", 10661827,
     "b8/88/ae8320064e32679a5429a2c9ebbc05c2bf32cefb6e076f9b07f6d685a9b4",
     "50ac8c89c3c7033444fb3f9f53138096b997ebb70d4b5e50a2e810bf12d3d29a"),
    ("webdataset-1.0.2-py3-none-any.whl", 74956,
     "d9/00/aca6beb3658dab4ed3dbb41a78e6e7f31342e0b41d28088f205525751601",
     "3dbfced32b25c0d199c6b9787937b6f85742bc3c84f652c846893075c1c082d9"),
    ("omnivoice-0.2.1-py3-none-any.whl", 168460,
     "63/68/862ac66ab83a28e43400c8bf608ac5f1d6d16a0b583540d8bd9d4297b663",
     "23f113ef51116a16308b55c4c2ac9c08efca7dfb594802f5c8adfb7523313ccc"),
)


def _install(wheel: Path, lib: Path, *, verify_only: bool) -> int:
    """These nine ordinary wheels need only their importable payloads and metadata."""
    count = 0
    with ZipFile(wheel) as z:
        for info in z.infolist():
            if info.is_dir():
                continue
            path = lib / info.filename
            if not path.resolve().is_relative_to(lib.resolve()):
                raise ValueError(f"Unexpected wheel path: {info.filename}")
            if path.exists():
                # uv rewrites only RECORD to account for its generated CLI launchers.
                if not info.filename.endswith(".dist-info/RECORD") and path.read_bytes() != z.read(info):
                    raise ValueError(f"Unexpected local file, left intact: {path}")
            elif verify_only:
                raise FileNotFoundError(path)
            else:
                path.parent.mkdir(parents=True, exist_ok=True)
                with path.open("xb") as stream:
                    stream.write(z.read(info))
            count += 1
    return count


def _dependencies(lib: Path) -> None:
    from packaging.requirements import Requirement

    private = sorted(metadata.distributions(path=[str(lib)]), key=lambda d: d.name)
    if len(private) != len(WHEELS):
        raise RuntimeError(f"Unexpected packages in {lib}")
    sys.path.insert(0, str(lib))
    try:
        for package in private:
            for decl in package.requires or ():
                req = Requirement(decl)
                if req.marker and not req.marker.evaluate():
                    continue
                actual = metadata.version(req.name)
                if actual not in req.specifier:
                    raise RuntimeError(f"{package.name} needs {req}, found {actual}")
            print(f"checked {package.name}=={package.version}")
    finally:
        sys.path.pop(0)


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    modes = ap.add_mutually_exclusive_group()
    modes.add_argument("--offline", action="store_true", help="Verify only. Never download or install.")
    modes.add_argument("--from-cache", action="store_true", help="Install using verified local files only.")
    args = ap.parse_args()
    if sysconfig.get_platform() != "win-amd64":
        ap.error("The pinned native wheels are for 64-bit Windows x86.")
    print("Optional local research. OmniVoice model weights are CC BY-NC.")
    offline = args.offline or args.from_cache
    for filename, size, shard, sha256 in WHEELS:
        url = f"https://files.pythonhosted.org/packages/{shard}/{filename}"
        get(url, BASE / filename, size, sha256, offline=offline)
    for filename, size, sha256 in sorted(FILES, key=lambda row: row[1]):
        url = f"https://huggingface.co/k2-fsa/OmniVoice/resolve/{REVISION}/{filename}"
        get(url, DEST / "OmniVoice" / filename, size, sha256, offline=offline)
    count = sum(_install(BASE / wheel[0], LIB, verify_only=args.offline) for wheel in WHEELS)
    _dependencies(LIB)
    print(f"Verified {len(FILES)} model files and {count} wheel entries. Overlay: {LIB}")


if __name__ == "__main__":
    main()
