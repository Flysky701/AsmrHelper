"""Reference checks for a stereo edit, with no model, transcript or file dependencies.

The edit mask is a caller assertion. Only equality outside it, sample counts and
arithmetic checks are objective preservation guarantees. Short-delay broadband
correlation is a clue to copied grains, while a persistent high-frequency line
can flag a whine. Natural pitch, clicks, reflections and equipment can trigger
either screen. Neither test measures speaker identity, intelligibility, residual
words, lost triggers, or how natural the finished performance sounds.
"""

from __future__ import annotations

import math
from collections.abc import Sequence

import numpy as np
from scipy import fft, ndimage, signal

_BLOCK = 65_536
# White noise plus a delayed copy at gain 0.3 has ideal lag correlation
# 0.3 / (1 + 0.3**2). Treat this scale as a heuristic and require recurrence
# and an increase over the original before suggesting review.
_GRAIN_THRESHOLD = 0.26
_TONE_MIN_SECONDS = 0.20


def _audio(name: str, value: np.ndarray, shape=None) -> np.ndarray:
    audio = np.asarray(value)
    if audio.ndim == 1 and not audio.size:
        audio = audio.reshape(0, 2)
    if audio.ndim != 2 or audio.shape[1] != 2 or audio.dtype.kind != "f":
        raise ValueError(f"{name} must be floating-point stereo with shape (frames, 2)")
    if shape is not None and audio.shape != shape:
        raise ValueError(f"{name} must have the same number of frames as original")
    return audio


def _regions(windows, sr: int, frames: int) -> list[tuple[int, int]]:
    """Round to nearest sample, clamp to the recording and count overlapping edits once."""
    intervals = []
    for entry in windows:
        try:
            start, end = map(float, entry)
        except (TypeError, ValueError, OverflowError) as exc:
            raise ValueError("each edit window needs two times in seconds") from exc
        if not (math.isfinite(start) and math.isfinite(end)) or start > end:
            raise ValueError("edit window endpoints must be finite and ordered")
        a = round(min(max(0.0, start), frames / sr) * sr)
        b = round(min(max(0.0, end), frames / sr) * sr)
        if a < b:
            intervals.append((a, b))
    merged = []
    for a, b in sorted(intervals):
        if merged and a <= merged[-1][1]:
            merged[-1] = (merged[-1][0], max(merged[-1][1], b))
        else:
            merged.append((a, b))
    return merged


def _db(amplitude: float) -> float | None:
    return 20 * math.log10(amplitude) if amplitude > 0 else None


def _true_peak(output: np.ndarray, start: int, end: int) -> float:
    # Include the polyphase filter wings from adjacent blocks. Dropping them
    # would introduce a false transient at every processing boundary.
    a = max(0, start - 24)
    z = signal.resample_poly(np.asarray(output[a : end + 24], dtype=np.float64), 4, 1, axis=0)
    return float(np.max(np.abs(z[(start - a) * 4 : (end - a) * 4])))


