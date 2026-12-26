"""Research-only CPU inference for TransWithAI/Whisper-Vad-EncDec-ASMR-onnx.

The official ONNX graph emits frame_logits, despite the short example calling
the output probabilities. Convert exactly once, as in the upstream inference
script. Segment positions are candidate speech regions, never edit instructions.

Local assets: TransWithAI/Whisper-Vad-EncDec-ASMR-onnx (MIT), revision
6ac29e2cbf2f4f8e9b639861766a8639dd666e9c in model/, and the preprocessor
from openai/whisper-base revision e37978b90ca9030d5170a5c07aadb050351a65bb
in processor/. No model code, tokenizer, ASR weights or audio uploads needed.
"""

from __future__ import annotations

import math
from pathlib import Path

import numpy as np
from scipy import signal, special

SAMPLE_RATE = 16000
SAMPLES_PER_FRAME = 320
FRAMES_PER_CHUNK = 1500
CHUNK = SAMPLES_PER_FRAME * FRAMES_PER_CHUNK
FPS = SAMPLE_RATE // SAMPLES_PER_FRAME
DEFAULT_ROOT = Path(__file__).resolve().parents[2] / "models" / "asmr_eval" / "asmrvad"


def _probabilities(data: np.ndarray) -> np.ndarray:
    p = np.asarray(data)
    if p.ndim != 1 or not np.isfinite(p).all() or np.any((p < 0) | (p > 1)):
        raise ValueError("Expected a finite vector of probabilities in [0, 1]")
    return p


def speech_segments(probabilities: np.ndarray, duration_s: float) -> list[tuple[float, float]]:
    """Use the upstream 0.5/0.35 hysteresis and duration defaults on the 20 ms grid.

    The upstream script floors 250 ms and 30 ms to 12 and 1 frames respectively.
    Omit any region wholly inside Whisper padding, and clip the last partial frame.
    """
    p = _probabilities(probabilities)
    if not np.isfinite(duration_s) or not 0 <= duration_s <= len(p) / FPS:
        raise ValueError("Duration must be finite and covered by the supplied frames")
    start = pending = None
    spans = []
    for i, value in enumerate(p):
        if value >= 0.5:
            if start is None:
                start = i
            pending = None
        elif start is not None and value < 0.35:
            if pending is None:
                pending = i
            elif i - pending >= 5:
                if pending - start >= 12:
                    spans.append((start, pending))
                start = pending = None
    if start is not None and len(p) - start >= 12:
        spans.append((start, len(p)))
    result = []
    for a, b in spans:
        if a / FPS >= duration_s:
            break
        left = max(0, a - 1) / FPS
        right = min(duration_s, (b + 1) / FPS)
        result.append((left, right))
    return result


def measure_window(
    probabilities: np.ndarray,
    segments: list[tuple[float, float]],
    start: float,
    end: float,
) -> dict:
    """Report time-weighted overlap with a coarse interval, not accuracy."""
    p = _probabilities(probabilities)
    if not 0 <= start < end <= len(p) / FPS:
        raise ValueError("Expected a nonempty interval within the recording")
    frames = np.arange(len(p))
    weights = np.maximum(0.0, np.minimum((frames + 1) / FPS, end) - np.maximum(frames / FPS, start))
    pieces = [(max(start, a), min(end, b)) for a, b in segments if a < end and b > start]
    overlap = sum(b - a for a, b in pieces)
    return {
        "start": start,
        "end": end,
        "duration_s": end - start,
        "mean_probability": float(np.average(p, weights=weights)),
        "max_probability": float(np.max(p[weights > 0])),
        "threshold_s": float(weights[p >= 0.5].sum()),
        "overlap_s": overlap,
        "coverage": overlap / (end - start),
        "overlaps": pieces,
    }


class WhisperASMRVad:
    """Load only the local ONNX graph and official feature configuration."""

    def __init__(self, root: Path = DEFAULT_ROOT, *, threads: int = 4):
        import onnxruntime as ort
        from transformers import WhisperFeatureExtractor

        if threads < 1:
            raise ValueError("threads must be positive")
        root = Path(root)
        self.extractor = WhisperFeatureExtractor.from_pretrained(
            root / "processor", local_files_only=True
        )
        config = ort.SessionOptions()
        config.intra_op_num_threads = threads
        config.inter_op_num_threads = 1
        self.session = ort.InferenceSession(
            str(root / "model" / "model.onnx"),
            sess_options=config,
            providers=["CPUExecutionProvider"],
        )
        self.input_name = self.session.get_inputs()[0].name
        if self.session.get_outputs()[0].name != "frame_logits":
            raise ValueError("Expected the published ONNX graph with frame_logits output")

    def predict(self, mono: np.ndarray, sr: int) -> dict:
        """Return raw logits, probabilities and timestamps for one mono recording."""
        x = np.asarray(mono)
        if x.ndim != 1 or not len(x) or x.dtype.kind != "f" or not np.isfinite(x).all():
            raise ValueError("Expected a nonempty finite mono float recording")
        if not isinstance(sr, (int, np.integer)) or sr <= 0 or isinstance(sr, bool):
            raise ValueError("Expected a positive integer sample rate")
        duration = len(x) / int(sr)
        count = (len(x) * FPS + int(sr) - 1) // int(sr)
        if sr != SAMPLE_RATE:
            factor = math.gcd(int(sr), SAMPLE_RATE)
            x = signal.resample_poly(x, SAMPLE_RATE // factor, int(sr) // factor)
        outputs = []
        for i in range(0, len(x), CHUNK):
            piece = np.asarray(x[i : i + CHUNK], dtype=np.float32)
            chunk = np.pad(piece, (0, CHUNK - len(piece)))
            mel = self.extractor(
                chunk, sampling_rate=SAMPLE_RATE, return_tensors="np"
            ).input_features
            (logits,) = self.session.run(["frame_logits"], {self.input_name: mel})
            if logits.shape != (1, FRAMES_PER_CHUNK) or not np.isfinite(logits).all():
                raise ValueError("Invalid ONNX frame logits")
            outputs.append(logits[0])
        logits = np.concatenate(outputs)
        probabilities = special.expit(logits)
        return {
            "duration_s": duration,
            "frame_logits": logits[:count].copy(),
            "probabilities": probabilities[:count].copy(),
            "segments": speech_segments(probabilities, duration),
        }
