"""Offline verbatim transcription. Silero VAD annotates time, never cuts the guide."""

from __future__ import annotations

import math
import os
from pathlib import Path

import numpy as np

from .analysis_audio import asr_audio, link
from .common import MODELS, SR, sound

_MODEL = MODELS / "whisper" / "large-v3"
_ASR_SR = 16000


def _windows_dll_path(torch):
    # Keep this handle alive during inference. CT2 loads cuBLAS lazily on Windows.
    if os.name == "nt":
        directory = Path(torch.__file__).resolve().parent / "lib"
        if directory.is_dir():
            return os.add_dll_directory(str(directory))
    return None


def _load(device: str, threads: int):
    # A missing tokenizer may otherwise make the library try a remote fallback.
    for name in ("model.bin", "tokenizer.json", "config.json"):
        if not (_MODEL / name).is_file():
            raise FileNotFoundError(_MODEL / name)
    from faster_whisper import WhisperModel

    return WhisperModel(
        str(_MODEL),
        device=device,
        compute_type="float16" if device == "cuda" else "int8",
        cpu_threads=threads,
        local_files_only=True,
    )


def _vad(audio: np.ndarray) -> list[dict]:
    if not np.any(audio):
        return []
    from faster_whisper.vad import VadOptions, get_speech_timestamps

    options = VadOptions(min_silence_duration_ms=250, speech_pad_ms=80)
    regions = get_speech_timestamps(audio, vad_options=options, sampling_rate=_ASR_SR)
    return [
        {"start": float(s["start"]) / _ASR_SR, "end": float(s["end"]) / _ASR_SR} for s in regions
    ]


def _annotate(audio: np.ndarray, name: str, errors: dict) -> list[dict]:
    try:
        return _vad(audio)
    except Exception as error:
        # ONNX Runtime has several exception types deriving directly from
        # Exception. Surface the auxiliary failure without discarding Whisper.
        errors[name] = f"{type(error).__name__}: {error}"[:300]
        return []


def _decode(model, audio: np.ndarray, language: str):
    parts, info = model.transcribe(
        audio,
        language=None if language == "auto" else language,
        beam_size=5,
        word_timestamps=True,
        temperature=0.0,
        vad_filter=False,
        condition_on_previous_text=False,
        hallucination_silence_threshold=1.4,
    )
    # Decoding is lazy. A GPU failure can occur after transcribe has returned.
    return list(parts), info


def _gaps(spans: list[dict], vad: list[dict], duration: float, silent: bool) -> list[dict]:
    """Return all unmatched intervals. No VAD evidence alone cannot prove silence."""
    events = {0.0: [0, 0], duration: [0, 0]}
    for index, rows in enumerate((spans, vad)):
        for row in rows:
            start = max(0.0, min(duration, row["start"]))
            end = max(0.0, min(duration, row["end"]))
            if end > start:
                events.setdefault(start, [0, 0])[index] += 1
                events.setdefault(end, [0, 0])[index] -= 1
    covered = active = 0
    last = 0.0
    gaps = []
    for t, (d_words, d_vad) in sorted(events.items()):
        if not covered and t > last:
            kind = "silence" if silent else ("unrecognized" if active else "no_vad")
            if gaps and gaps[-1]["status"] == kind and gaps[-1]["end"] == last:
                gaps[-1]["end"] = t
            else:
                gaps.append({"start": last, "end": t, "status": kind})
        covered += d_words
        active += d_vad
        last = t
    return gaps


def _number(value) -> float | None:
    return float(value) if value is not None and math.isfinite(value) else None


def _transcript(segments: list) -> tuple[str, list, list, list]:
    parts, words, coverage = [], [], []
    for item in segments:
        prob = _number(item.no_speech_prob)
        log = _number(item.avg_logprob)
        first = len(words)
        for w in item.words or ():
            confidence = _number(w.probability)
            words.append(
                {
                    "text": w.word,
                    "start": float(w.start),
                    "end": float(w.end),
                    "confidence": confidence,
                    "low_confidence": confidence is None or confidence < 0.5,
                }
            )
        part = {
            "text": item.text,
            "start": float(item.start),
            "end": float(item.end),
            "avg_logprob": log,
            "no_speech_prob": prob,
            "low_confidence": log is None or log < -1 or prob is None or prob > 0.6,
            "word_start": first,
            "word_end": len(words),
        }
        parts.append(part)
        aligned = [w for w in words[first:] if w["text"].strip() and w["start"] < w["end"]]
        if aligned:
            coverage.extend(aligned)
        elif item.text.strip():
            coverage.append(part)
    return "".join(p["text"] for p in parts).strip(), words, parts, coverage


