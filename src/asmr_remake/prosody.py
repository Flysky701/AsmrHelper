"""Deterministic acoustic descriptors for ranking whole-phrase takes.

The whisper and breathiness fields are continuous acoustic proxies. A noisy
fricative or a quiet brush can resemble a whisper; these are not calibrated
speech probabilities. Analyze the isolated near-ear voice, not the stereo mix.
"""

from __future__ import annotations

import math
from typing import Any

import numpy as np
from scipy import fft, signal

_RATE = 24000
_HOP = _RATE // 100
_WINDOW = _HOP * 5
_BINS = 24
_BANDS = np.array([70, 180, 360, 700, 1400, 2800, 4800, 7600, 11600])
_FLOOR = -120.0


def _bounded(value: float) -> float:
    return float(min(1.0, max(0.0, value)))


def _db(power: np.ndarray | float) -> np.ndarray | float:
    return 10 * np.log10(np.maximum(power, 1.0e-12))


def _silence(duration: float, nyquist: float) -> dict[str, Any]:
    return {
        "duration_s": duration,
        "active_s": 0.0,
        "silence_s": duration,
        "voiced_s": 0.0,
        "unvoiced_s": 0.0,
        "active_ratio": 0.0,
        "voiced_ratio": 0.0,
        "f0_hz": 0.0,
        "f0_range_st": 0.0,
        "f0_slope_st": 0.0,
        "pitch_confidence": 0.0,
        "whisper_probability": 0.0,
        "breathiness": 0.0,
        "hnr_db": -30.0,
        "rms_db": _FLOOR,
        "energy_range_db": 0.0,
        "spectral_centroid_hz": 0.0,
        "spectral_flatness": 0.0,
        "spectral_tilt_db": 0.0,
        "analysis_nyquist_hz": nyquist,
        "energy_contour_db": [0.0] * _BINS,
        "pitch_contour_st": [0.0] * _BINS,
        "voicing_contour": [0.0] * _BINS,
        "band_levels_db": [_FLOOR] * (len(_BANDS) - 1),
    }


def _periodicity(frames: np.ndarray, max_lag: int) -> np.ndarray:
    """Normalized square difference, corrected for each lag's overlap."""
    width = frames.shape[1]
    size = fft.next_fast_len(2 * width - 1)
    z = fft.rfft(frames, n=size, axis=1)
    acf = fft.irfft(abs(z) ** 2, n=size, axis=1)[:, : max_lag + 1]
    energy = np.pad(np.cumsum(frames * frames, axis=1), ((0, 0), (1, 0)))
    denominator = (energy[:, -1:] - energy[:, : max_lag + 1]) + energy[
        :, width : width - max_lag - 1 : -1
    ]
    return np.clip(2.0 * acf / np.maximum(denominator, 1e-20), -1.0, 1.0)


def _pitch(
    body: np.ndarray, broadband: np.ndarray, available: int
) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    # Low frequencies locate the period. Cross-check the same lag across
    # the full spectrum to distinguish hiss from a stable voiced vowel.
    lo, hi = math.floor(_RATE / 600), math.ceil(_RATE / 68)
    ac = _periodicity(body, hi + 1)
    samples = ac[:, lo : hi + 1]
    peaks = (samples >= ac[:, lo - 1 : hi]) & (samples > ac[:, lo + 1 : hi + 2])
    best = np.max(np.where(peaks, samples, -1.0), axis=1)
    good = peaks & (samples >= 0.92 * best[:, None])
    # The earliest near-maximum avoids locking onto multiples of a period.
    k = np.argmax(good, axis=1) + lo
    row = np.arange(len(body))
    lower, m, upper = ac[row, k - 1], ac[row, k], ac[row, k + 1]
    curvature = np.maximum(2 * m - lower - upper, 1.0e-12)
    delta = np.clip(0.5 * (upper - lower) / curvature, -0.5, 0.5)
    frequency = _RATE / (k + delta)
    broad = _periodicity(broadband, hi + 1)
    left, centre, right = broad[row, k - 1], broad[row, k], broad[row, k + 1]
    # Align HNR to the sub-sample period. Otherwise even noiseless tones
    # rank differently depending on whether their period is an integer.
    wide = centre + 0.5 * delta * ((right - left) + delta * (right + left - 2 * centre))
    wide = np.clip(wide, -1.0, 1.0)
    confidence = np.clip(0.62 * m + 0.38 * wide, 0.0, 1.0)
    voiced = (
        np.any(good, axis=1)
        & (m > 0.56)
        & (wide > 0.18)
        & (confidence > 0.49)
        & (available >= 2.5 * k)
    )
    return np.where(voiced, frequency, 0.0), np.where(voiced, confidence, 0.0), wide


