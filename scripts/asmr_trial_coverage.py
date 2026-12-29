"""Audit a continuous trial CSV without opening audio or printing cue data.

Use the decoded track's frame count and sample rate. Times are seconds on the
original timeline. Count whole edit windows and placed takes separately.
"""

import argparse
import csv
import json
import math
from pathlib import Path


def summarize(stream, *, frames, sample_rate):
    """Validate a complete, ordered partition of [0, frames) and return totals."""
    if any(type(n) is not int or n <= 0 for n in (frames, sample_rate)):
        raise ValueError("Expected positive integer frames and sample rate")

    def frame(value):
        try:
            seconds = float(value)
        except (ValueError, TypeError):
            raise ValueError("Missing or invalid time") from None
        if not math.isfinite(seconds) or seconds < 0 or seconds > (frames + 1) / sample_rate:
            raise ValueError("Time outside track")
        return round(seconds * sample_rate)

    rows = csv.DictReader(stream, strict=True)
    required = {"cue", "start_s", "end_s", "audio", "placed_start_s", "placed_end_s"}
    header = rows.fieldnames or []
    if not required.issubset(header) or len(set(header)) != len(header):
        raise ValueError("Missing or duplicate columns")

    seen = set()
    cursor = inserted = cue_frames = edit_frames = placed_frames = 0
    for row in rows:
        if None in row or any(row[k] is None for k in required):
            raise ValueError("Malformed timeline row")
        start, end = frame(row["start_s"]), frame(row["end_s"])
        if start != cursor or not start < end <= frames:
            raise ValueError("Expected contiguous, nonempty, ordered intervals")
        cursor = end
        cue, mode = row["cue"].strip(), row["audio"].strip()
        left, right = row["placed_start_s"].strip(), row["placed_end_s"].strip()
        if mode == "original_gap":
            if cue or left or right:
                raise ValueError("A gap cannot contain a cue or placement")
            continue
        if not cue or cue in seen:
            raise ValueError("Missing or repeated cue identifier")
        seen.add(cue)
        cue_frames += end - start
        if mode == "zh_trial":
            a, b = frame(left), frame(right)
            if not start <= a < b <= end:
                raise ValueError("Placement outside its edit window")
            inserted += 1
            edit_frames += end - start
            placed_frames += b - a
        elif mode.startswith("original_") and mode != "original_":
            if left or right:
                raise ValueError("A retained cue cannot contain a placement")
        else:
            raise ValueError("Unknown audio mode")
    if cursor != frames:
        raise ValueError("Incomplete track")
    return dict(sample_rate=sample_rate, frames=frames, cues=len(seen),
                inserted=inserted, retained=len(seen) - inserted,
                cue_frames=cue_frames, gap_frames=frames - cue_frames,
                edit_frames=edit_frames, retained_cue_frames=cue_frames - edit_frames,
                placed_frames=placed_frames)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("timeline", type=Path)
    parser.add_argument("--frames", type=int, required=True)
    parser.add_argument("--sample-rate", type=int, default=48000)
    args = parser.parse_args()
    try:
        with args.timeline.open(encoding="utf-8-sig", newline="") as stream:
            counts = summarize(stream, frames=args.frames, sample_rate=args.sample_rate)
    except (OSError, ValueError, csv.Error):
        parser.error("Cannot read a complete trial timeline for the supplied track")
    print(json.dumps(counts, sort_keys=True))


if __name__ == "__main__":
    main()
