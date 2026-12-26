"""Find long *new* pauses inside a generated utterance.

An isolated onset and an on-time release can surround a long empty interval.
Use this alongside the whole-line timing check. A quiet region can also be a
breath, a change of room noise, or a deliberate pause in the translation.
These measurements carry no information about those causes.
"""

from __future__ import annotations

import numpy as np
from scipy import ndimage, signal


def _rate(sr: int) -> int:
    if not isinstance(sr, (int, np.integer)) or sr < 8000:
        raise ValueError("Expected an integer sample rate of at least 8000 Hz")
    return int(sr)


def _energy(x: np.ndarray, hop: int) -> np.ndarray:
    starts = np.arange(0, len(x), hop)
    power = np.add.reduceat(x * x, starts) / np.minimum(hop, len(x) - starts)
    # Filtering the envelope avoids manufacturing pause boundaries from isolated clicks.
    return ndimage.median_filter(power, size=5, mode="constant")


def _gaps(db: np.ndarray, threshold: float, hop: int) -> list[dict]:
    quiet = db < -threshold
    edges = np.flatnonzero(np.diff(np.r_[False, quiet, False]))
    active = np.r_[0, np.cumsum(~quiet)]
    result = []
    for start, end in edges.reshape(-1, 2):
        # Require at least 60 ms of activity on either side. Neither padding
        # nor a single leading mouth click is an internal interruption.
        if end - start < 8 or active[start] < 6 or active[-1] - active[end] < 6:
            continue
        result.append(
            dict(
                start=int(start * hop),
                end=int(end * hop),
                depth_db=round(float(-np.median(db[start:end])), 3),
            )
        )
    return result


def measure_pauses(x: np.ndarray, sr: int) -> dict | None:
    """Measure a mono cue without trimming. Return half-open frame ranges or None.

    A relative energy floor is important for whispering. Include a separate
    high band so that a soft breath or fricative between voiced words can
    supply evidence of continuity even when the low band is almost silent.
    """
    sr = _rate(sr)
    a = np.asarray(x, dtype=np.float64)
    if a.ndim != 1 or not len(a) or not np.isfinite(a).all():
        raise ValueError("Expected finite, nonempty mono audio")
    peak = float(np.max(np.abs(a)))
    if not peak:
        return None
    hop = round(sr * 0.010)
    # Normalize before squaring. This keeps the decision independent of recording gain.
    upper = min(8500.0, 0.45 * sr)
    voice = signal.sosfilt(
        signal.butter(3, [160, upper], fs=sr, btype="bandpass", output="sos"), a / peak
    )
    air = signal.sosfilt(
        signal.butter(3, min(3200.0, 0.65 * upper), fs=sr, btype="highpass", output="sos"), voice
    )
    full, top = _energy(voice, hop), _energy(air, hop)
    scale = max(float(np.percentile(full, 90)), 0.01 * float(full.max()))
    if scale <= 1e-24:
        return None
    # Cap the boost for the high band at 18 dB so inaudible hiss cannot fill every gap.
    air_scale = max(float(np.percentile(top, 90)), 0.016 * scale)
    level = 10 * np.log10(np.maximum(1e-12, np.maximum(full / scale, top / air_scale)))
    audible = np.flatnonzero(level >= -25.0)
    if not len(audible):
        return None
    pauses = _gaps(level, 25.0, hop)
    # A weaker side word may vanish at -18 dB, turning a real pause into
    # apparent leading silence. Always preserve every confident source gap.
    possible = pauses.copy()
    for candidate in _gaps(level, 18.0, hop):
        if not any(
            candidate["start"] < gap["end"] and gap["start"] < candidate["end"] for gap in pauses
        ):
            possible.append(candidate)
    possible.sort(key=lambda x: x["start"])
    return dict(
        sr=sr,
        length=len(a),
        first=int(audible[0] * hop),
        last=min(len(a), int((audible[-1] + 1) * hop)),
        pauses=pauses,
        possible=possible,
    )


