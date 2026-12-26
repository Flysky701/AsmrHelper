"""Conservative timing for generated mono takes. Never edit inside a phrase."""

from __future__ import annotations

import math
from typing import Any

import numpy as np
from scipy import signal


def _mono(y: np.ndarray, sr: int) -> np.ndarray:
    x = np.asarray(y)
    if x.ndim != 1 or x.dtype.kind != "f" or not x.size or not np.isfinite(x).all():
        raise ValueError("Expected a nonempty, finite mono floating-point take")
    if isinstance(sr, bool) or not isinstance(sr, (int, np.integer)) or sr <= 0:
        raise ValueError("Expected a positive integer sample rate")
    return x


def _edge_gate(rms: np.ndarray, peak: np.ndarray, speech: float) -> float:
    """Estimate the quiet floor at this end only, never from a loud central vowel."""
    edge = rms[:10]
    base = float(np.median(edge))
    # A tonal onset or a varying breath is not a stationary noise floor.
    if np.std(edge) > 0.14 * base or np.median(peak[:10]) < 2.0 * base:
        base = 0.0
    # A stationary whispered onset can resemble hiss even 70 dB below a
    # strong vowel. Leave ambiguous material intact and cap the floor at -80 dB.
    return float(np.clip(2.2 * base, speech * 1e-6, speech * 1e-4))


def trim_candidate(y: np.ndarray, sr: int) -> tuple[np.ndarray, dict[str, Any]]:
    """Remove only a demonstrably quiet prefix or suffix, retaining breath margins.

    Returned audio is one unmodified slice. The source frame range is half-open.
    A fully silent input is flagged and left intact for downstream rejection.
    """
    x = _mono(y, sr)
    sr = int(sr)
    hop = max(1, round(sr * 0.005))
    starts = np.arange(0, x.size, hop)
    widths = np.diff(np.r_[starts, len(x)])
    power = np.square(x, dtype=np.float64)
    rms = np.sqrt(np.add.reduceat(power, starts) / widths)
    peak = np.sqrt(np.maximum.reduceat(power, starts))
    # A low, stationary edge floor can be quantization noise. Bound its
    # influence tightly so a loud vowel cannot erase a much quieter inhale.
    speech = max(float(np.percentile(rms, 98)), float(rms.max()) * 0.03)
    head = _edge_gate(rms, peak, speech)
    tail = _edge_gate(rms[::-1], peak[::-1], speech)
    first = np.flatnonzero((rms > head) | (peak > 6.0 * head))
    last = np.flatnonzero((rms > tail) | (peak > 6.0 * tail))
    left, right = 0, len(x)
    if first.size and last.size:
        left = max(0, int(starts[first[0]]) - round(0.060 * sr))
        right = min(len(x), int(starts[last[-1]]) + hop + round(0.090 * sr))
        # Tiny changes in span are not worth introducing a new edge.
        if left < 0.020 * sr:
            left = 0
        if len(x) - right < 0.020 * sr:
            right = len(x)
    return x[left:right], {
        "input_frames": len(x),
        "output_frames": right - left,
        "start_frame": left,
        "end_frame": right,
        "leading_s": left / sr,
        "trailing_s": (len(x) - right) / sr,
        "duration_s": (right - left) / sr,
        "leading_gate_rms": head,
        "trailing_gate_rms": tail,
        "silent": not bool(first.size),
    }


def trim_synthetic_padding(
    y: np.ndarray, sr: int, slot_frames: int, *, detect_padding: bool = False
) -> tuple[np.ndarray, dict[str, Any]]:
    """Allow a second pass for overlong TTS output with a synthetic noise floor.

    Use exclusively on generated audio. Keep the original recording, including
    the ambient track and the isolated speech used for analysis, out of this
    function. Never trim between syllables or choose a cutoff to hit a duration.
    """
    safe, meta = trim_candidate(y, sr)
    meta["method"] = "near_silence"
    short = len(safe) <= slot_frames
    if meta["silent"] or (short and not detect_padding):
        return safe, meta
    hop = max(1, round(sr * 0.010))
    starts = np.arange(0, len(y), hop)
    widths = np.diff(np.r_[starts, len(y)])
    power = np.square(y, dtype=np.float64)
    rms = np.sqrt(np.add.reduceat(power, starts) / widths)
    peak = np.sqrt(np.maximum.reduceat(power, starts))
    ref = float(np.percentile(rms, 98))
    gate = ref * (10 ** ((-52 if short else -45) / 20))
    active = np.flatnonzero((rms > gate) | (peak > 7 * gate))
    if not active.size or gate <= 0:
        return safe, meta
    left = max(0, int(starts[active[0]]) - round((.065 if short else .040) * sr))
    right = min(len(y), int(starts[active[-1]]) + hop + round((.095 if short else .060) * sr))
    # For a take that already fits, only remove long and extremely quiet
    # padding. Small margins are valuable for whispered attacks and releases.
    minimum = (.140 if short else .050) * sr
    if left < minimum:
        left = 0
    if len(y) - right < minimum:
        right = len(y)
    lost = float((power[:left].sum() + power[right:].sum()) / max(power.sum(), 1e-20))
    if lost > (1e-5 if short else 1e-4) or right-left >= len(safe) or right-left < 0.08 * sr:
        return safe, meta
    meta.update(
        method="synthetic_floor", start_frame=left, end_frame=right,
        leading_s=left / sr, trailing_s=(len(y)-right) / sr,
        duration_s=(right-left) / sr, output_frames=right-left,
        leading_gate_rms=gate, trailing_gate_rms=gate, discarded_energy_fraction=lost,
    )
    return y[left:right], meta


def fit_candidate(
    trimmed: np.ndarray, sr: int, max_frames: int
) -> tuple[np.ndarray, dict[str, Any]]:
    """Keep natural speed whenever possible. Reject takes over 105% of the slot.

    A slight overrun uses one band-limited, uniform resampling pass. The sample
    rate is unchanged on playback, so the corresponding pitch rise is reported.
    """
    x = _mono(trimmed, sr)
    if (
        isinstance(max_frames, bool)
        or not isinstance(max_frames, (int, np.integer))
        or max_frames <= 0
    ):
        raise ValueError("max_frames must be a positive integer")
    max_frames, sr = int(max_frames), int(sr)
    if 20 * len(x) > 21 * max_frames:
        raise ValueError(f"Take exceeds the slot by more than 5% ({len(x)} > {max_frames} frames)")
    output = x
    method = "unchanged"
    if len(x) > max_frames:
        # Even boundary padding prevents the Fourier interpolator from
        # connecting the end of a word to its start. Only the padding is
        # discarded. The entire source interval maps to the destination.
        padded = np.pad(x.astype(np.float64, copy=False), (0, len(x)), mode="symmetric")
        output = signal.resample(padded, 2 * max_frames)[:max_frames].astype(x.dtype)
        method = "scipy.signal.resample"
    speed = len(x) / len(output)
    return output, {
        "input_frames": len(x),
        "output_frames": len(output),
        "max_frames": max_frames,
        "duration_s": len(output) / sr,
        "speed": speed,
        "pitch_shift_st": 12 * math.log2(speed),
        "method": method,
    }