def _integrity(tracks, regions, sr: int) -> dict:
    output = tracks["output"]
    n = len(output)
    edited = sum(b - a for a, b in regions)
    invalid = dict.fromkeys(tracks, 0)
    changed = outside_changed = outside_samples = over = full_scale = 0
    voice_outside = flat_rails = 0
    first_outside = None
    peak = oversampled = outside_max = mix_error = 0.0
    power = np.zeros(2)
    combined = "new_voice" in tracks and "bed" in tracks
    window = 0
    for start in range(0, n, _BLOCK):
        end = min(start + _BLOCK, n)
        outside = np.ones(end - start, dtype=bool)
        while window < len(regions) and regions[window][0] < end:
            a, b = regions[window]
            outside[max(a - start, 0) : min(b, end) - start] = False
            if b > end:
                break
            window += 1

        block = {}
        for key, value in tracks.items():
            data = np.asarray(value[start:end], dtype=np.float64)
            invalid[key] += int(data.size - np.count_nonzero(np.isfinite(data)))
            block[key] = data
        x, y = block["original"], block["output"]
        delta = np.not_equal(x, y)
        changed += int(np.count_nonzero(delta.any(axis=1)))
        delta[~outside] = False
        indices = np.flatnonzero(delta.any(axis=1))
        if indices.size:
            if first_outside is None:
                first_outside = start + int(indices[0])
            outside_changed += int(indices.size)
            outside_samples += int(np.count_nonzero(delta))
            if not invalid["output"] and not invalid["original"]:
                outside_max = max(outside_max, float(np.max(np.abs(x[indices] - y[indices]))))

        if "new_voice" in block:
            voice_outside += int(np.count_nonzero(block["new_voice"][outside].any(axis=1)))
        if combined and not any(invalid.values()):
            mix_error = max(
                mix_error, float(np.max(np.abs(y - (block["bed"] + block["new_voice"]))))
            )
        if invalid["output"]:
            continue
        absolute = np.abs(y)
        peak = max(peak, float(absolute.max()))
        power += np.sum(y * y, axis=0)
        over += int(np.count_nonzero(absolute > 1))
        full_scale += int(np.count_nonzero(absolute == 1))
        # Count centers of runs of three or more consecutive rail samples,
        # including runs crossing a block edge. A single loud peak is different.
        a, b = max(1, start), min(n - 1, end)
        if a < b:
            middle = output[a:b]
            flat = (middle == output[a - 1 : b - 1]) & (middle == output[a + 1 : b + 1])
            flat_rails += int(np.count_nonzero(flat & (np.abs(middle) >= 0.999)))
        if absolute.any():
            oversampled = max(oversampled, _true_peak(output, start, end))

    valid = not invalid["output"]
    return {
        "frames": n,
        "sample_rate": sr,
        "duration_seconds": n / sr,
        "edited_frames": edited,
        "changed_frames": changed,
        "outside_frames": n - edited,
        "outside_changed_frames": outside_changed,
        "outside_changed_samples": outside_samples,
        "outside_first_changed_frame": first_outside,
        "outside_max_abs": outside_max if not (invalid["output"] or invalid["original"]) else None,
        "outside_unchanged": not outside_changed,
        "new_voice_outside_frames": voice_outside if "new_voice" in tracks else None,
        "nonfinite_samples": sum(invalid.values()),
        "nonfinite_by_track": invalid,
        "mix_max_abs_error": mix_error if combined and not any(invalid.values()) else None,
        "sample_peak": peak if valid else None,
        "sample_peak_dbfs": _db(peak) if valid else None,
        "true_peak_dbtp": _db(max(peak, oversampled)) if valid else None,
        "overload_samples": over if valid else None,
        "full_scale_samples": full_scale if valid else None,
        "flat_rail_centers": flat_rails if valid else None,
        "channel_rms_dbfs": [_db(math.sqrt(v / n)) if n and valid else None for v in power],
    }


def _edge_jump(x, y, edge: int, sr: int) -> float:
    """Change in the sample-to-sample step at the seam, relative to the local edit."""
    if not 0 < edge < len(x):
        return 0.0
    radius = max(2, round(sr * 0.008))
    left = max(edge - radius, 0)
    section = slice(left, edge + radius)
    difference = y[section].astype(np.float64) - x[section]
    steps = np.diff(difference, axis=0)
    jump = np.abs(steps[edge - left - 1])
    steps[edge - left - 1] = 0.0
    floor = np.sqrt(np.mean(steps**2, axis=0))
    return float(np.max(np.where(jump > 10 * floor, jump, 0.0)))


