"""Content fingerprints for the offline replacement pipeline.

Model weights are streamed in full on each check. Reports, test audio and the
listening interface are outside the lock. Host observations are informational.
"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import platform
import subprocess

from . import common

_SCHEMA = 1
_ENVS = (".venv", ".runtimes/qwen_asr", ".runtimes/voxcpm2")
_PACKAGES = (
    "numpy scipy soundfile librosa numba soxr opencc rapidfuzz regex jieba wetext "
    "torch torchaudio torchcodec transformers accelerate tokenizers safetensors "
    "huggingface-hub sentencepiece einops qwen-asr qwen-omni-utils voxcpm "
    "ctranslate2 faster-whisper av onnxruntime triton flash-attn bitsandbytes"
).split()

# Probe metadata in the actual interpreter so the three environments cannot
# accidentally report the versions from whichever one launched this process.
_PROBE = """
import json, platform, sys
from importlib.metadata import PackageNotFoundError, version
packages = {}
for name in sys.argv[1:]:
    try:
        packages[name] = version(name)
    except PackageNotFoundError:
        packages[name] = None
print(json.dumps(dict(python=platform.python_version(),
                     implementation=platform.python_implementation(), packages=packages)))
"""


def _runtime(executable: Path) -> dict:
    extra = ("qwen-tts", "sox") if executable.parent.parent.name == "qwen_tts" else ()
    result = subprocess.run(
        [str(executable), "-I", "-B", "-X", "utf8", "-c", _PROBE, *_PACKAGES, *extra],
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=True,
        timeout=45,
    )
    return json.loads(result.stdout)


def _observations() -> dict:
    observed = {
        "utc": datetime.now(timezone.utc).isoformat(),
        "system": platform.system(),
        "machine": platform.machine(),
        "host_python": platform.python_version(),
    }
    try:
        probe = subprocess.run(
            [
                "nvidia-smi",
                "--query-gpu=index,name,driver_version,memory.total,memory.free",
                "--format=csv,noheader,nounits",
            ],
            capture_output=True,
            text=True,
            encoding="utf8",
            errors="replace",
            check=True,
            timeout=5,
        )
        observed["gpu"] = probe.stdout.strip().splitlines()
        observed["gpu_fields"] = "index,name,driver_version,total_MiB,free_MiB"
    except (OSError, subprocess.SubprocessError):
        observed["gpu"] = None
    return observed


def _model_files(folder: Path, *, source_only: bool = False) -> list[Path]:
    if not folder.is_dir():
        raise FileNotFoundError(folder)
    files = []
    for path in folder.rglob("*"):
        if any(s.startswith(".") or s == "__pycache__" for s in path.relative_to(folder).parts):
            continue
        if not path.is_file():
            continue
        if source_only and path.suffix != ".py":
            continue
        if path.name.lower() in {
            "license",
            "notice",
            "readme",
            "license.txt",
        } or path.suffix.lower() in {
            ".md",
            ".pyc",
            ".pyo",
            ".lock",
            ".part",
            ".tmp",
            ".incomplete",
        }:
            continue
        files.append(path)
    if not files:
        raise FileNotFoundError(f"No model inputs in {folder}")
    return files


def _paths(config: dict) -> list[Path]:
    root = common.ROOT
    files = list((root / "src/asmr_remake").glob("*.py"))
    if not files:
        raise FileNotFoundError("Missing src/asmr_remake source files")
    cli = root / "scripts/asmr_replace.py"
    if cli.is_file():
        files.append(cli)
    for directory in (
        common.ASR,
        common.ALIGN,
        common.TTS,
        common.EXTRA / common.MT,
        common.MODELS / "whisper/large-v3",
    ):
        files.extend(_model_files(directory))
    files.append(common.EXTRA / "denoiser.safetensors")
    files.extend(_model_files(common.EXTRA / "lib/inworld", source_only=True))
    optional = []
    if config.get("qwen_voice", False):
        base = common.MODELS / "qwen3tts/models--Qwen--Qwen3-TTS-12Hz-1.7B-Base"
        optional.append((base, ("model.safetensors", "speech_tokenizer/model.safetensors")))
    if config.get("hymt", False):
        optional.append((common.EXTRA / "Hy-MT2-1.8B", ("model.safetensors",)))
    if config.get("ownsei", False):
        from .ownsei import lock_files
        files.extend(lock_files())
    if config.get("q35", False):
        from .dialogue import lock_files as q35_files
        files.extend(q35_files())
    if config.get("omni", False):
        optional.append((common.EXTRA / "OmniVoice", ("model.safetensors","audio_tokenizer/model.safetensors")))
        overlay=root / ".tmp/asmr-bench/omni/lib"
        if not (overlay / "omnivoice/__init__.py").is_file():
            raise FileNotFoundError(overlay / "omnivoice")
        files.extend(_model_files(overlay))
    for folder, weights in optional:
        # A repository may already contain configs while the checkpoint is still a .part.
        for name in weights:
            if not (folder / name).is_file() or not (folder / name).stat().st_size:
                raise FileNotFoundError(folder / name)
        files.extend(_model_files(folder))
    return sorted(set(files), key=lambda path: path.as_posix())


def _state(path: Path) -> tuple:
    info = path.stat()
    return info.st_size, info.st_mtime_ns, info.st_ino


def _fingerprint(data: dict) -> str:
    return common.digest(
        {k: v for k, v in data.items() if k not in {"observations", "fingerprint"}}
    )


def snapshot(config: dict) -> dict:
    """Capture paths relative to the project, full SHA-256 values and package versions."""
    if not isinstance(config, dict):
        raise TypeError("Expected a configuration object")
    config = json.loads(json.dumps(config, allow_nan=False, sort_keys=True))
    paths = _paths(config)
    original = {p: _state(p) for p in paths}
    tail = "Scripts/python.exe" if os.name == "nt" else "bin/python"
    environments = _ENVS + ((".runtimes/qwen_tts",) if config.get("qwen_voice", False) else ())
    runtimes = {env: _runtime(common.ROOT / env / tail) for env in environments}
    with ThreadPoolExecutor(max_workers=2) as pool:
        files = {
            p.relative_to(common.ROOT).as_posix(): {"sha256": sha, "bytes": original[p][0]}
            for p, sha in zip(paths, pool.map(common.sha, paths), strict=True)
        }
    if _paths(config) != paths or any(_state(p) != state for p, state in original.items()):
        raise RuntimeError("Replacement inputs changed while computing hashes. Retry the snapshot.")
    data = {
        "schema": _SCHEMA,
        "config": config,
        "files": files,
        "runtimes": runtimes,
        "observations": _observations(),
    }
    data["fingerprint"] = _fingerprint(data)
    return data


def seal(path: Path, config: dict) -> dict:
    """Exclusively create a new lock. Never replace an existing experiment lock."""
    if path.exists():
        raise FileExistsError(path)
    data = snapshot(config)
    text = json.dumps(data, ensure_ascii=False, indent=2, allow_nan=False) + "\n"
    path.parent.mkdir(exist_ok=True, parents=True)
    with path.open("x", encoding="utf8", newline="\n") as stream:
        stream.write(text)
    return data


def verify(path: Path) -> dict:
    """Verify lock integrity, then re-discover all tracked inputs and rehash their contents."""
    data = common.load(path)
    if (
        not isinstance(data, dict)
        or data.get("schema") != _SCHEMA
        or not all(isinstance(data.get(k), dict) for k in ("config", "files", "runtimes"))
        or _fingerprint(data) != data.get("fingerprint")
    ):
        raise ValueError("Invalid replacement lock or fingerprint")
    current = snapshot(data["config"])
    if current["fingerprint"] != data["fingerprint"]:
        changed = []
        for section in ("files", "runtimes"):
            before, now = data[section], current[section]
            for name in sorted(before.keys() | now.keys()):
                if before.get(name) != now.get(name):
                    changed.append(name)
        raise ValueError("Replacement fingerprint mismatch: " + ", ".join(changed[:12]))
    return data
