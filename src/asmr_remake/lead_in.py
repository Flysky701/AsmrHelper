"""Review possible extra sounds before the first word of a rendered target voice.

Use a separate candidate track, never a mix. Alignment and spectrum can reveal
a new component, but they cannot establish whether a sound is an intentional
breath, room noise, or a change in delivery. These diagnostics never edit audio.
"""

from __future__ import annotations

from typing import Any

import numpy as np

_SR = 48_000
_HOP = _SR // 100
_MIN_RUN = 7
_GUARD = 0.080
_MIN_SHIFT = 0.120
_AGREEMENT = 0.100


def _db(x: float) -> float:
    return float(10 * np.log10(max(float(x), 1e-15)))


def _audio(x: np.ndarray) -> np.ndarray:
    z = np.asarray(x)
    if z.ndim == 1:
        z = z[:, None]
    if (
        z.ndim != 2
        or z.shape[1] not in (1, 2)
        or not len(z)
        or z.dtype.kind != "f"
        or not np.isfinite(z).all()
    ):
        raise ValueError("Expected nonempty, finite mono or stereo float audio")
    return z.astype(np.float64, copy=False)


def _power(z: np.ndarray) -> np.ndarray:
    n = len(z) // _HOP
    return np.square(z[: n * _HOP].reshape(n, _HOP, z.shape[1])).mean(axis=(1, 2))


def _alignment(views, duration):
    """Keep only intervals outside the aligned words of both padded views."""
    if not isinstance(views, (list, tuple)) or len(views) != 2:
        return None
    if not all(isinstance(v, (list, tuple)) and v for v in views):
        return None
    try:
        first_words = [w["text"] for w in views[0]]
        if not all(isinstance(s, str) and s.strip() for s in first_words):
            return None
        if [w["text"] for w in views[1]] != first_words:
            return None
        starts, ends = (
            np.asarray([[float(w[k]) for w in v] for v in views], dtype=float)
            for k in ("start", "end")
        )
    except (TypeError, KeyError, ValueError, OverflowError):
        return None
    if not np.isfinite(starts).all() or not np.isfinite(ends).all():
        return None
    # Ties do occur on short whispered words. A reversal is a different failure.
    if (
        np.any(ends < starts)
        or np.any(np.diff(starts, axis=1) < 0)
        or np.any(np.diff(ends, axis=1) < 0)
    ):
        return None
    first = np.clip(starts[:, 0], 0, duration)
    last = np.clip(ends[:, -1], 0, duration)
    lead, tail = float(first.min()), float(last.max())
    stable = bool(
        np.ptp(first) <= _AGREEMENT + 1e-9
        and tail - lead > 0.085
        and np.min(starts) >= -0.1
        and np.max(ends) <= duration + 0.15
    )
    gaps = []
    for i in range(1, starts.shape[1]):
        left, right = float(ends[:, i - 1].max()), float(starts[:, i].min())
        if right - left >= 0.18:
            gaps.append(
                dict(start=left, end=right, before=first_words[i - 1], after=first_words[i])
            )
    return dict(
        first=list(map(float, first)),
        last=list(map(float, last)),
        start=lead,
        end=tail,
        stable=stable,
        gaps=gaps,
    )


def _bands(z: np.ndarray) -> tuple[float, float, float]:
    """Pooled Welch spectrum, with a periodic Hann window at 20 ms / 5 ms."""
    size, hop = 960, 240
    frames = np.lib.stride_tricks.sliding_window_view(z, size, axis=0)[::hop]
    window = np.hanning(size + 1)[:-1]
    centered = frames - frames.mean(axis=-1, keepdims=True)
    power = np.square(abs(np.fft.rfft(centered * window, axis=-1))).sum(axis=(0, 1))
    power[1:-1] *= 2
    power /= max(1.0e-30, float(power.sum()))
    freq = np.fft.rfftfreq(size, 1 / _SR)
    return (
        float(power[freq < 180].sum()),
        float(power[freq >= 8000].sum()),
        float(power[(freq >= 400) & (freq < 8000)].sum()),
    )