def _contour(values: np.ndarray) -> list[float]:
    # Integrate each equally spaced interval instead of picking isolated
    # samples, so long clips retain internal pauses and phrase-level motion.
    edges = np.linspace(0.0, len(values), _BINS + 1)
    integral = np.interp(edges, np.arange(len(values) + 1), np.r_[0.0, np.cumsum(values)])
    return (np.diff(integral) / np.diff(edges)).tolist()


def analyze_prosody(audio: np.ndarray, sr: int) -> dict[str, Any]:
    """Analyze one mono float waveform and return JSON-safe scalars and contours.

    Ratios use active duration except active_ratio (total duration). F0 is the
    median voiced frequency, zero when unavailable. Pitch contours and the
    signed end-minus-start slope are in semitones. HNR is an autocorrelation
    estimate in dB. Spectral bands are relative powers from 70 Hz to 11.6 kHz.
    """
    wave = np.asarray(audio)
    if wave.ndim != 1 or wave.dtype.kind != "f" or not np.isfinite(wave).all():
        raise ValueError("Expected a finite one-dimensional floating point waveform")
    if not isinstance(sr, (int, np.integer, float, np.floating)) or not (
        np.isfinite(sr) and sr >= 2000 and float(sr).is_integer()
    ):
        raise ValueError("Expected a sample rate of at least 2000 Hz")
    sr = int(sr)
    duration, nyquist = len(wave) / sr, min(sr, _RATE) / 2.0
    data = _silence(duration, nyquist)
    if not len(wave):
        return data
    x = wave.astype(np.float64)
    x -= np.mean(x)
    if np.max(abs(x)) < 1.0e-6:
        return data
    if sr != _RATE:
        divisor = math.gcd(sr, _RATE)
        x = signal.resample_poly(x, _RATE // divisor, sr // divisor)
    # Measure activity at 10 ms resolution. Relative thresholding keeps
    # softly spoken and full-level versions of the same take comparable.
    ticks = np.arange(0, len(x), _HOP)
    width = np.diff(np.r_[ticks, len(x)])
    # A DC bias confined to voiced samples shifts the global mean, giving
    # silent padding a spurious RMS level. Use the AC power of each 10 ms
    # interval without altering the waveform used for pitch or spectrum.
    local_mean = np.add.reduceat(x, ticks) / width
    energy = _db(np.add.reduceat(x * x, ticks) / width - local_mean**2)
    threshold = max(-100.0, float(np.percentile(energy, 96)) - 34.0, float(energy.max()) - 50.0)
    active = energy > threshold
    if not np.any(active):
        return data
    active_idx = np.flatnonzero(active)
    span = slice(int(active_idx[0]), int(active_idx[-1]) + 1)
    x_low = signal.sosfiltfilt(
        signal.butter(3, [58, 1800], fs=_RATE, btype="bandpass", output="sos"),
        x,
        padlen=min(32, len(x) - 1),
    )
    pad = max(0, _WINDOW - len(x))
    wide_views = np.lib.stride_tricks.sliding_window_view(np.pad(x, (0, pad)), _WINDOW)
    low_views = np.lib.stride_tricks.sliding_window_view(np.pad(x_low, (0, pad)), _WINDOW)
    starts = np.clip(ticks + _HOP // 2 - _WINDOW // 2, 0, len(wide_views) - 1)
    f0 = np.zeros(len(ticks))
    confidence = np.zeros_like(f0)
    periodic = np.zeros_like(f0)
    freq = fft.rfftfreq(_WINDOW, 1 / _RATE)
    wanted = (freq >= _BANDS[0]) & (freq < min(_BANDS[-1], 0.985 * nyquist))
    analysis_freq = freq[wanted]
    window = np.hanning(_WINDOW)
    envelope = np.zeros(len(analysis_freq))
    flatness = 0.0
    for i in range(0, len(active_idx), 192):
        selected = active_idx[i : i + 192]
        block = wide_views[starts[selected]]
        low = low_views[starts[selected]]
        block -= block.mean(axis=1, keepdims=True)
        low -= low.mean(axis=1, keepdims=True)
        f0[selected], confidence[selected], periodic[selected] = _pitch(low, block, len(x))
        power = abs(fft.rfft(block * window, axis=1)[:, wanted]) ** 2
        shape = power / np.maximum(power.sum(axis=1, keepdims=True), 1e-24)
        envelope += np.sum(shape, axis=0)
        flatness += np.sum(
            np.exp(np.mean(np.log(np.maximum(shape * len(analysis_freq), 1.0e-12)), axis=1))
        )
    envelope /= max(envelope.sum(), 1e-16)
    flatness = _bounded(flatness / len(active_idx))
    bands = np.histogram(analysis_freq, bins=_BANDS, weights=envelope)[0]
    # Consecutive but unrelated maxima in a noisy whisper are insufficient.
    # Keep a detected period only if a neighbouring 10 ms estimate supports it.
    voiced = f0 > 0
    if len(voiced) >= 3:
        steps = np.abs(np.diff(np.log2(np.maximum(f0, 1.0))))
        agreement = (steps < 0.14) & voiced[1:] & voiced[:-1]
        voiced &= np.r_[False, agreement] | np.r_[agreement, False]
    if np.count_nonzero(voiced) < 3:
        voiced[:] = False
    active_s = duration * (float(width[active].sum()) / len(x))
    voiced_s = duration * (float(width[voiced].sum()) / len(x))
    vratio = _bounded(voiced_s / active_s)
    if np.any(voiced):
        pitch = f0[voiced]
        middle = float(np.median(pitch))
        st = 12 * np.log2(pitch / middle)
        edge = max(1, len(st) // 5)
        track = np.interp(active_idx, np.flatnonzero(voiced), st)
        data.update(
            f0_hz=middle,
            f0_range_st=float(np.percentile(st, 90) - np.percentile(st, 10)),
            f0_slope_st=float(np.median(st[-edge:]) - np.median(st[:edge])),
            pitch_confidence=float(np.median(confidence[voiced])),
            pitch_contour_st=_contour(track),
        )
    periodicity = np.clip(periodic[active], 0.001, 0.9999)
    hnr = float(np.median(10 * np.log10(periodicity / (1.0 - periodicity))))
    roughness = 1.0 - float(np.mean(periodicity))
    breath = _bounded(0.83 * roughness + 0.17 * np.sqrt(flatness))
    whisper = _bounded((1.0 - vratio) * (0.57 + 0.43 * breath))
    relative = np.clip(energy[span] - np.percentile(energy[active], 85), -48.0, 15.0)
    tilt = _db(bands[5:].sum()) - _db(bands[:4].sum())
    data.update(
        active_s=active_s,
        silence_s=max(0.0, duration - active_s),
        voiced_s=voiced_s,
        unvoiced_s=max(0.0, active_s - voiced_s),
        active_ratio=_bounded(active_s / duration),
        voiced_ratio=vratio,
        whisper_probability=whisper,
        breathiness=breath,
        hnr_db=hnr,
        rms_db=float(_db(np.mean(x * x))),
        energy_range_db=float(
            np.percentile(energy[active], 90) - np.percentile(energy[active], 10)
        ),
        energy_contour_db=_contour(relative),
        voicing_contour=_contour(voiced[span].astype(float)),
        spectral_centroid_hz=float(np.dot(analysis_freq, envelope)),
        spectral_tilt_db=float(np.clip(tilt, -80.0, 80.0)),
        spectral_flatness=flatness,
        band_levels_db=_db(bands).tolist(),
    )
    return data


def compare_prosody(reference: dict[str, Any], candidate: dict[str, Any]) -> dict[str, Any]:
    """Return a bounded, symmetric dissimilarity for take ranking. Lower is closer."""
    a, b = reference, candidate

    def diff(key: str, scale: float = 1.0) -> float:
        return _bounded(abs(float(a[key]) - float(b[key])) / scale)

    def shape(key: str, scale: float) -> float:
        delta = np.asarray(a[key]) - np.asarray(b[key])
        return _bounded(float(np.mean(abs(delta))) / scale)

    duration = _bounded(abs(math.log2((a["duration_s"] + 0.025) / (b["duration_s"] + 0.025))))
    if not min(a["active_s"], b["active_s"]):
        silence_mismatch = bool(a["active_s"]) != bool(b["active_s"])
        return {
            "distance": 1.0 if silence_mismatch else 0.1 * duration,
            "components": {"duration": duration, "silence": float(silence_mismatch)},
        }
    shared_pitch = min(a["f0_hz"], b["f0_hz"]) > 0.0
    pitch_mismatch = bool(a["f0_hz"]) != bool(b["f0_hz"])
    pitch = contour = float(pitch_mismatch)
    if shared_pitch:
        pitch = _bounded(abs(12 * math.log2(a["f0_hz"] / b["f0_hz"])) / 7.0)
        contour = (
            0.40 * diff("f0_slope_st", 6.0)
            + 0.22 * diff("f0_range_st", 6.0)
            + 0.38 * shape("pitch_contour_st", 4.0)
        )
    valid = _BANDS[1:] <= min(a["analysis_nyquist_hz"], b["analysis_nyquist_hz"])
    spectrum = np.maximum(-56.0, np.asarray(a["band_levels_db"])[valid])
    other = np.maximum(-56.0, np.asarray(b["band_levels_db"])[valid])
    bands = _bounded(float(np.mean(abs(spectrum - other))) / 14.0)
    centroid = abs(math.log2((100 + a["spectral_centroid_hz"]) / (100 + b["spectral_centroid_hz"])))
    components = {
        "duration": 0.60 * duration + 0.40 * diff("active_ratio"),
        "voicing": 0.55 * diff("voiced_ratio")
        + 0.25 * diff("whisper_probability")
        + 0.20 * shape("voicing_contour", 1.0),
        "pitch": pitch,
        "contour": contour,
        "breath": 0.54 * diff("breathiness") + 0.46 * diff("hnr_db", 24.0),
        "energy": 0.44 * diff("energy_range_db", 16.0) + 0.56 * shape("energy_contour_db", 16.0),
        "timbre": 0.49 * bands
        + 0.24 * _bounded(centroid)
        + 0.16 * diff("spectral_tilt_db", 24.0)
        + 0.11 * diff("spectral_flatness", 0.5),
    }
    reliable = min(a["pitch_confidence"], b["pitch_confidence"])
    support = _bounded(min(a["voiced_ratio"], b["voiced_ratio"]) / 0.38)
    pitch_weight = 0.45 if pitch_mismatch else reliable * support
    weights = {
        "duration": 0.08,
        "voicing": 0.18,
        "pitch": 0.24 * pitch_weight,
        "contour": 0.12 * pitch_weight,
        "breath": 0.10,
        "energy": 0.10,
        "timbre": 0.18,
    }
    distance = sum(weights[key] * value for key, value in components.items()) / sum(
        weights.values()
    )
    return {"distance": _bounded(distance), "components": components}
