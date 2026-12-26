"""Place translated whole phrases into the original binaural sound field.

No model inference, file access or clip-specific parameters. Inputs are decoded,
synchronized, floating point waveforms. Times are absolute seconds. Positive
interaural delay means the left ear hears the voice later than the right.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

import numpy as np
from scipy import ndimage, signal

_EPS = 1e-20
_CEILING = 0.968


@dataclass(frozen=True)
class _Phrase:
    start: int
    stop: int
    first: int
    last: int
    audio: np.ndarray
    offset: int | None = None


def _read_segments(segments: list[dict[str, Any]], sr: int, frames: int) -> list[_Phrase]:
    items = []
    for i, segment in enumerate(segments):
        try:
            start = round(float(segment["start"]) * sr)
            stop = round(float(segment["end"]) * sr)
            first = round(float(segment.get("speech_start", segment["start"])) * sr)
            last = round(float(segment.get("speech_end", segment["end"])) * sr)
            mono = np.asarray(segment["audio"], dtype=np.float64)
        except (KeyError, TypeError, ValueError, OverflowError) as exc:
            raise ValueError(f"Invalid segment {i}") from exc
        if not 0 <= start <= first < last <= stop <= frames:
            raise ValueError(f"Segment {i} must lie inside the source and enclose its speech")
        if mono.ndim != 1 or not mono.size or not np.isfinite(mono).all():
            raise ValueError(f"Segment {i} needs nonempty finite mono audio")
        if mono.size > stop - start:
            raise ValueError(
                f"Segment {i} has {mono.size} frames, but its window holds {stop - start}"
            )
        offset = segment.get("offset_frames")
        if offset is not None and (isinstance(offset, bool) or not isinstance(offset, (int, np.integer))
                                   or not 0 <= offset <= stop - start - len(mono)):
            raise ValueError(f"Segment {i} has an invalid frame offset")
        items.append(_Phrase(start, stop, first, last, mono, offset))
    items.sort(key=lambda p: p.start)
    if any(a.stop > b.start for a, b in zip(items, items[1:], strict=False)):
        raise ValueError("Replacement windows must not overlap")
    return items


def _power(z: np.ndarray) -> np.ndarray:
    return z.real**2 + z.imag**2


def _smooth(z: np.ndarray, freq: int = 5, time: int = 11) -> np.ndarray:
    return ndimage.uniform_filter(z, (1, freq, time), mode="nearest")


def _gate(x: np.ndarray, lo: float, hi: float) -> np.ndarray:
    return np.clip((x - lo) / (hi - lo), 0.0, 1.0)


def _filter(x: np.ndarray, sr: int, freq: float, mode: str = "lowpass") -> np.ndarray:
    sos = signal.butter(2, freq, fs=sr, btype=mode, output="sos")
    return signal.sosfiltfilt(sos, x, axis=0, padlen=min(12, len(x) - 1))


def _remove_block(mix: np.ndarray, ref: np.ndarray, sr: int) -> np.ndarray:
    """Estimate the removable signal, preserving uncorrelated pressure and taps."""
    # A padded frame on each side also supports very short speech clips.
    size = round(sr * 0.032)
    step = round(sr * 0.004)
    m = np.pad(np.column_stack((mix, ref)), ((size, size), (0, 0)))
    freq, _, spectrum = signal.stft(m.T, sr, nperseg=size, noverlap=size - step)
    x, q = spectrum[:2], spectrum[2:]
    pq = np.maximum(_smooth(_power(q)), 0.0)
    # Regress only the part still correlated after unity subtraction. This
    # keeps the phase of independent actions instead of using a global duck.
    d = x - q
    cross = _smooth(d * q.conj())
    pd = np.maximum(_smooth(_power(d)), 0.0)
    confidence = _gate(abs(cross) / np.sqrt(pq * pd + _EPS), 0.32, 0.84)
    transfer = cross / (pq + _EPS)
    correction = np.clip(transfer.real, -0.32, 1.25) + 1j * np.clip(transfer.imag, -0.27, 0.27)
    estimate = q * (1 + confidence * correction)
    # A separator may miss speech in the shaded ear. Trust the opposite
    # estimate only when its phase predicts the residual over several frames.
    residual = x - estimate
    other = q[::-1]
    p_other = np.maximum(_smooth(_power(other), 3, 17), 0.0)
    p_res = np.maximum(_smooth(_power(residual), 3, 17), 0.0)
    c = _smooth(residual * other.conj(), 3, 17)
    conf = _gate(abs(c) / np.sqrt(p_other * p_res + _EPS), 0.44, 0.86)
    est = c / (p_other + _EPS)
    estimate += other * est * np.minimum(1.0, 1.15 / (abs(est) + _EPS)) * conf
    # A quiet, slightly biased estimate can leave an audible double voice.
    # Suppress only predictable residue under dominant speech. Independent
    # contacts, room tone and shaded-ear wind must remain unsuppressed.
    leak = x - estimate
    leak_power = np.maximum(_smooth(_power(leak), 3, 9), 0.0)
    voice_power = np.maximum(_smooth(_power(q), 3, 9), 0.0)
    coherent = np.abs(_smooth(leak * q.conj(), 3, 9))
    coherent /= np.sqrt(leak_power * voice_power + 1e-30)
    active = _gate(voice_power / (voice_power + leak_power + _EPS), 0.73, 0.992)
    clean = _smooth(active * _gate(coherent, 0.24, 0.74), 3, 7)
    estimate += leak * clean * 0.94
    # Keep the low, largely independent pressure that moves the ear capsule.
    # Where isolated speech actually dominates, even quiet bass is removed.
    voice_fraction = pq / (pq + pd + _EPS)
    low = (1.0 - _gate(freq, 95.0, 188.0))[None, :, None]
    protect = low * (1.0 - _gate(voice_fraction, 0.018, 0.20))
    estimate *= 1.0 - protect
    estimate[:, [0, -1]] = estimate[:, [0, -1]].real
    removed = signal.istft(estimate, sr, nperseg=size, noverlap=size - step)[1].T[
        size : size + len(mix)
    ]
    # A residual impulse that is loud relative to the surrounding 41 ms
    # can be a touch rather than a fricative. Restore only its high band.
    hop = round(sr * 0.001)
    count = len(mix) // hop
    if count >= 12:

        def edges(y: np.ndarray) -> np.ndarray:
            h = _filter(y, sr, 3200, "highpass")[: count * hop]
            return 10.0 * np.log10(np.mean(h.reshape(count, hop, 2) ** 2, axis=1) + _EPS)

        original = edges(mix)
        independent = edges(mix - ref)
        contrast = original - ndimage.median_filter(original, (41, 1), mode="nearest")
        strength = _gate(contrast, 7.0, 14.0) * _gate(independent - original, -18.0, -6.5)
        strength *= _gate(original, -68.0, -46.0)
        strength = ndimage.maximum_filter1d(strength, 3, axis=0)
        envelope = ndimage.gaussian_filter1d(np.repeat(strength, hop, axis=0), 0.0005 * sr, axis=0)
        removed[: len(envelope)] -= (
            envelope * _filter(removed, sr, 2280.0, "highpass")[: len(envelope)]
        )
    return removed


def _removal(x: np.ndarray, q: np.ndarray, sr: int) -> np.ndarray:
    if not np.any(q):
        return np.zeros_like(x)
    # Bounded working set. Include context wider than the smoothing kernels
    # on each side and keep consecutive blocks on the same STFT grid.
    margin = round(sr * 0.144)
    size = sr * 3
    out = np.empty_like(x)
    for start in range(0, len(x), size):
        stop = min(len(x), start + size)
        a, b = max(start - margin, 0), min(stop + margin, len(x))
        out[start:stop] = _remove_block(x[a:b], q[a:b], sr)[start - a : stop - a]
    return out


def _centroid(x: np.ndarray, sr: int) -> float:
    hop = round(sr * 0.008)
    energy = np.add.reduceat(x.reshape(len(x), -1) ** 2, np.arange(0, len(x), hop), axis=0)
    energy = energy.sum(axis=1)
    peak = float(np.max(energy))
    if peak <= _EPS:
        return (len(x) - 1) / 2
    weights = np.sqrt(np.maximum(0.0, energy - peak * 0.001))
    centres = np.minimum(np.arange(len(energy)) * hop + hop / 2, len(x) - 0.5)
    return float(np.average(centres, weights=weights))


def _position(p: _Phrase, guide: np.ndarray, sr: int) -> int:
    if p.offset is not None:
        return int(p.offset)
    first, last = p.first - p.start, p.last - p.start
    target = first + _centroid(guide[first:last], sr)
    proposed = target - _centroid(p.audio, sr)
    centered = 0.5 * (first + last - len(p.audio))
    # Keep a short phrase inside the speech region. Longer phrases can use
    # its available guard intervals, never the next cue.
    lo = max(0, min(first, last - len(p.audio)))
    hi = min(p.stop - p.start - len(p.audio), max(first, last - len(p.audio)))
    return int(np.clip(round(0.75 * proposed + 0.25 * centered), lo, hi))


def _bearing(guide: np.ndarray, sr: int) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """Smoothed ITD (samples, L minus R) and ILD (dB, L minus R)."""
    q = _filter(_filter(guide, sr, 175.0, "highpass"), sr, 6000.0)
    hop, radius = round(sr * 0.04), round(sr * 0.066)
    centres = np.arange(0, len(q), hop)
    ild, scores, weights, levels = [], [], [], []
    lag = min(round(sr * 0.00115), len(q) - 1)
    shifts = np.arange(-lag, lag + 1, dtype=float)
    for at in centres:
        w = q[max(0, at - radius) : at + radius]
        power = np.sum(w**2, axis=0)
        levels.append(float(power.sum() / len(w)))
        ild.append(float(np.clip(10 * np.log10((power[0] + _EPS) / (power[1] + _EPS)), -44, 44)))
        corr = signal.correlate(w[:, 0], w[:, 1], mode="full", method="fft")
        corr = corr[len(w) - 1 - lag : len(w) + lag] / np.sqrt(power.prod() + _EPS)
        scores.append(corr)
        weights.append(float(_gate(corr.max(), 0.13, 0.56)))
    active = _gate(np.asarray(levels) / (max(levels) + _EPS), 0.0006, 0.018)
    trust = active * weights
    # Smooth the delay path, rather than smoothing argmaxes that can jump
    # one full glottal period. A weak level-based prior only breaks ties.
    scores = np.asarray(scores)
    prior = np.clip(-2.25 * np.asarray(ild), -44, 44)
    costs = -scores * trust[:, None] + 0.00023 * abs(shifts - prior[:, None])
    jump = abs(shifts[None, :] - shifts[:, None])
    penalty = 0.0025 * jump + 0.00012 * jump**2
    prev = np.zeros_like(scores, dtype=np.int16)
    for i in range(1, len(centres)):
        path = costs[i - 1, :, None] + penalty
        prev[i] = path.argmin(axis=0)
        costs[i] += path.min(axis=0)
    k = int(costs[-1].argmin())
    delays = [0.0] * len(centres)
    for i in range(len(centres) - 1, -1, -1):
        shift = shifts[k]
        if 0 < k < len(shifts) - 1:
            left, mid, right = scores[i, k - 1 : k + 2]
            if mid >= max(left, right):
                shift += 0.5 * (right - left) / max(2 * mid - left - right, _EPS)
        delays[i] = float(shift)
        k = int(prev[i, k])

    def smooth(values: list, weight: np.ndarray) -> np.ndarray:
        keep = weight > 0.01
        if not np.any(keep):
            return np.zeros(len(centres))
        known = np.interp(centres, centres[keep], np.asarray(values)[keep])
        return ndimage.gaussian_filter1d(known, 1.15, mode="nearest")

    return centres, smooth(delays, trust), smooth(ild, active)


def _delay(x: np.ndarray, samples: np.ndarray) -> np.ndarray:
    """Continuous cubic fractional delay; never tile or repeat a voice grain."""
    pos = np.arange(len(x)) - samples
    base = np.floor(pos).astype(np.intp)
    t = pos - base
    pad = int(np.ceil(np.max(samples))) + 2
    x = np.pad(x, (pad, 3))
    k = base + pad
    return (
        -t * (t - 1) * (t - 2) * x[k - 1] / 6
        + (t + 1) * (t - 1) * (t - 2) * x[k] / 2
        - (t + 1) * t * (t - 2) * x[k + 1] / 2
        + (t + 1) * t * (t - 1) * x[k + 2] / 6
    )


def _rms(x: np.ndarray) -> float:
    return float(np.sqrt(np.mean(x * x, axis=0)).max())


def _level(x: np.ndarray, sr: int) -> float:
    # A robust active-frame reference avoids boosting a short replacement
    # merely because the target window includes long pauses.
    hop = max(1, round(sr * 0.024))
    e = np.add.reduceat(x.reshape(len(x), -1) ** 2, np.arange(0, len(x), hop), axis=0)
    e = np.sqrt(e.max(axis=1) / hop)
    active = e[e > max(float(e.max()) * 0.045, 1e-10)]
    return float(np.percentile(active, 66.0)) if len(active) else 0.0


def _colour(x: np.ndarray, guide: np.ndarray, sr: int) -> np.ndarray:
    """Use restrained, phrase-wide shelves. No per-bin phase replacement."""
    mono = _filter(x, sr, 86.0, "highpass")
    target = _level(guide, sr)
    if target <= 1e-9:
        target = min(_level(x, sr), 0.055)

    def parts(a: np.ndarray) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
        low = _filter(a, sr, 500)
        middle = _filter(a, sr, 3800)
        return low, middle - low, a - middle

    dry = parts(mono)
    original = parts(guide)
    difference = np.array(
        [
            20 * np.log10((_rms(r) + 1e-9) / (_rms(d) + 1e-9))
            for r, d in zip(original, dry, strict=True)
        ]
    )
    correction = np.clip(difference - np.median(difference), -5.5, 4.0)
    toned = sum(y * (10 ** (db / 20)) for y, db in zip(dry, correction, strict=True))
    return toned * (target / max(_level(toned, sr), 1.0e-9))


def _place(p: _Phrase, guide: np.ndarray, sr: int) -> tuple[np.ndarray, dict[str, Any]]:
    offset = _position(p, guide, sr)
    anchors, delay, pan = _bearing(guide, sr)
    mono = _colour(p.audio, guide[p.first - p.start : p.last - p.start], sr)
    output = np.zeros_like(guide)
    t = np.arange(len(mono)) + offset
    lag = np.interp(t, anchors, delay)
    level = np.interp(t, anchors, pan)
    low = _filter(mono, sr, 500)
    high = mono - _filter(mono, sr, 3600)
    middle = mono - low - high
    for ear, sign in enumerate((1.0, -1.0)):
        depth = np.maximum(-sign * level, 0)
        shadow = (
            low * 10 ** (-0.74 * depth / 20)
            + middle * 10 ** (-depth / 20)
            + high * 10 ** (-1.17 * depth / 20)
        )
        output[offset : offset + len(mono), ear] = _delay(shadow, np.maximum(sign * lag, 0.0))
    fade = min(round(0.005 * sr), len(mono) // 3)
    if fade:
        taper = np.sin(np.linspace(0, np.pi / 2, fade))[:, None] ** 2
        output[offset : offset + fade] *= taper
        output[offset + len(mono) - fade : offset + len(mono)] *= taper[::-1]
    return output, {
        "start": p.start / sr,
        "end": p.stop / sr,
        "placed_start": (p.start + offset) / sr,
        "placed_end": (p.start + offset + len(mono)) / sr,
        "audio_frames": len(mono),
        "delay_samples_lr": [float(lag.min()), float(lag.max())],
        "level_db_lr": [float(level.min()), float(level.max())],
        "has_voice_reference": bool(np.any(guide)),
    }


def _safe_edit(base: np.ndarray, edit: np.ndarray, sr: int) -> np.ndarray:
    """Limit just the change, jointly across ears. Never normalize the source."""
    safe = np.ones(len(base))
    for ear in range(2):
        b = signal.resample_poly(base[:, ear], 4, 1)
        d = signal.resample_poly(edit[:, ear], 4, 1)
        bound = np.maximum(_CEILING, np.abs(b))
        room = bound - np.copysign(1.0, d) * b
        g = np.where(abs(b + d) > bound, room / np.maximum(abs(d), _EPS), 1.0)
        safe = np.minimum(safe, g.reshape(-1, 4).min(axis=1))
    if safe.min() < 1:
        radius = round(0.005 * sr)
        safe = ndimage.minimum_filter1d(safe, 2 * radius + 1)
        safe = ndimage.uniform_filter1d(safe, 2 * radius - 1)
        edit = edit * np.clip(safe[:, None], 0.0, 1.0)
    return edit


def render_replacement(
    original: np.ndarray,
    isolated: np.ndarray,
    sr: int,
    segments: list[dict[str, Any]],
    *,
    ambience: bool = False,
) -> tuple[np.ndarray, np.ndarray, np.ndarray, dict[str, Any]]:
    """Return (mix, retained bed, placed voice, JSON-safe report).

    Supply sample-aligned floating point (frames, 2) arrays at 48 kHz.
    Each non-overlapping [start, end) window contains a 1-D translated
    waveform in 'audio'. Optional absolute 'speech_start' and 'speech_end'
    locate the source words within that window. Audio is never time-stretched,
    truncated or moved beyond its window. An empty list returns the source.
    """
    x, q = np.asarray(original), np.asarray(isolated)
    if sr != 48000:
        raise ValueError("Expected 48000 Hz audio")
    sr = int(sr)
    if x.ndim != 2 or x.shape[1] != 2 or q.shape != x.shape:
        raise ValueError("Expected aligned (frames, 2) stereo waves")
    for wave in (x, q):
        if wave.dtype.kind != "f" or not np.isfinite(wave).all():
            raise ValueError("Expected finite floating point samples")
    items = _read_segments(segments, sr, len(x))
    bed, output, voice = x.copy(), x.copy(), np.zeros_like(x)
    events = []
    for k, p in enumerate(items):
        sl = slice(p.start, p.stop)
        mix, guide = x[sl].astype(np.float64), q[sl].astype(np.float64)
        removal = _removal(mix, guide, sr)
        # Leave all audio outside the windows bit-identical. Avoid tiny
        # source-language bursts at a shared boundary between adjacent cues.
        fade = min(round(sr * 0.006), len(mix) // 3)
        if fade:
            ramp = np.sin(np.linspace(0.0, np.pi / 2, fade))[:, None] ** 2
            if p.start and (not k or items[k - 1].stop != p.start):
                removal[:fade] *= ramp
            if p.stop < len(x) and (k + 1 == len(items) or items[k + 1].start != p.stop):
                removal[-fade:] *= ramp[::-1]
        placed, info = _place(p, guide, sr)
        retained = mix + _safe_edit(mix, -removal, sr)
        wet = _safe_edit(retained, placed, sr)
        bed[sl] = retained
        voice[sl] = wet
        output[sl] = retained + wet
        # Report possible missed words without silently moving the user's
        # edit boundaries. A breath or tap may also be detected here.
        guard = round(0.075 * sr)
        before = max(p.start - guard, items[k - 1].stop if k else 0)
        after = min(p.stop + guard, items[k + 1].start if k + 1 < len(items) else len(q))
        active = max(_level(guide, sr), 1.0e-9)
        for side, outside in (("before", q[before : p.start]), ("after", q[p.stop : after])):
            if len(outside):
                level = _level(outside.astype(np.float64), sr)
                info[f"guide_{side}_relative_db"] = float(
                    20 * np.log10(max(1.0e-8, level / active))
                )
            else:
                info[f"guide_{side}_relative_db"] = None
        events.append(info)
    options = {}
    if ambience and items:
        from .ambience import protect_ambience

        proposed, report = protect_ambience(x, q, bed, segments, sr)
        for event in report["segments"]:
            if not event["changed"]:
                continue
            sl = slice(event["start_frame"], event["end_frame"])
            delta = proposed[sl].astype(np.float64) - bed[sl]
            # Preserve the existing stereo voice. Do not introduce modulation
            # in a restored room sound just to fit an isolated peak.
            if not np.array_equal(_safe_edit(output[sl].astype(np.float64), delta, sr), delta):
                event.update(changed=False, gain=0.0, reason="insufficient_headroom")
                report["applied"] -= 1
                continue
            bed[sl] = proposed[sl]
            output[sl] = proposed[sl].astype(np.float64) + voice[sl]
        if report["changed"] and not report["applied"]:
            report.update(changed=False, reason="insufficient_headroom")
        options["ambience"] = report
    return (
        output,
        bed,
        voice,
        {
            "sample_rate": int(sr),
            "frames": len(x),
            "segments": events,
            **options,
            "peak": float(np.max(np.abs(output), initial=0.0)),
        },
    )