def _probe(wave, bed, start, end, reference):
    """Measure contiguous activity near word gaps, without identifying its source."""
    i, j = max(0, round(start * _SR)), min(len(wave), round(end * _SR))
    if j - i < _MIN_RUN * _HOP or reference < 1.0e-14:
        return dict(active=False, reason="short")
    p = _power(wave[i:j])
    active = p >= reference * 10 ** (-24 / 10)
    active[1:-1] |= active[:-2] & active[2:]
    steps = np.diff(np.r_[0, active.astype(int), 0])
    events = []
    for u, v in zip(np.flatnonzero(steps == 1), np.flatnonzero(steps == -1), strict=True):
        if v - u < _MIN_RUN:
            continue
        s, t = i + int(u) * _HOP, i + int(v) * _HOP
        part = wave[s:t]
        level = float(np.mean(part**2))
        under = float(np.mean(bed[s:t] ** 2)) if bed is not None else None
        low, upper, mid = _bands(part)
        spread = float(np.ptp(10 * np.log10(np.maximum(1e-14, np.percentile(p[u:v], [15, 90])))))
        # Reduce confusion with bass pressure, brushes and very impulsive taps.
        # This is only a coarse shape test, not a breath classifier.
        texture = bool(low < 0.65 and mid >= 0.20 and upper < 0.40 and spread < 16.0)
        events.append(
            dict(
                start=s / _SR,
                end=t / _SR,
                relative_db=_db(level / reference),
                vs_bed_db=_db(level / max(1.0e-15, under)) if under is not None else None,
                dbfs=_db(level),
                speech_band=mid,
                low_fraction=low,
                high_fraction=upper,
                spread_db=spread,
                texture=texture,
            )
        )
    if not events:
        return dict(active=False, reason="no_component")
    return dict(
        active=True, reason="component", events=events, texture=any(e["texture"] for e in events)
    )


def assess_lead_in(
    voice: np.ndarray,
    target_views: list[list[dict[str, Any]]],
    source_views: list[list[dict[str, Any]]],
    sr: int = _SR,
    *,
    offset_frames: int = 0,
    source_duration_s: float | None = None,
    bed: np.ndarray | None = None,
) -> dict[str, Any]:
    """Inspect the leading sound of a target take. Returns JSON-safe diagnostics.

    Use two forced alignments per track with different leading silence, e.g.
    180 and 360 ms with 240 ms trailing. Each view is a list of dicts with text,
    start and end in seconds relative to unpadded audio. Supply the source
    speech guide over the entire original cue, including its placement margins.

    voice may be a placed cue or a dry take. Reported candidate times are local
    to voice. For a dry take, offset_frames places it on the source cue clock.
    The optional bed must cover that same interval as voice. It is measured
    only for context and never mixed into the candidate under examination.

    flag=True means prioritize listening. False means no leading concern under
    these tests. None means the evidence is insufficient. Internal and trailing
    components are advisory only. No result authorizes removing original audio.
    """
    if sr != _SR:
        raise ValueError("Expected 48 kHz")
    if (
        not isinstance(offset_frames, (int, np.integer))
        or isinstance(offset_frames, bool)
        or offset_frames < 0
    ):
        raise ValueError("Expected a nonnegative integer offset")
    z = _audio(voice)
    ambient = None if bed is None else _audio(bed)
    if ambient is not None and len(z) != len(ambient):
        raise ValueError("Bed and candidate must cover the same interval")
    duration = len(z) / _SR
    offset = int(offset_frames) / _SR
    source_s = duration + offset if source_duration_s is None else float(source_duration_s)
    if not np.isfinite(source_s) or source_s <= offset:
        raise ValueError("Source duration must extend past the candidate start")
    t = _alignment(target_views, duration)
    src = _alignment(source_views, source_s)
    result = dict(
        reason="unavailable_alignment",
        flag=None,
        target=t,
        source=src,
        offset_s=offset,
        delayed_s=None,
        reference_dbfs=None,
        leading={},
        internal=[],
        tail={},
    )
    if t is None or src is None:
        return result
    p = _power(z)
    core = p[max(0, round(t["start"] * 100)) : min(len(p), round(t["end"] * 100))]
    if not len(core):
        return dict(result, reason="missing_speech_energy")
    reference = float(np.percentile(core, 90))
    if reference < 1.0e-14:
        return dict(result, reason="missing_speech_energy")
    opening = _probe(z, ambient, 0, t["start"] - _GUARD, reference)
    internal = [
        dict(gap=g, activity=_probe(z, ambient, g["start"] + 0.05, g["end"] - 0.05, reference))
        for g in t["gaps"]
    ]
    tail = _probe(z, ambient, t["end"] + _GUARD, duration, reference)
    shift = t["start"] + offset - max(src["first"])
    stable = t["stable"] and src["stable"]
    if not stable:
        reason = "uncertain_alignment"
    elif not opening["active"]:
        reason = "no_unaligned_lead"
    elif shift < _MIN_SHIFT - 1.0e-6:
        reason = "similar_source_onset"
    elif not opening["texture"]:
        reason = "other_nonword_sound"
    else:
        reason = "check_new_voice"
    return dict(
        result,
        reason=reason,
        flag=bool(reason == "check_new_voice") if stable else None,
        reference_dbfs=_db(reference),
        delayed_s=shift,
        leading=opening,
        internal=internal,
        tail=tail,
    )