class _Spectrum:
    """Bounded FFT batches. Test each ear separately so one cannot cancel the other."""

    def __init__(self, sr: int):
        self.sr = sr
        self.width = max(32, round(sr * 0.040))
        self.hop = max(1, round(sr * 0.010))
        self.window = signal.windows.tukey(self.width, alpha=0.42).astype(np.float32)
        self.nfft = fft.next_fast_len(2 * self.width)
        self.freqs = fft.rfftfreq(self.nfft, d=1 / sr)
        top = min(14_500.0, 0.46 * sr)
        split = min(5_700.0, top * 0.56)
        self.weights = [
            np.clip(np.minimum(self.freqs - low, high - self.freqs) / 400, 0, 1).astype(np.float32)
            for low, high in ((min(1600, split * 0.5), split), (split, top))
        ]
        self.lo = max(1, round(0.0007 * sr))
        self.hi = min(self.width, max(self.lo + 1, round(0.022 * sr) + 1))
        self.smoothing = 2 * round(590 * self.nfft / sr) + 1
        self.tone_band = (self.freqs >= 1600) & (self.freqs < 0.47 * sr)

    def _analyze(self, frames: np.ndarray) -> np.ndarray:
        # Silent regions need no FFT. Keep full precision for fidelity checks
        # in _integrity, but avoid a full double-precision FFT on each ear.
        if not frames.any():
            result = np.zeros((len(frames), 5))
            result[:, 0] = -1.0
            return result
        frames = frames.astype(np.float32, copy=False)
        centered = frames - frames.mean(axis=-1, keepdims=True)
        power = np.abs(fft.rfft(centered * self.window, n=self.nfft, axis=-1)) ** 2
        floor = power.max(axis=-1, keepdims=True) * 1e-6 + 1e-15
        smooth = ndimage.uniform_filter1d(power, self.smoothing, axis=-1)
        # Whiten the broad spectral envelope before looking for a common delayed
        # copy. A pitched vowel often correlates in one band but not both.
        white = np.minimum(power / (np.maximum(smooth, 0) + floor), 6.0)
        valid = np.mean(centered**2, axis=-1) > 1e-12
        correlations = []
        for weights in self.weights:
            spectrum = white * weights
            valid &= spectrum.sum(axis=-1) > 0.14 * weights.sum()
            ac = fft.irfft(spectrum, n=self.nfft, axis=-1)
            ac /= np.maximum(ac[..., :1], 1e-15)
            correlations.append(ac[..., self.lo : self.hi])
        low, high = correlations
        # Favor the weaker band. A lone sibilant resonance is weak evidence
        # for a copy of the entire waveform.
        corr = 0.15 * (low + high) + 0.70 * np.minimum(low, high)
        corr = np.where(valid[..., None], corr, -1.0)
        candidates = corr.reshape(len(frames), -1)
        best = candidates.argmax(axis=1)
        ears, lags = np.divmod(best, self.hi - self.lo)
        scores = candidates[np.arange(len(best)), best]
        scores[~valid.any(axis=1)] = -1.0

        # Test a resolved narrow line, excluding the main lobe from
        # its local floor. Duration is tested separately, over consecutive frames.
        bins = (power * self.tone_band).argmax(axis=-1)
        index = bins[..., None]
        p = np.take_along_axis(power, index, axis=-1)[..., 0]
        wide = np.take_along_axis(smooth, index, axis=-1)[..., 0] * self.smoothing
        inner = ndimage.uniform_filter1d(power, 13, axis=-1)
        center = np.take_along_axis(inner, index, axis=-1)[..., 0] * 13
        background = np.maximum(wide - center, 0) / max(self.smoothing - 13, 1)
        prominence = 10 * np.log10(np.maximum(p / (background + floor[..., 0]), 1e-12))
        amplitude = 2 * np.sqrt(p) / self.window.sum()
        line = self.tone_band[bins] & (amplitude > 1e-4) & (prominence >= 24)
        return np.column_stack([scores, ears, self.lo + lags, np.where(line, bins, 0)])

    def measure(self, audio: np.ndarray) -> np.ndarray:
        if len(audio) < self.width:
            return np.empty((0, 5))
        frames = np.lib.stride_tricks.sliding_window_view(audio, self.width, axis=0)[:: self.hop]
        return np.vstack([self._analyze(frames[i : i + 96]) for i in range(0, len(frames), 96)])

    def tone(self, values: np.ndarray, start: int) -> dict | None:
        longest = None
        for channel in range(2):
            first = reference = 0
            for i, hz_bin in enumerate(values[:, 3 + channel]):
                if not hz_bin or abs(hz_bin - reference) > 1:
                    reference = hz_bin
                    first = i
                if not reference:
                    continue
                duration = ((i - first) * self.hop + self.width) / self.sr
                if duration >= _TONE_MIN_SECONDS and (not longest or duration > longest["seconds"]):
                    longest = {
                        "start_seconds": (start + first * self.hop) / self.sr,
                        "seconds": duration,
                        "frequency_hz": float(self.freqs[int(reference)]),
                        "channel": channel,
                    }
        return longest


def _counts(scores: np.ndarray) -> dict:
    measured = int(np.count_nonzero(scores >= 0))
    hits = int(np.count_nonzero(scores >= _GRAIN_THRESHOLD))
    return {
        "analysis_frames": len(scores),
        "eligible_frames": measured,
        "risk_frames": hits,
        "risk_fraction": hits / measured if measured else None,
        "peak_correlation": float(np.max(scores)) if measured else None,
    }


def _screen(audio: np.ndarray, regions, analyzer: _Spectrum) -> tuple[dict, list]:
    stats = []
    moments = []
    scores = []
    longest = None
    sr = analyzer.sr
    for start, stop in regions:
        segment = audio[start:stop]
        values = analyzer.measure(segment)
        current = _counts(values[:, 0])
        scores.append(values[:, 0].copy())
        power = np.einsum("ij,ij->", segment, segment, dtype=np.float64)
        current["rms_dbfs"] = _db(math.sqrt(power / segment.size))
        if current["risk_frames"]:
            i = int(np.argmax(values[:, 0]))
            moment = {
                "start_seconds": (start + i * analyzer.hop) / sr,
                "channel": int(values[i, 1]),
                "lag_ms": float(values[i, 2] * 1000 / sr),
                "correlation": float(values[i, 0]),
            }
            current["worst_grain"] = moment
            moments.append(moment)
        tone = analyzer.tone(values, start)
        if tone:
            current["stationary_tone"] = tone
            if not longest or tone["seconds"] > longest["seconds"]:
                longest = tone
        stats.append(current)
    summary = _counts(np.concatenate(scores) if scores else np.empty(0))
    summary["worst"] = sorted(moments, key=lambda item: -item["correlation"])[:5]
    summary["stationary_tone"] = longest
    return summary, stats


