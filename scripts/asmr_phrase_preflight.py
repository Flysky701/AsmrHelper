"""Plan whole phrases in explicitly reviewed half-open source intervals.

Use frames on one clock. 'units' are proposed complete utterances, never
individual words. 'slot' is the permitted envelope, 'speech' the immutable
source timing. 'natural' lists measured native lengths of intact, same-script
free-duration readings. Never pass a forced file length or a rate estimate.
'events' is a reviewed protection list ([] for a confirmed empty list, null
for missing evidence). Low signal levels do not count as review.

Each record supplies total 'frames', affirmative 'rights' and 'context'
(a complete action and a self-contained scene), and a 'meaning' decision
per unit. Use 'protected' for additional reserved spans and 'positions' for
independent speech anchors. Mark an empty record 'control' only after
confirming that the source needs no dialogue replacement.

Recompute trim measurements for a changed slot. A developable plan only
establishes native timing feasibility for the evidence provided here.
This routine only proposes times. It neither renders nor changes downstream
quality rules. For aggregate output pass a JSON array of records on stdin.
"""
import json
import sys
from collections import Counter


def _bounds(pair, frames):
    start, stop = pair
    if (type(start) is not int or type(stop) is not int
            or not 0 <= start < stop <= frames):
        raise ValueError("Invalid frame interval")
    return start, stop


def protection_envelope(frames, slot, speech, events, *, placement=None, positions=()):
    """Shrink only the margins of a proposed slot, never a voice or a waveform.

    None means no supported envelope. Preflight still needs separate script,
    action and timing evidence before it can schedule a whole utterance.
    Keep the original conflict in baseline counts even if a repair is possible.
    """
    if events is None:
        return None
    left, right = _bounds(slot, frames)
    a, b = _bounds(speech, frames)
    if placement is not None:
        start, end = _bounds(placement, frames)
        a, b = min(a, start), max(b, end)
    for p in positions:
        if type(p) is not int or not 0 <= p < frames:
            raise ValueError("Invalid speech position")
        if left <= p < right:
            a, b = min(a, p), max(b, p + 1)
    if not left <= a < b <= right:
        return None
    for guard in events:
        x, y = _bounds(guard, frames)
        if y <= a:
            left = max(left, y)
        elif x >= b:
            right = min(right, x)
        else:
            return None
    return left, right


def preflight(record):
    frames = record["frames"]
    if type(frames) is not int or frames <= 0:
        raise ValueError("Invalid frame count")
    units = record["units"]
    if not units:
        if record.get("control") is True:
            return "control", [], []
        return "unresolved", ["no_units"], []

    # Phase 1: diagnose the proposed script and event map before scheduling.
    issues = set()
    if record.get("rights") is not True:
        issues.add("rights")
    if record.get("context") is not True:
        issues.add("context")
    events = record.get("events")
    if events is None:
        issues.add("event_review")
        events = []
    guards = [_bounds(x, frames) for x in events + record.get("protected", [])]
    slots = [_bounds(u["slot"], frames) for u in units]
    anchors = record.get("positions")
    if anchors is not None:
        if any(type(p) is not int or not 0 <= p < frames for p in anchors):
            raise ValueError("Invalid speech position")
        if (any(not any(a <= p < b for a, b in slots) for p in anchors)
                or any(not any(a <= p < b for p in anchors) for a, b in slots)):
            issues.add("coverage")
    if any(end > start for (_, end), (start, _) in zip(slots, slots[1:])):
        issues.add("order")
    conflict = any(a < y and x < b for a, b in slots for x, y in guards)
    if conflict:
        issues.add("protected_overlap")
    for u in units:
        if u.get("meaning") is not True:
            issues.add("meaning")

    # Timing evidence can be counted on all records, even when scheduling stops.
    candidates = []
    for u, (left, right) in zip(units, slots):
        a, b = _bounds(u["speech"], frames)
        if not left <= a < b <= right:
            issues.add("source_boundary")
        durations = u.get("natural") or []
        if any(type(n) is not int or n <= 0 for n in durations):
            raise ValueError("Invalid measured duration")
        duration = b - a
        usable = [n for n in durations
                  if n <= right - left and duration <= 2 * n and n <= 2 * duration]
        if not usable:
            issues.add("no_native_fit" if durations else "no_native_evidence")
        candidates.append(usable)

    if issues:
        return ("protection_conflict" if conflict else "unresolved"), sorted(issues), []

    # Phase 2: no partial plan. Prefer the closest measured duration and start
    # at the speech onset unless the reviewed envelope requires an earlier start.
    plan = []
    for u, (_, right), available in zip(units, slots, candidates):
        a, b = u["speech"]
        length = min(available, key=lambda n: (abs(n - (b - a)), n))
        start = min(a, right - length)
        plan.append((start, start + length))
    return "developable", [], plan


def summarize(records):
    categories = Counter(dict.fromkeys(
        ("developable", "unresolved", "protection_conflict", "control"), 0))
    reasons = Counter()
    for item in records:
        category, issues, _ = preflight(item)
        categories[category] += 1
        reasons.update(issues)
    return dict(total=sum(categories.values()), categories=dict(categories),
                overlapping_reasons=dict(sorted(reasons.items())))


if __name__ == "__main__":
    print(json.dumps(summarize(json.load(sys.stdin)), sort_keys=True))
