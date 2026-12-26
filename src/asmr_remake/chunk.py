"""Choose exact, disjoint ASMR render ranges and reassemble them without fades.

The pause detector is an acoustic heuristic. It uses neither words nor labels.
A marked boundary has no verified low-activity margin. A quiet boundary can
still contain a breath or whisper, so it never authorizes an audio edit.
"""

from __future__ import annotations

import math
from collections.abc import Sequence

import numpy as np
from scipy import ndimage, signal


def _integer(value) -> bool:
    return isinstance(value, (int, np.integer)) and not isinstance(value, bool)


def _audio(wave: np.ndarray, sr: int) -> np.ndarray:
    if not _integer(sr) or sr < 2000:
        raise ValueError("expected an integer sample rate of at least 2000 Hz")
    wave = np.asarray(wave)
    if wave.ndim != 2 or wave.shape[1] != 2 or wave.dtype.kind != "f":
        raise ValueError("expected floating point stereo audio with shape (frames, 2)")
    # Keep temporary arrays bounded even for an hour-long memory-mapped file.
    for start in range(0, len(wave), 131072):
        if not np.isfinite(wave[start : start + 131072]).all():
            raise ValueError("nonfinite audio samples")
    return wave


def _levels(x: np.ndarray, sr: int, hop: int) -> np.ndarray:
    """High-pass for analysis only. Use the louder ear to avoid phase cancellation."""
    sos = signal.butter(8, 170, btype="highpass", fs=sr, output="sos")
    state = signal.sosfilt_zi(sos)[:, :, None] * x[0]
    power = np.empty((len(x) + hop - 1) // hop)
    for index in range(0, len(power), 256):
        part = x[index * hop : (index + 256) * hop]
        high, state = signal.sosfilt(sos, part, axis=0, zi=state)
        np.square(high, out=high)
        start = np.arange(0, len(part), hop)
        values = np.add.reduceat(high, start, axis=0).max(axis=1)
        power[index : index + len(values)] = values / np.diff(np.r_[start, len(part)])
    return 10.0 * np.log10(np.maximum(power, 1e-14))


def _limits(level: np.ndarray, span: int) -> np.ndarray:
    # Estimate the noise floor and speech level locally, so a loud introduction
    # cannot make a later soft-spoken passage look like a continuous pause.
    anchors = np.arange(0, len(level), max(1, span // 2))
    limits = []
    for pos in anchors:
        block = level[max(0, pos - span) : pos + span]
        floor, loud = np.percentile(block, (10, 95))
        loud = max(loud, block.max() - 20.0)
        limits.append(max(-75.0, min(loud - 12.0, max(loud - 27.0, floor + 6.0))))
    return np.interp(np.arange(len(level)), anchors, limits)


def _candidates(x: np.ndarray, sr: int, target: int, maximum: int):
    hop = min(round(0.01 * sr), max(1, target // 10))
    level = _levels(x, sr, hop)
    limit = _limits(level, max(1, maximum // hop))
    # An even maximum filter tests both sides of the *boundary* at i * hop.
    margin = max(1, min(round(0.06 * sr / hop), target // (4 * hop)))
    peak = ndimage.maximum_filter1d(level, size=2 * margin, mode="nearest")
    quiet = peak <= limit
    quiet[:margin] = False
    quiet[len(quiet) - margin + 1 :] = False
    changes = np.flatnonzero(np.diff(np.r_[False, quiet, False]))
    starts, stops = changes[::2], changes[1::2] - 1
    centers = (starts + stops) // 2

    # Prefer a long pause's interior. Keep low-level valleys as fallback cuts.
    interior = ndimage.distance_transform_edt(quiet)
    edge_cost = np.clip(1 - interior * hop / (0.18 * sr), 0, 1) ** 2
    cost = np.where(quiet, 0.03 + 0.25 * edge_cost, 3.0 + np.clip((peak - limit) / 30, 0, 1))
    step = max(1, min(round(0.25 * sr / hop), target // (8 * hop)))
    grid = np.arange(0, len(level), step)
    buckets = np.pad(cost, (0, -len(cost) % step), constant_values=np.inf).reshape(-1, step)
    minima = grid + np.argmin(buckets, axis=1)
    ticks = np.unique(np.r_[grid, minima, starts, centers, stops])
    frames = np.r_[ticks * hop, len(x)]
    risks = np.r_[~quiet[ticks], False]
    risks[0] = False
    return frames, np.r_[cost[ticks], 0.0], risks


def _path(frames: np.ndarray, cost: np.ndarray, target: int, maximum: int) -> list[int]:
    """Choose globally compatible pauses with a soft preference for target-sized blocks."""
    lower = np.searchsorted(frames, frames - maximum)
    total = np.zeros(len(frames))
    previous = np.zeros(len(frames), dtype=np.int64)
    for i in range(1, len(frames)):
        lo = lower[i]
        ratio = (frames[i] - frames[lo:i]) / target
        # Penalize tiny remainders at either end rather than cutting greedily
        # and discovering a sub-second last block after the preceding render.
        length_cost = (ratio - 1.0) ** 2 + 12.0 * np.maximum(0.45 - ratio, 0.0) ** 2
        options = total[lo:i] + length_cost
        j = int(np.argmin(options))
        total[i] = options[j] + cost[i]
        previous[i] = lo + j
    route = [len(frames) - 1]
    while route[-1] > 0:
        route.append(int(previous[route[-1]]))
    return route[::-1]


def divide(
    x: np.ndarray, sr: int, *, target_s: float = 20.0, maximum_s: float = 27.0
) -> list[dict]:
    """Return a deterministic partition in half-open sample coordinates.

    A track within the cap needs no cuts. Otherwise, risk_start/risk_end name
    forced cuts affecting the adjacent chunks. The aggregate risk flag is true
    on either side of such a cut. Original audio is never altered or resampled.
    """
    x = _audio(x, sr)
    sr = int(sr)
    if (
        not all(
            isinstance(v, (int, float, np.integer, np.floating))
            and not isinstance(v, bool)
            and math.isfinite(v)
            and v > 0
            for v in (target_s, maximum_s)
        )
        or target_s > maximum_s
    ):
        raise ValueError("require finite 0 < target_s <= maximum_s")
    target = round(float(target_s) * sr)
    maximum = math.floor(float(maximum_s) * sr + 1e-8)
    if min(target, maximum) < 1:
        raise ValueError("chunk durations must span at least one frame")
    if not len(x):
        return []
    if len(x) <= maximum:
        frames, risks, route = [0, len(x)], [False, False], [0, 1]
    else:
        frames, cost, risks = _candidates(x, sr, target, maximum)
        route = _path(frames, cost, target, maximum)
    return [
        {
            "start_frame": int(frames[a]),
            "end_frame": int(frames[b]),
            "risk": bool(risks[a] or risks[b]),
            "risk_start": bool(risks[a]),
            "risk_end": bool(risks[b]),
        }
        for a, b in zip(route[:-1], route[1:], strict=True)
    ]


def _validate_windows(
    source: np.ndarray, piece: np.ndarray, windows, sr: int
) -> list[tuple[int, int]]:
    if not isinstance(windows, Sequence) or isinstance(windows, (str, bytes)):
        raise ValueError("expected a sequence of local edit intervals")
    spans = []
    for window in windows:
        try:
            left, right = map(float, window)
        except (TypeError, ValueError, OverflowError) as error:
            raise ValueError("expected pairs of local edit times") from error
        if not (math.isfinite(left) and math.isfinite(right * sr) and 0 <= left <= right):
            raise ValueError("invalid local edit interval")
        start, end = round(left * sr), round(right * sr)
        if end > len(source):
            raise ValueError("local edit interval exceeds the chunk")
        spans.append((start, end))
    spans.sort()
    cursor = 0
    for start, end in spans + [(len(source), len(source))]:
        if start < cursor:
            raise ValueError("overlapping local edit intervals")
        if not np.array_equal(source[cursor:start], piece[cursor:start]):
            raise ValueError("rendered samples changed outside local edit windows")
        cursor = end
    return spans


def join(
    original: np.ndarray, pieces: Sequence[np.ndarray | None], ranges: Sequence[dict], sr: int
) -> np.ndarray:
    """Reassemble aligned stereo renders, using the source for each failed piece.

    The renderer owns the fades within its allowed edits. This function never
    blends a neighboring block, normalizes a track, inserts samples or trims one.
    Supply edit_windows in each range as chunk-local seconds for a strict
    unchanged-sample check. An empty list permits no changes. Without that key,
    the caller must already have checked the rendered piece.
    """
    original = _audio(original, sr)
    if len(ranges) != len(pieces):
        raise ValueError("one piece required per range")
    out = original.copy()
    cursor = 0
    for bounds, piece in zip(ranges, pieces, strict=True):
        if not isinstance(bounds, dict):
            raise ValueError("expected frame range dictionaries")
        a, b = bounds.get("start_frame"), bounds.get("end_frame")
        if not (_integer(a) and _integer(b) and a == cursor and a < b <= len(original)):
            raise ValueError("ranges must cover every frame exactly once, in order")
        if piece is not None:
            wave = _audio(piece, sr)
            if wave.shape != original[a:b].shape:
                raise ValueError("piece length does not match its range")
            if wave.dtype.itemsize > out.dtype.itemsize:
                limit = np.finfo(out.dtype).max
                if wave.max() > limit or wave.min() < -limit:
                    raise ValueError("piece exceeds the original sample dtype")
            if "edit_windows" in bounds:
                spans = _validate_windows(original[a:b], wave, bounds["edit_windows"], int(sr))
                # Copy just the declared edits. Even the sign bits of original
                # zero samples outside them survive a numerically equal render.
                for start, end in spans:
                    out[a + start : a + end] = wave[start:end]
            else:
                out[a:b] = wave
        cursor = b
    if cursor != len(original):
        raise ValueError("incomplete coverage of original frames")
    return out
