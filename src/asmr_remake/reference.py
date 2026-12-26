"""Pick one contiguous near-ear reference for a replacement utterance.

Spatial and acoustic continuity help reject obvious changes of speaker. They
cannot identify a speaker when two voices overlap in the same ear.
"""

from __future__ import annotations

from typing import Any

import numpy as np
from scipy import ndimage, signal

from .prosody import analyze_prosody


def _runs(mask: np.ndarray, bridge: int = 0) -> list[tuple[int, int]]:
    """Return half-open intervals, joining brief within-word gaps."""
    idx = np.flatnonzero(mask)
    if not idx.size:
        return []
    breaks = np.flatnonzero(np.diff(idx) > bridge + 1)
    starts = np.r_[idx[0], idx[breaks + 1]]
    ends = np.r_[idx[breaks] + 1, idx[-1] + 1]
    return [(int(a), int(b)) for a, b in zip(starts, ends, strict=True)]


def _level(x: np.ndarray, sr: int, hop: int) -> np.ndarray:
    # Ignore pressure rumble and ultrasonic noise when estimating the near ear.
    sos = signal.butter(3, [105, min(7800, sr * 0.45)], btype="bandpass", fs=sr, output="sos")
    y = signal.sosfilt(sos, x, axis=0)
    y = np.pad(y, ((0, -len(y) % hop), (0, 0))).reshape(-1, hop, 2)
    return 10 * np.log10(np.maximum(1e-14, np.mean(y * y, axis=1)))


def _different_voice(anchor: dict, other: dict) -> bool:
    # Only guard sustained, reliable changes. Unvoiced consonants are not
    # evidence for another speaker, especially in whispered phrases.
    if min(anchor["active_s"], other["active_s"]) < 0.30:
        return False
    if (
        min(anchor["voiced_ratio"], other["voiced_ratio"]) > 0.42
        and min(anchor["pitch_confidence"], other["pitch_confidence"]) > 0.65
    ):
        return abs(12 * np.log2(other["f0_hz"] / anchor["f0_hz"])) > 9
    return (
        min(anchor["active_s"], other["active_s"]) > 0.65
        and abs(anchor["voiced_ratio"] - other["voiced_ratio"]) > 0.72
        and max(anchor["whisper_probability"], other["whisper_probability"]) > 0.78
    )


def _context(
    near: np.ndarray,
    sr: int,
    hop: int,
    active: np.ndarray,
    ild: np.ndarray,
    a: int,
    b: int,
    side: float,
) -> tuple[int, int, list[str]]:
    """Stop on either side of a turn. Never jump across it to reuse a distant phrase."""
    lo, hi = 0, len(active)
    guards = []
    if abs(side) >= 2:
        opposed = active & (ild * np.sign(side) < -2.2)
        for left, right in _runs(opposed, bridge=4):
            if np.count_nonzero(opposed[left:right]) < 14:
                continue
            if left < a and right <= a + 3:
                lo = max(lo, min(a, right))
            if right > b and left >= b - 3:
                hi = min(hi, max(b, left))
        if lo or hi < len(active):
            guards.append("opposite_ear")
    anchor = analyze_prosody(near[a * hop : b * hop], sr)
    for start, end in _runs(active, bridge=18):
        if end <= lo or start >= hi or end - start < 28 or (start < b and end > a):
            continue
        other = analyze_prosody(near[start * hop : end * hop], sr)
        if _different_voice(anchor, other):
            if end <= a:
                lo = max(lo, end)
            else:
                hi = min(hi, start)
            if "voice_change" not in guards:
                guards.append("voice_change")
    return lo, hi, guards


