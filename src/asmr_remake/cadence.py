"""Place complete takes using speech activity, never synthetic file padding.

A movement is always a single integer offset. Landmarks inform the choice of
a take and its offset, without locally stretching, pitch-shifting or splicing.
"""
from __future__ import annotations

import numpy as np
from scipy import ndimage, signal


def landmarks(audio: np.ndarray, sr: int) -> dict:
    """Measure onset, three energy quantiles and release on a 2.5 ms grid."""
    x = np.asarray(audio, dtype=np.float64)
    if (x.ndim != 1 or not len(x) or not np.all(np.isfinite(x)) or
        isinstance(sr, bool) or not isinstance(sr, (int, np.integer)) or sr < 4000):
        raise ValueError("Expected a finite mono waveform at 4 kHz or higher")
    sr = int(sr)
    hop = max(1, round(0.0025 * sr))
    band = signal.butter(2, [155, min(8800, sr * .45)], fs=sr, btype="bandpass", output="sos")
    v = signal.sosfilt(band, x)
    grid = np.arange(0, len(x), hop)
    ends = np.minimum(grid + hop, len(x))
    envelope = np.sqrt(np.add.reduceat(v * v, grid) / hop)
    smooth = ndimage.median_filter(envelope, size=5, mode="nearest")
    peak = float(smooth.max())
    # Require activity in five of nine consecutive frames. A single click
    # before the first word is a poor anchor for a new phrase.
    mask = smooth >= peak * (10.0 ** (-35.0 / 20))
    support = ndimage.uniform_filter1d(mask.astype(float), 9, mode="nearest")
    hit = np.flatnonzero(mask & (support > .50))
    if peak < 1.e-10 or not len(hit):
        return {"frames": len(x), "points": [], "active_frames": 0}
    a, b = int(grid[hit[0]]), int(ends[hit[-1]])
    weight = np.sqrt(smooth[hit] / peak) * (ends[hit] - grid[hit])
    cumulative = (np.cumsum(weight) - 0.5 * weight) / np.sum(weight)
    centres = (grid[hit] + ends[hit]) / 2.0
    quantiles = np.interp((.2, .5, .8), cumulative, centres)
    return {"frames": len(x), "points": [a, *[round(float(k)) for k in quantiles], b],
            "active_frames": int((ends[hit] - grid[hit]).sum())}


def placement(source: dict, take: dict, leading: int, slot: int, sr: int) -> dict:
    """Predict the rendered timing, including the permitted global speed-up."""
    n, m = int(source["frames"]), int(take["frames"])
    if sr <= 0 or leading < 0 or n + leading > slot or min(n, m) <= 0:
        raise ValueError("Invalid placement bounds")
    if not source["points"] or not take["points"]:
        return {"offset": None, "cost": 1., "risk": "no_speech_landmarks"}
    target = np.array(source["points"], dtype=float) + leading
    candidate = np.array(take["points"], dtype=float) * min(1., slot / m)
    if any(p.shape != (5,) or np.min(np.diff(p)) < 0 for p in (target, candidate)):
        raise ValueError("Invalid landmark order")
    # Enter on time. A late beginning is particularly conspicuous on brief
    # instructions. Give the end and the body of the utterance a vote as well.
    weights = np.array([.38, .16, .12, .11, .23])
    difference = target - candidate
    offset = int(np.clip(round(float(weights @ difference)), 0, max(0, slot - m)))
    errors = (offset - difference) / sr
    mean = float(weights @ np.abs(errors))
    ratio = float((candidate[-1] - candidate[0]) / max(1, target[-1] - target[0]))
    scale = max(.105, min(.32, n / sr * .16))
    return {"offset": offset, "onset_s": float(errors[0]), "release_s": float(errors[-1]),
            "mae_s": mean, "span_ratio": ratio, "cost": min(1., mean / scale),
            "risk": "activity_mismatch" if ratio < .50 or ratio > 2. else None}


def adjust(result: dict, plan: dict) -> None:
    """Only lower scores. A poor active span cannot pass on file length alone."""
    result["cadence"] = plan
    result["score_before_cadence"] = result["score"]
    result["score"] = max(0., result["score"] - .16 * plan["cost"])
    if plan["risk"]:
        if result["accepted"]:
            result["score"] *= .49
        result["accepted"] = False
        result["retry"] = True
        result["reasons"].append(plan["risk"])
