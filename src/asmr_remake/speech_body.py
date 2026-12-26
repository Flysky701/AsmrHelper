"""Measure the audible body of a line independently of very low isolated edge noises."""

from __future__ import annotations
import numpy as np
from scipy import ndimage, signal


def speech_body(x: np.ndarray, sr: int) -> dict | None:
    """Find the main utterance, including its natural time origin, without trimming.

    A >30 dB quieter short transient can fool a gate that uses just the first
    and last detectable frames. This complementary check measures the
    distribution of sustained activity in the original and the dry take.
    """
    if not isinstance(sr, (int, np.integer)) or isinstance(sr, bool):
        raise ValueError("Expected an integer sample rate")
    sr = int(sr)
    a = np.asarray(x, dtype="f8")
    if a.ndim != 1 or not len(a) or not np.isfinite(a).all() or sr < 8000:
        raise ValueError("Nonempty mono signal required")
    hop = round(0.005 * sr)
    z = signal.sosfilt(
        signal.butter(2, [160, min(8500, 0.45 * sr)], fs=sr, btype="bandpass", output="sos"), a
    )
    locs = np.arange(0, len(a), hop)
    power = np.add.reduceat(z * z, locs) / hop
    # Limit isolated peaks before smoothing. Otherwise a single contact can
    # spread to five frames and push a quiet sustained whisper below the gate.
    floor = ndimage.median_filter(power, 7, mode="constant")
    power = np.minimum(power, 9 * floor)
    rms = np.sqrt(np.maximum(0, ndimage.uniform_filter1d(power, 5, mode="constant")))
    peak = max(np.percentile(rms, 90), rms.max() * 0.15)
    if peak < 1e-8:
        return None
    # A click can be louder than a whole whisper. A sustained 35 ms portion
    # of that whisper should carry more weight than a one-off peak.
    stable = ndimage.median_filter(rms / peak, 7, mode="nearest")
    w = np.clip(stable**0.76, 0, 1.8)
    w[stable < 0.046] = 0
    if not w.any():
        return None
    samples = np.minimum(locs + hop * 0.5, len(a))
    indices = np.flatnonzero(w)
    cumulative = (np.cumsum(w) - w / 2) / np.sum(w)
    points = np.interp([0.035, 0.15, 0.5, 0.85, 0.965], cumulative[indices], samples[indices])
    return {
        "points": [round(x) for x in points],
        "active": int(min(len(a), len(indices) * hop)),
        "length": len(a),
    }


def compare_body(
    source: dict | None, other: dict | None, placement: int | None, slot: int, leading: int, sr: int
) -> dict:
    """Assess differences in onset, release and span at actual rendering time."""
    if source is not None and (source["length"] + leading > slot or leading < 0):
        raise ValueError("Invalid source timing")
    if sr <= 0 or slot <= 0:
        raise ValueError("Invalid playback clock")
    if placement is None:
        return dict(cost=1.0, reasons=["no_core"])
    if placement < 0 or (other and placement > max(0, slot - other["length"])):
        raise ValueError("Invalid placement")
    if source is None or other is None:
        return dict(cost=1.0, reasons=["no_core"])
    t = np.array(source["points"]) + leading
    factor = min(1.0, slot / other["length"])
    y = np.array(other["points"]) * factor + placement
    if (
        t.shape != (5,)
        or y.shape != (5,)
        or not np.isfinite([t, y]).all()
        or min(np.min(np.diff(t)), np.min(np.diff(y))) < 0
    ):
        raise ValueError("Invalid body landmarks")
    ref = max(0.08, (t[-1] - t[0]) / sr)
    errors = (y - t) / sr
    ratio = (y[-1] - y[0]) / sr / ref
    active = other["active"] * factor / max(source["active"], 0.05 * sr)
    start, end = errors[0], errors[-1]
    miss = max(start, -end, 0.0)
    edge = np.abs(errors) @ np.array([0.3, 0.12, 0.16, 0.12, 0.3])
    risk = max(0, miss - max(0.095, min(0.26, 0.13 * ref))) / max(0.12, min(0.55, 0.26 * ref))
    cost = (
        0.36 * min(1.0, edge / max(0.085, min(0.41, 0.155 * ref)))
        + 0.22 * min(1.0, abs(np.log2(max(0.01, ratio))))
        + 0.14 * min(1.0, abs(np.log2(max(0.01, active))))
        + 0.28 * min(1, risk)
    )
    severe = (ref > 0.48 and (ratio < 0.52 or active < 0.45 or ratio > 1.95)) or (
        miss > max(0.245, min(0.5, 0.33 * ref)) and risk > 0.55
    )
    return dict(
        onset_s=float(start),
        release_s=float(end),
        span_ratio=float(ratio),
        active_ratio=active,
        mae_s=float(edge),
        cost=float(cost),
        reasons=["late_or_short_body"] if severe else [],
    )


def adjust_body(result: dict, plan: dict) -> None:
    """A mismatch can lower a rank or request a new whole-phrase take."""
    result["body"] = plan
    result["score_before_body"] = result["score"]
    result["score"] = max(0.0, result["score"] - 0.19 * plan["cost"])
    if plan["reasons"]:
        if result["accepted"]:
            result["score"] *= 0.49
        result["accepted"] = False
        result["retry"] = True
        result["reasons"].extend(plan["reasons"])