def _window(
    level: np.ndarray,
    support: np.ndarray,
    threshold: float,
    a: int,
    b: int,
    retry: bool,
) -> tuple[int, int]:
    """Jointly prefer complete phrases, short quiet margins and active speech."""
    n = len(level)
    if n <= 200:
        return 0, n
    # Evaluate local minima and a sparse grid. A quiet point on the inside
    # of each edge is preferable even when another voice touches the outside.
    cost = np.clip((level - threshold + 5) / 24, 0.0, 1.0)
    # Do not mistake short closures inside consonants for phrase boundaries.
    edge = 0.5 * cost + 0.5 * ndimage.maximum_filter1d(cost, 11, mode="nearest")
    local = ndimage.minimum_filter1d(edge, 11, mode="nearest")
    minima = np.flatnonzero((edge == local) & (edge > 0))
    pad = 5 if retry else 9
    grid = np.unique(np.r_[np.arange(0, n, 5), minima, a - pad, b + pad, a, b, n])
    starts = grid[(grid >= max(0, b - 700)) & (grid <= a)]
    ends = grid[(grid >= b) & (grid <= min(n, a + 700))]
    length = ends[None, :] - starts[:, None]
    valid = (length >= 200) & (length <= 700)
    if not valid.any():
        return a, b
    count = np.r_[0, np.cumsum(support)]
    speech = count[ends][None, :] - count[starts][:, None]
    # Cutting a word costs more than several seconds of useful context.
    cuts = edge[starts][:, None] + edge[ends - 1][None, :]
    margin = np.maximum(0, pad - (a - starts))[:, None] + np.maximum(0, pad - (ends - b))[None, :]
    centre = np.abs((a - starts)[:, None] - (ends - b)[None, :])
    if retry:
        # Concentrate on this utterance. Extra unrelated words should not
        # outweigh a clean pause just before or after the phrase.
        score = 0.3 * speech / length - 0.004 * length
    else:
        score = 2.7 * np.minimum(1, speech / 295) + 0.8 * speech / length - 0.0011 * length
    score -= 0.0007 * centre + 4 * cuts + 0.05 * margin
    best = np.argmax(np.where(valid, score, -np.inf))
    i, j = np.unravel_index(best, score.shape)
    return int(starts[i]), int(ends[j])


