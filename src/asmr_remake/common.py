"""File and audio contracts shared across the isolated model runtimes."""
from __future__ import annotations

import hashlib
import json
import math
import os
import struct
from pathlib import Path
import re
from typing import Any

import numpy as np
import soundfile as sf
from scipy import signal

ROOT = Path(__file__).resolve().parents[2]
SR = 48000
LANGUAGES = {
    "zh": "Chinese", "ja": "Japanese", "it": "Italian", "en": "English",
    "ko": "Korean", "es": "Spanish", "fr": "French", "de": "German",
    "pt": "Portuguese", "ru": "Russian",
}
MT = "Qwen3-4B-Instruct-2507"
MODELS = ROOT / "models"
ASR = MODELS / "qwen3asr" / "Qwen3-ASR-1.7B"
ALIGN = MODELS / "qwen3asr" / "Qwen3-ForcedAligner-0.6B"
EXTRA = MODELS / "asmr_remake"
TTS = MODELS / "voxcpm2"
SCHEMA = 1


def sha(path: Path) -> str:
    with path.open("rb") as src:
        return hashlib.file_digest(src, "sha256").hexdigest()


def digest(obj: Any) -> str:
    return hashlib.sha256(json.dumps(obj, ensure_ascii=False, sort_keys=True, allow_nan=False,
                                     separators=(",", ":")).encode("utf8")).hexdigest()


def pcm_sha(x: np.ndarray) -> str:
    return hashlib.sha256(np.ascontiguousarray(x, dtype="<f4")).hexdigest()


def seed_for(seed: int, *parts: Any) -> int:
    return int(digest([seed, *parts])[:8], 16) % (2**31 - 1)


def load(path: Path) -> Any:
    return json.loads(path.read_text("utf-8-sig"))


def write(path: Path, obj: Any) -> None:
    text = json.dumps(obj, ensure_ascii=False, indent=2, allow_nan=False)
    path.parent.mkdir(exist_ok=True, parents=True)
    tmp = path.with_name(path.name + ".part")
    tmp.write_text(text + "\n", encoding="utf8")
    os.replace(tmp, path)


def sound(path: Path, mono: bool = False) -> np.ndarray:
    x, sr = sf.read(path, always_2d=True, dtype="float32")
    if not len(x) or not np.isfinite(x).all():
        raise ValueError(f"Empty or nonfinite audio: {path.name}")
    if x.shape[1] > 2:
        raise ValueError("A multichannel track requires an explicit stereo mixdown")
    if sr != SR:
        g = math.gcd(int(sr), SR)
        x = signal.resample_poly(x, SR // g, int(sr) // g, axis=0).astype("f")
    if mono:
        return x.mean(axis=1)
    return x if x.shape[1] == 2 else np.repeat(x, 2, axis=1)


def save_audio(path: Path, x: np.ndarray) -> None:
    x = np.asarray(x, dtype="<f4")
    if not len(x) or x.ndim not in (1, 2) or not np.isfinite(x).all():
        raise ValueError(f"Invalid audio for {path.name}")
    path.parent.mkdir(exist_ok=True, parents=True)
    temp = path.with_name(path.name + ".part")
    # Avoid the wall-clock PEAK chunk produced by many libsndfile versions.
    channels = 1 if x.ndim == 1 else x.shape[1]
    if channels not in (1,2) or x.nbytes > 2**32-60:
        raise ValueError("Split huge or multichannel tracks before WAV export")
    header = struct.pack("<4sI4s4sIHHIIHHH4sII4sI", b"RIFF", 50 + x.nbytes,
                         b"WAVE", b"fmt ", 18, 3, channels, SR, SR*channels*4, channels*4, 32,
                         0, b"fact", 4, len(x), b"data", x.nbytes)
    with temp.open("wb") as f:
        f.write(header)
        f.write(np.ascontiguousarray(x,dtype="<f4").tobytes())
    os.replace(temp, path)


def clean_text(text: str) -> str:
    return re.sub(r"\s+", " ", text).strip()


def read_items(path: Path) -> list[dict[str, Any]]:
    raw = load(path)
    if not isinstance(raw, dict) or not isinstance(raw.get("items"), list) or not raw["items"]:
        raise ValueError("Expected a non-empty items list")
    found = set()
    rows = []
    for spec in raw["items"]:
        item_id = spec["id"]
        if not re.fullmatch(r"[a-zA-Z0-9_-]{1,64}", item_id) or item_id.casefold() in found:
            raise ValueError(f"Unsafe or duplicate clip identifier: {item_id!r}")
        if item_id.casefold() in {"aux", "prn", "nul", "con"} or re.fullmatch(
                r"(com|lpt)[1-9]", item_id.casefold()):
            raise ValueError(f"Reserved identifier: {item_id}")
        found.add(item_id.casefold())
        source = (path.parent / spec["path"]).absolute()
        actual = sha(source)
        if spec.get("sha256") and actual != spec["sha256"]:
            raise ValueError(f"Input hash mismatch: {item_id}")
        lang = spec.get("language", "auto").lower()
        if lang not in LANGUAGES and lang != "auto":
            raise ValueError(f"Unsupported input language: {lang}")
        rows.append(dict(id=item_id, path=str(source), sha256=actual, language=lang))
    return rows
