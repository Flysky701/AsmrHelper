"""Conserve stable stereo ambience when the original voice is near the center.

Use on one short render block at a time. Copy only the existing left/right
difference with opposite signs at the two ears. A local projection veto
rejects speech-like changes, including offsets that cancel when averaged
over a moving speaker's entire phrase.

Low measured projection does not guarantee inaudible speech. No synthesis,
inference, independent channel gain, random noise or file access is used.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

import numpy as np
from scipy import ndimage, signal

if TYPE_CHECKING:
    from .spatial import _Phrase

_SR = 48_000
_FFT = 1536  # 32 ms
_HOP = 384  # 8 ms
_CONTEXT = round(1.2 * _SR)
_EPS = 1e-16
_RISK_LIMIT_DB = -35.0
_CORRECTION_LIMIT_DB = -35.0


def _stft(x: np.ndarray):
    return signal.stft(x, _SR, nperseg=_FFT, noverlap=_FFT - _HOP)


def _side(x: np.ndarray) -> np.ndarray:
    return 0.5 * (x[:, 0] - x[:, 1])


def _db(power: np.ndarray) -> np.ndarray:
    return 10 * np.log10(np.maximum(_EPS, power))


def _gate(x: np.ndarray, low: float, high: float) -> np.ndarray:
    a = np.clip((x - low) / (high - low), 0, 1)
    return a * a * (3 - 2 * a)


def _regions(times: np.ndarray, phrases: list[_Phrase], *, offset: int = 0, target=None):
    """Keep all edit windows and 50 ms of margin out of the room estimate."""
    speech = np.zeros(len(times), dtype=bool)
    quiet = np.ones(len(times), dtype=bool)
    for phrase in phrases:
        start = (phrase.start - offset) / _SR
        stop = (phrase.stop - offset) / _SR
        if stop <= 0 or start > times[-1] + 0.05:
            continue
        quiet &= ~((times >= start - 0.05) & (times < stop + 0.05))
        if target is None or phrase is target:
            first = (phrase.first - offset) / _SR
            last = (phrase.last - offset) / _SR
            speech |= (times >= first) & (times < last)
    return speech, quiet


def _candidate(
    x: np.ndarray, guide: np.ndarray, bed: np.ndarray, phrases: list[_Phrase]
) -> tuple[np.ndarray | None, dict[str, Any]]:
    """Return an unwindowed side-only correction or abstain for the whole block."""
    if len(x) < _SR:
        return None, {"reason": "short_block"}
    freq, times, channels = _stft(np.stack([x.mean(axis=1), _side(x)]))
    speech, quiet = _regions(times, phrases)
    if speech.sum() < 20 or quiet.sum() < 50:
        return None, {"reason": "missing_support"}
    band = (freq > 220) & (freq < 7200)

    def levels(z):
        return _db((abs(z[:, band, :]) ** 2).sum(axis=1))

    mid_db, side_db = levels(channels)
    voice_db, leakage_db = levels(_stft(np.stack([guide.mean(axis=1), _side(guide)]))[2])
    confident = speech & (voice_db >= np.percentile(voice_db[speech], 65) - 6)
    low, floor, high = np.percentile(side_db[quiet], [15, 50, 85])
    drift = np.median(side_db[confident]) - floor
    center = np.median(voice_db[confident] - leakage_db[confident])
    contrast = np.median(mid_db[confident]) - np.median(mid_db[quiet])
    info = {
        "guide_db": float(center),
        "side_drift_db": float(drift),
        "side_db": float(floor),
        "width_db": float(high - low),
        "contrast_db": float(contrast),
    }
    if floor < -92 or high - low > 14 or abs(drift) > 4 or center < 14:
        return None, dict(reason="unstable_or_offcenter", **info)
    if contrast < 6:
        return None, dict(reason="insufficient_contrast", **info)

    # Avoid bands that changed during the sentence and sharp local increases
    # that could be a moving voice, a contact sound or another close event.
    mid, side = channels
    mid_power = ndimage.uniform_filter(abs(mid) ** 2, (7, 11), mode="nearest")
    room_mid = np.median(mid_power[:, quiet], axis=1, keepdims=True)
    del mid_power
    power = ndimage.uniform_filter(abs(side) ** 2, (7, 11), mode="nearest")
    room_side = _db(np.median(power[:, quiet], axis=1, keepdims=True))
    spoken_side = _db(np.median(power[:, confident], axis=1, keepdims=True))
    gain = _gate(room_side, -119, -100) * (1 - _gate(abs(spoken_side - room_side), 3, 8))
    gain *= _gate(23 - abs(_db(room_mid) - room_side), 2, 12)
    gain *= _gate(freq[:, None], 75, 180) * (1 - _gate(freq[:, None], 11000, 17300))
    mask = gain * (1 - _gate(_db(power) - room_side, 9, 18))
    delta = (side - _stft(_side(bed))[2]) * mask
    delta[[0, -1]] = delta[[0, -1]].real
    change = signal.istft(delta, _SR, nperseg=_FFT, noverlap=_FFT - _HOP)[1]
    return change[: len(x)], dict(reason="active", **info)


def _projection(
    side: np.ndarray, mid: np.ndarray, keep: np.ndarray, tiles: np.ndarray
) -> dict[str, float] | None:
    """Estimate the complex side/mid ratio globally and by time-frequency region."""
    cross = (side * mid.conj())[keep].astype(np.complex128)
    power = abs(mid[keep].astype(np.complex128)) ** 2
    total = power.sum()
    if total <= _EPS:
        return None
    beta = cross.sum() / total
    # Consecutive frames overlap fourfold. This correction for accidental
    # covariance in diffuse noise is approximate, not a statistical bound.
    energy = np.bincount(tiles, weights=power)
    real = np.bincount(tiles, weights=cross.real)
    imag = np.bincount(tiles, weights=cross.imag)
    diffuse = 4 * np.bincount(tiles, weights=abs(cross) ** 2)
    projection = np.maximum(0, real**2 + imag**2 - diffuse)
    local = np.sqrt(np.sum(projection / np.maximum(energy, _EPS)) / total)
    return {
        "in_phase": float(beta.real),
        "quadrature": float(beta.imag),
        "local_ratio": float(local),
        "risk_db": float(20 * np.log10(max(abs(beta), local, 1e-6))),
    }


def _risk(
    x: np.ndarray,
    guide: np.ndarray,
    delta: np.ndarray,
    phrases: list[_Phrase],
    phrase: _Phrase,
    offset: int,
) -> dict[str, Any]:
    if len(x) < _SR:
        return {"reason": "short_context"}
    freq, times, spectra = _stft(
        np.stack([x.mean(axis=1), _side(x), guide.mean(axis=1), _side(delta)])
    )
    speech, quiet = _regions(times, phrases, offset=offset, target=phrase)
    if speech.sum() < 20 or quiet.sum() < 50:
        return {"reason": "missing_context"}
    mid, side, voice, correction = spectra
    noise = np.mean(abs(mid[:, quiet]) ** 2, axis=1, keepdims=True)
    # Use only bins where the isolated voice exceeds the local room by 12 dB.
    keep = abs(voice) ** 2 > np.maximum(_EPS, 10**1.2 * noise)
    keep &= ((freq >= 250) & (freq < 7600))[:, None] & speech[None]
    if keep.sum() < 48:
        return {"reason": "weak_reference"}
    rows, cols = np.nonzero(keep)
    # 256 ms windows, each split into three broad frequency bands.
    tiles = (cols // 32) * 3 + np.searchsorted([1400.0, 3600.0], freq[rows], side="right")
    source = _projection(side, mid, keep, tiles)
    returned = _projection(correction, voice, keep, tiles)
    if source is None or returned is None:
        return {"reason": "weak_reference"}
    risk = max(source["risk_db"], returned["risk_db"])
    a = source["in_phase"]
    ild = 20 * np.log10(max(abs(1 + a), 1e-6) / max(abs(1 - a), 1e-6))
    return {
        "reason": "offcenter" if risk > _RISK_LIMIT_DB else "active",
        "risk_db": risk,
        "ild_db": float(ild),
        "bins": int(len(rows)),
        "source": source,
        "recovery": returned,
    }


def _limit(guide: np.ndarray, bed: np.ndarray, proposed: np.ndarray):
    """Bound the entire correction relative to the guide, full band and speech band."""
    sos = signal.butter(4, (250, 7600), fs=_SR, btype="bandpass", output="sos")

    def norms(z):
        return np.array([np.linalg.norm(z), np.linalg.norm(signal.sosfiltfilt(sos, z, axis=0))])

    delta = proposed.astype(np.float64) - bed
    target = norms(guide.astype(np.float64))
    allowed = 10 ** (_CORRECTION_LIMIT_DB / 20) * target
    gain = float(min(1.0, min(allowed / np.maximum(norms(delta), _EPS))))
    y = (bed + gain * delta).astype(np.float32)
    ratio = norms(y.astype(np.float64) - bed) / np.maximum(target, _EPS)
    measured = 20 * np.log10(np.maximum(ratio, 1e-6))
    if np.max(measured) > _CORRECTION_LIMIT_DB + 0.01:
        raise ArithmeticError("Quantized change exceeds budget")
    return y, {"gain": gain, "full_db": float(measured[0]), "speech_db": float(measured[1])}


def _restore(
    x: np.ndarray,
    guide: np.ndarray,
    bed: np.ndarray,
    change: np.ndarray,
    phrases: list[_Phrase],
    phrase: _Phrase,
    energy_cap: bool,
) -> tuple[np.ndarray | None, dict[str, Any]]:
    i, j = phrase.start, phrase.stop
    fade = min(round(0.013 * _SR), (j - i) // 3)
    if fade < 2:
        return None, {"reason": "short_edit"}
    correction = np.column_stack((change[i:j], -change[i:j]))
    ramp = np.sin(np.linspace(0, np.pi / 2, fade))[:, None] ** 2
    correction[:fade] *= ramp
    correction[-fade:] *= ramp[::-1]
    proposed = bed[i:j] + correction
    if np.array_equal(proposed, bed[i:j]):
        return None, {"reason": "unchanged"}
    p, z = max(0, i - _CONTEXT), min(len(x), j + _CONTEXT)
    delta = np.zeros((z - p, 2), dtype=np.float32)
    delta[i - p : j - p] = proposed - bed[i:j]
    decision = _risk(x[p:z], guide[p:z], delta, phrases, phrase, p)
    if decision["reason"] != "active":
        return None, decision
    if energy_cap:
        proposed, budget = _limit(guide[i:j], bed[i:j], proposed)
        decision.update(budget)
    if np.array_equal(proposed, bed[i:j]):
        return None, dict(decision, reason="unchanged", gain=0.0)
    if not np.isfinite(proposed).all() or np.max(abs(proposed)) > 1.0:
        return None, dict(decision, reason="peak_guard", gain=0.0)
    return proposed, decision


def protect_ambience(
    original: np.ndarray,
    isolated: np.ndarray,
    bed: np.ndarray,
    segments: list[dict[str, Any]],
    sr: int = _SR,
    *,
    energy_cap: bool = False,
) -> tuple[np.ndarray, dict[str, Any]]:
    """Restore side ambience in replacement windows only.

    Inputs are aligned float stereo at 48 kHz. Segments use the same schema
    and validation as render_replacement. The output is a new float32 copy of
    bed with only eligible windows updated. The optional cap further limits
    each correction to -35 dB relative to the isolated guide. The second value
    is a JSON-safe report. Invalid inputs raise ValueError. Insufficient evidence
    or numerical failures leave the affected samples unchanged.
    """
    # Allow callers inside the renderer without a circular import at startup.
    from .spatial import _read_segments

    if sr != _SR:
        raise ValueError("48 kHz audio required")
    x, q, raw = map(np.asarray, (original, isolated, bed))
    if x.ndim != 2 or x.shape[1] != 2 or q.shape != x.shape or raw.shape != x.shape:
        raise ValueError("Expected aligned stereo inputs")
    for wave in (x, q, raw):
        if wave.dtype.kind != "f" or not np.isfinite(wave).all():
            raise ValueError("Expected finite floating point samples")
    with np.errstate(over="raise"):
        try:
            x, q = x.astype(np.float32, copy=False), q.astype(np.float32, copy=False)
            base = raw.astype(np.float32, copy=False)
        except FloatingPointError as exc:
            raise ValueError("Samples outside float32 range") from exc
    output = base.copy()
    phrases = _read_segments(segments, _SR, len(x))
    report = {
        "frames": len(x),
        "sample_rate": _SR,
        "energy_cap": bool(energy_cap),
        "changed": False,
        "applied": 0,
        "reason": "no_segments",
        "support": {},
        "segments": [],
    }
    if not phrases:
        return output, report

    with np.errstate(over="raise", divide="raise", invalid="raise"):
        try:
            change, support = _candidate(x, q, base, phrases)
        except ArithmeticError:
            change, support = None, {"reason": "numerical_error"}
        report["support"] = support
        for phrase in phrases:
            y, detail = None, {"reason": support["reason"]}
            if change is not None:
                try:
                    y, detail = _restore(x, q, base, change, phrases, phrase, energy_cap)
                except ArithmeticError:
                    detail = {"reason": "numerical_error"}
            if y is not None:
                output[phrase.start : phrase.stop] = y
                report["applied"] += 1
            report["segments"].append(
                {
                    "start_frame": phrase.start,
                    "end_frame": phrase.stop,
                    "speech_start_frame": phrase.first,
                    "speech_end_frame": phrase.last,
                    "changed": y is not None,
                    "gain": float(y is not None),
                    **detail,
                }
            )
    report["changed"] = report["applied"] > 0
    report["reason"] = (
        "active"
        if report["changed"]
        else (support["reason"] if change is None else "no_eligible_segments")
    )
    return output, report