def _waveform(
    original: np.ndarray, guide: np.ndarray, sr: int, retry: bool, fallback: bool
) -> tuple[np.ndarray, str, float]:
    # A fixed ear avoids comb filtering and changing timbre mid-word.
    x, v = original.astype(np.float64), guide.astype(np.float64)
    fraction = 0.0
    if fallback:
        y, fraction = x, 1.0
    else:
        # Restore air from the physical recording only when it tracks the
        # separated voice. Keep contact transients out of the conditioning clip.
        xx, vv, xv = np.sum(x * x), np.sum(v * v), np.sum(x * v)
        coherence = float(xv / max(1e-18, np.sqrt(xx * vv)))
        if coherence > 0.985:
            fraction = 1.0
        elif retry:
            fraction = float(0.5 * np.clip((coherence - 0.65) / 0.30, 0.0, 1.0))
        y = (1.0 - fraction) * v + fraction * x * np.sqrt(vv / max(1e-18, xx))
    source = "original" if fraction == 1 else "blend" if fraction else "guide"
    if len(y) > 48:
        sos = signal.butter(2, 58, btype="highpass", fs=sr, output="sos")
        y = signal.sosfiltfilt(sos, y)
    ramp = min(round(sr * 0.009), len(y) // 2)
    if ramp:
        fade = np.sin(np.linspace(0.0, np.pi / 2, ramp)) ** 2
        y[:ramp] *= fade
        y[-ramp:] *= fade[::-1]
    peak = np.max(np.abs(y))
    if peak > 1e-7:
        y *= 0.85 / peak
    return y.astype(np.float32), source, fraction


def make_reference(
    original: np.ndarray, guide: np.ndarray, sr: int, cue: dict[str, Any], *, variant: int = 0
) -> tuple[np.ndarray, dict[str, Any]]:
    """Return mono float32 and JSON-safe metadata with absolute source times.

    Inputs are aligned stereo float tracks. The guide is the estimated speech.
    Variant 1 favors a shorter context and more of the original breath texture.
    A short safe span is returned with a warning instead of splicing across turns.
    """
    original, guide = np.asarray(original), np.asarray(guide)
    if (
        original.ndim != 2
        or original.shape[1] != 2
        or not len(original)
        or guide.shape != original.shape
        or original.dtype.kind != "f"
        or guide.dtype.kind != "f"
    ):
        raise ValueError("Expected aligned nonempty stereo floating-point tracks")
    if not isinstance(sr, (int, np.integer)) or sr < 8000 or sr % 100:
        raise ValueError("Expected an integer sample rate divisible by 100, at least 8000 Hz")
    if variant not in (0, 1):
        raise ValueError("variant must be 0 or 1")
    sr, hop = int(sr), int(sr // 100)
    try:
        start, end = float(cue["start"]), float(cue["end"])
        first = float(cue.get("speech_start", start))
        last = float(cue.get("speech_end", end))
    except (KeyError, ValueError, TypeError) as exc:
        raise ValueError("Invalid reference cue") from exc
    if not (0 <= start <= first < last <= end <= (len(original) + 0.5) / sr) or (
        round(first * sr) >= round(last * sr)
    ):
        raise ValueError("Expected a valid speech interval inside the cue and recording")

    # Bound per-cue work even for long recordings. For unusually long cues
    # use a central group of words and leave room to seek nearby quiet edges.
    centre = (first + last) / 2
    offset = max(0, int(np.floor(100 * centre)) - 700)
    limit = int(np.ceil(100 * centre)) + 700
    x = original[offset * hop : limit * hop]
    v = guide[offset * hop : limit * hop]
    if not np.isfinite(x).all() or not np.isfinite(v).all():
        raise ValueError("Reference context must be finite")
    a = max(0, int(np.floor(max(first, centre - 2.9) * 100)) - offset)
    b = min((len(x) + hop - 1) // hop, int(np.ceil(min(last, centre + 2.9) * 100)) - offset)
    levels = _level(v, sr, hop)
    fallback = float(np.max(levels[a:b])) < -98
    warnings = []
    if fallback:
        levels = _level(x, sr, hop)
        warnings.append("missing_guide")
    loud = levels.max(axis=1)
    threshold = max(-100.0, float(np.percentile(loud[a:b], 92)) - 28.0)
    active = ndimage.median_filter(loud, size=3, mode="nearest") >= threshold
    if not active[a:b].any():
        warnings.append("no_target_activity")
    ild = levels[:, 0] - levels[:, 1]
    side = float(np.median(ild[a:b][active[a:b]])) if active[a:b].any() else 0.0
    ear = int(side < 0)
    near = (x if fallback else v)[:, ear]
    lo, hi, guards = _context(near, sr, hop, active, ild, a, b, side)
    # Penalize opposite-ear material even with a central target. Counting only
    # the loudest side can make an unrelated voice look like useful context.
    active &= levels[:, ear] >= threshold
    support = active * np.clip((levels[:, ear] - loud + 9) / 7, 0.0, 1.0)
    start_frame, end_frame = _window(
        loud[lo:hi], support[lo:hi], threshold, a - lo, b - lo, variant == 1
    )
    start_frame += lo
    end_frame += lo
    left, right = start_frame * hop, min(len(x), end_frame * hop)
    y, source, ratio = _waveform(x[left:right, ear], v[left:right, ear], sr, variant == 1, fallback)
    if len(y) < 2 * sr:
        warnings.append("short_context")
    return y, {
        "start": (offset * hop + left) / sr,
        "end": (offset * hop + right) / sr,
        "duration_s": len(y) / sr,
        "active_s": min(len(y) / sr, float(np.count_nonzero(active[start_frame:end_frame]) / 100)),
        "ear": "LR"[ear],
        "ild_db": side,
        "variant": int(variant),
        "source": source,
        "original_fraction": ratio,
        "guards": guards,
        "warning": ", ".join(warnings),
    }