def _gpu_error(error: Exception) -> bool:
    text = str(error).lower()
    return any(
        key in text
        for key in ("cuda", "cublas", "cudnn", "gpu", "float16", "out of memory", "nvidia", "dll")
    )


class _Recognizer:
    def __init__(self, torch, device: str, config: dict):
        if device not in {"cpu", "cuda"}:
            raise ValueError("Whisper device must be cpu or cuda")
        self.device = device
        self.fallback = None
        self.allow_cpu = config.get("whisper_cpu_fallback", True)
        self.threads = config.get("whisper_cpu_threads", 4)
        if not isinstance(self.allow_cpu, bool):
            raise ValueError("whisper_cpu_fallback must be boolean")
        if not isinstance(self.threads, int) or isinstance(self.threads, bool) or self.threads < 1:
            raise ValueError("whisper_cpu_threads must be a positive integer")
        self._dll = None
        try:
            if device == "cuda":
                if not torch.cuda.is_available():
                    raise RuntimeError("CUDA unavailable")
                self._dll = _windows_dll_path(torch)
            self.model = _load(device, self.threads)
        except (OSError, RuntimeError, ValueError) as error:
            self._cpu_fallback(error)

    def _cpu_fallback(self, error: Exception) -> None:
        if self.device != "cuda" or not self.allow_cpu or not _gpu_error(error):
            raise error
        self.fallback = f"{type(error).__name__}: {error}"[:300]
        self.device = "cpu"
        self.model = None
        self.model = _load("cpu", self.threads)

    def __call__(self, task: dict) -> dict:
        language = (task.get("language") or "auto").lower()
        guide = sound(Path(task["guide"]))
        source = sound(Path(task["source"]))
        if source.shape != guide.shape:
            raise ValueError("source and guide must share the same timeline")
        duration = len(guide) / SR
        data = asr_audio(link(guide), False)
        vad_errors = {}
        vad = _annotate(data, "guide", vad_errors)
        original = data if np.array_equal(source, guide) else asr_audio(link(source), False)
        source_vad = vad if original is data else _annotate(original, "source", vad_errors)
        silent = not np.any(guide) and not np.any(source)
        segments, info = [], None
        if np.any(data):
            try:
                segments, info = _decode(self.model, data, language)
            except (OSError, RuntimeError, ValueError) as error:
                self._cpu_fallback(error)
                segments, info = _decode(self.model, data, language)
        text, words, parts, coverage = _transcript(segments)
        status = "ok"
        if not text:
            status = "silence" if silent else "unrecognized"
        elif any(row["low_confidence"] for row in parts + words):
            status = "low_confidence"
        gaps = _gaps(coverage, vad + source_vad, duration, silent)
        for gap in gaps:
            a, b = round(gap["start"] * SR), round(gap["end"] * SR)
            if b > a and not np.any(guide[a:b]) and not np.any(source[a:b]):
                gap["status"] = "silence"
            elif gap["status"] == "no_vad" and vad_errors:
                gap["status"] = "vad_unavailable"
        return {
            "text": text,
            "language": getattr(info, "language", None)
            or ("und" if language == "auto" else language),
            "language_forced": language != "auto",
            "language_probability": _number(getattr(info, "language_probability", None))
            if language == "auto"
            else None,
            "words": words,
            "parts": parts,
            "duration_s": duration,
            "vad": vad,
            "source_vad": source_vad,
            "vad_errors": vad_errors,
            "gaps": gaps,
            "status": status,
            "device": self.device,
            "compute_type": "float16" if self.device == "cuda" else "int8",
            "fallback": self.fallback,
        }


def recognizer(torch, device: str, config: dict):
    """Create one reusable local large-v3 recorder.

    CUDA uses float16. Set whisper_cpu_fallback=False to surface a CUDA failure
    instead of retrying the entire take on CPU int8. whisper_cpu_threads defaults
    to four. Gaps label VAD-positive unmatched spans and other unaligned spans
    separately. Word/segment confidence flags never remove transcript evidence.
    """
    return _Recognizer(torch, device, config)
