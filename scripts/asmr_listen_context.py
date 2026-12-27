"""Read-only triage for optional development listening examples.

Use original-frame half-open bounds. Keep all formal evaluation items, including
abstentions, regardless of this check. No function selects an edit or retimes audio.
"""
from operator import index

import numpy as np


def _range(pair, n):
    a, b = map(index, pair)
    if not 0 <= a < b <= n:
        raise ValueError("Invalid interval")
    return a, b


def pause_budget(limits, window, tick_frames, quiet, reserved, speech_frames, take_frames):
    """Optimistic bound only. A possible pause still needs action and context review.

    quiet is a boolean mask over the full source. Each tick must be quiet both
    on the speech guide and in the louder source ear. Any intersection with a
    protected interval blocks the whole tick. Gaps beyond a blocker never count.
    The 105% fit check and original speech ratio apply to the trimmed take.
    """
    quiet = np.asarray(quiet)
    hop, speech, take = map(index, (tick_frames, speech_frames, take_frames))
    if quiet.ndim != 1 or quiet.dtype.kind != 'b' or min(hop, speech, take) <= 0:
        raise ValueError("Expected a boolean timeline and positive frame counts")
    n = len(quiet) * hop
    lo, hi = _range(limits, n)
    start, end = _range(window, n)
    if not lo <= start < end <= hi or speech > end - start or start % hop or end % hop:
        raise ValueError("Window must be tick-aligned within the available interval")
    free = quiet.copy()
    for region in reserved:
        a, b = _range(region, n)
        free[a // hop:(b + hop - 1) // hop] = False
    left = start // hop
    right = end // hop
    while (left - 1) * hop >= lo and free[left - 1]:
        left -= 1
    while (right + 1) * hop <= hi and free[right]:
        right += 1
    slot = (right - left) * hop
    return dict(pre=start - left * hop, post=right * hop - end, span=slot,
                over_fit=20 * take > 21 * slot,
                duration_mismatch=take > 2 * speech or 2 * take < speech)


def review_excerpt(source, renders, windows, protected, speech_positions, *,
                   context_confirmed, comfort_confirmed, meaning_confirmed, excluded=False):
    """Distinguish media failure, missing speech coverage and unresolved human checks.

    Compare each render against the original, never just against the other arm.
    No signal energy or punctuation substitutes for affirmative context evidence.
    Caller records reasons privately and sends no review item as a side effect.
    """
    if excluded:
        return ['excluded']
    if (source.ndim != 2 or source.shape[1] != 2 or not source.size
            or source.dtype != np.float32 or not np.isfinite(source).all()):
        raise ValueError("Expected a finite stereo float32 source")
    n = len(source)
    windows = sorted(_range(w, n) for w in windows)
    if any(v[1] > w[0] for v, w in zip(windows, windows[1:])):
        raise ValueError("Overlapping edits")
    positions = [index(t) for t in speech_positions]
    if any(t < 0 or t >= n for t in positions):
        raise ValueError("Invalid reference position")
    flags = set()
    if not positions or not all(any(a <= t < b for a, b in windows) for t in positions):
        flags.add('speech_coverage')
    guard = np.zeros(n, dtype=bool)
    editable = np.zeros(n, dtype=bool)
    for w in protected:
        a, b = _range(w, n)
        guard[a:b] = True
    for a, b in windows:
        editable[a:b] = True
    if (guard & editable).any():
        flags.add('protected_overlap')
    if len(renders) == 0:
        flags.add('missing_audio')
    for wave in renders:
        if wave.shape != source.shape or wave.dtype != source.dtype or not np.isfinite(wave).all():
            flags.add('media_alignment')
            continue
        diff = (wave.view(np.uint32) != source.view(np.uint32)).any(axis=1)
        if (diff & ~editable).any():
            flags.add('outside_changed')
        if (diff & guard).any():
            flags.add('protected_changed')
        if any(not diff[a:b].any() for a, b in windows):
            flags.add('unchanged_replacement')
    for tag, confirmed in [('context', context_confirmed), ('comfort', comfort_confirmed),
                           ('meaning', meaning_confirmed)]:
        if confirmed is not True:
            flags.add(tag + '_unconfirmed')
    return sorted(flags)