def _risk_flags(report: dict) -> tuple[list[str], list[str]]:
    errors: list[str] = []
    warnings: list[str] = []
    if report["nonfinite_samples"]:
        errors.append("nonfinite_samples")
    if not report["outside_unchanged"]:
        errors.append("outside_changed")
    if report["overload_samples"]:
        errors.append("sample_overload")
    elif report["true_peak_dbtp"] is not None and report["true_peak_dbtp"] > 0:
        warnings.append("intersample_overload")
    if report["flat_rail_centers"]:
        warnings.append("flat_rail")
    if report["new_voice_outside_frames"]:
        warnings.append("voice_outside_edits")
    if (report["mix_max_abs_error"] or 0.0) > 1e-5:
        warnings.append("mix_mismatch")
    for window in report["windows"]:
        window["warnings"] = []
        if window.get("edge_jump", 0.0) >= 0.005:
            window["warnings"].append("boundary_jump")
        src = window.get("original")
        if not src:
            continue
        for name in ("output", "new_voice"):
            track = window.get(name)
            if not track:
                continue
            if track["rms_dbfs"] is None and src["rms_dbfs"] is not None:
                window["warnings"].append(f"silent_{name}")
            excess = (track["risk_fraction"] or 0.0) - (src["risk_fraction"] or 0.0)
            if track["risk_frames"] >= 3 and excess >= 0.06:
                window["warnings"].append(f"{name}_repeated_grains")
            tone = track.get("stationary_tone")
            baseline = src.get("stationary_tone")
            if tone and (not baseline or abs(tone["frequency_hz"] - baseline["frequency_hz"]) > 30):
                window["warnings"].append(f"{name}_stationary_tone")
        warnings.extend(window["warnings"])
    return errors, sorted(set(warnings))


def quality_report(
    original: np.ndarray,
    output: np.ndarray,
    sr: int,
    windows: Sequence[tuple[float, float]],
    *,
    new_voice: np.ndarray | None = None,
    bed: np.ndarray | None = None,
) -> dict:
    """Screen a batch render using only sample arrays. All values are JSON-safe.

    Inputs are floating-point, frame-major stereo, calibrated for 48 kHz.
    Intervals in seconds are half-open and coalesced after sample rounding.
    Exactly equal sample values are required outside their union. If both
    optional layers are present, the reconstruction test assumes additive mixing.

    The 4x sample interpolation is a peak estimate. An unavailable level, or a
    repetition fraction without eligible broadband frames, is None. Fractions
    count overlapping 40 ms frames at 10 ms hops. The delay search spans
    0.7-22 ms and favors peaks in both bands. Edits under 40 ms have no spectrum.
    A stable line above 1.6 kHz is screened over at least 200 ms. The
    strongest example per merged window is localized by channel (0 left, 1
    right) and time in seconds. Screening bands and cutoffs are heuristics.
    A review flag is a prompt to listen, and "ok" only means no checks fired.
    Shape errors and malformed intervals raise ValueError. Invalid samples are
    reported as hard errors, never repaired in the caller's arrays.
    """
    if isinstance(sr, bool) or not isinstance(sr, (int, np.integer)) or sr < 1:
        raise ValueError("sr must be a positive integer")
    sr = int(sr)
    original = _audio("original", original)
    output = _audio("output", output, original.shape)
    tracks = {"original": original, "output": output}
    for key, audio in (("new_voice", new_voice), ("bed", bed)):
        if audio is not None:
            tracks[key] = _audio(key, audio, original.shape)
    regions = _regions(windows, sr, len(original))
    report = _integrity(tracks, regions, sr)
    analyzer = _Spectrum(sr)
    report["grain"] = {
        "threshold": _GRAIN_THRESHOLD,
        "analysis_ms": 1000 * analyzer.width / sr,
        "hop_ms": 1000 * analyzer.hop / sr,
        "new_voice": None,
        "bed": None,
    }
    report["windows"] = [
        {"start_seconds": a / sr, "end_seconds": b / sr, "frames": b - a} for a, b in regions
    ]
    for name, data in tracks.items():
        if report["nonfinite_by_track"][name]:
            report["grain"][name] = None
            continue
        summary, stats = _screen(data, regions, analyzer)
        report["grain"][name] = summary
        for window, values in zip(report["windows"], stats, strict=True):
            window[name] = values
    if not report["nonfinite_samples"]:
        for window, (a, b) in zip(report["windows"], regions, strict=True):
            window["edge_jump"] = max(_edge_jump(original, output, edge, sr) for edge in (a, b))
    errors, warnings = _risk_flags(report)
    report["errors"] = errors
    report["warnings"] = warnings
    if errors:
        report["status"] = "fail"
    elif warnings:
        report["status"] = "review"
    elif not len(original):
        report["status"] = "empty"
    else:
        report["status"] = "ok" if regions else "no_edits"
    return report