def _extent(data: dict, sr: int) -> int:
    length = data["length"]
    if data["sr"] != sr or not 0 <= data["first"] < data["last"] <= length:
        raise ValueError("Inconsistent pause measurement clock")
    for key in ("pauses", "possible"):
        prev = 0
        for gap in data[key]:
            if not prev <= gap["start"] < gap["end"] <= length:
                raise ValueError("Invalid or overlapping pauses")
            prev = gap["end"]
    return length


def compare_pauses(
    source: dict | None, other: dict | None, placement: int | None, slot: int, leading: int, sr: int
) -> dict:
    """Compare an original and a candidate on the same frame clock as compare_body.

    Only new or lengthened internal gaps contribute. Source pauses get a
    shallower threshold and tolerance for shifts in translated syllable timing.
    An absent measurement provides no evidence for or against a new pause.
    """
    sr = _rate(sr)
    if any(not isinstance(v, (int, np.integer)) for v in (slot, leading)):
        raise ValueError("Expected frame counts")
    if placement is not None and (not isinstance(placement, (int, np.integer)) or placement < 0):
        raise ValueError("Expected a nonnegative placement in frames")
    if slot <= 0 or not 0 <= leading <= slot:
        raise ValueError("Expected a valid slot and leading margin")
    if source is not None and leading + _extent(source, sr) > slot:
        raise ValueError("Source outside slot")
    if other is not None:
        length = _extent(other, sr)
        if placement is not None and not 0 <= placement <= max(0, slot - length):
            raise ValueError("Candidate outside slot")
    if source is None or other is None or placement is None:
        return dict(available=False, cost=0.0, reasons=[], max_new_s=0.0, events=[])

    factor = min(1.0, float(slot / length))
    src_span = (source["last"] - source["first"]) / sr
    dst_span = (other["last"] - other["first"]) / sr
    events = []
    risk = False
    maximum = 0.0
    score = 0.0
    # Match in chronological order. Test both actual time in the slot and
    # progress through the utterance, so a legal shift is not a new gap.
    unused = 0
    for gap in other["pauses"]:
        left = (placement + factor * gap["start"]) / sr
        right = (placement + factor * gap["end"]) / sr
        width = (gap["end"] - gap["start"]) * factor / sr
        mid = (gap["start"] + gap["end"]) * 0.5
        aligned = (leading + source["first"] + (mid - other["first"]) * src_span / dst_span) / sr
        options = []
        for i in range(unused, len(source["possible"])):
            ref = source["possible"][i]
            center = (leading + 0.5 * (ref["start"] + ref["end"])) / sr
            delta = min(abs((left + right) * 0.5 - center), abs(aligned - center))
            duration = (ref["end"] - ref["start"]) / sr
            if delta <= 0.15 + 0.5 * max(duration, width):
                options.append((delta + 0.25 * abs(duration - width), i, duration))
        reference = 0.0
        if options:
            _, index, reference = min(options)
            # A short closure must not consume a later, much longer source
            # pause that another candidate gap may actually correspond to.
            unused = index + int(width >= 0.5 * reference)
        extra = max(0.0, width - reference)
        maximum = max(maximum, extra)
        # Moving a clause boundary in a long line is different from leaving a
        # short breath or a syllable stranded before the main utterance.
        fringe = factor * min(gap["start"] - other["first"], other["last"] - gap["end"]) / sr
        isolated = fringe <= 0.40
        severe = width >= 0.45 and extra >= 0.35 and (isolated or extra >= 0.20 * src_span)
        risk |= severe
        penalty = min(1.0, max(0.0, (extra - 0.15) / 0.55))
        score = max(score, penalty if severe else 0.35 * penalty)
        events.append(
            dict(
                start_s=float(left),
                end_s=float(right),
                duration_s=float(width),
                reference_s=float(reference),
                extra_s=float(extra),
                shorter_side_s=float(fringe),
                isolated_edge=bool(isolated),
                severe=bool(severe),
            )
        )
    return dict(
        available=True,
        cost=float(score),
        reasons=["new_internal_pause"] if risk else [],
        max_new_s=float(maximum),
        events=events,
    )
