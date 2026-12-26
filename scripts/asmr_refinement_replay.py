"""Replay the two-wave selector on local onsets.json without synthesis or waveform edits."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from src.asmr_remake import continuity, takes
from src.asmr_remake.common import load, sha

_POLICIES = ("all", "first", "rescue", "threshold")
_TRIAL_FIELDS = ("id", "strategy", "text", "accepted", "score")


def _index(clips, report, count):
    """Bind each pre-mix speech window to its own report, including split recordings."""
    rows = {}
    for item in report["items"]:
        for cue in item["cues"]:
            key = (item["id"], cue["block"], cue["key"])
            if key in rows:
                raise ValueError("Duplicate report window")
            rows[key] = cue

    expected = {}
    seen = set()
    for clip in clips:
        for cue in clip["cues"]:
            key = (clip["parent"], clip["id"], cue["key"])
            if key not in rows:
                raise ValueError("Unmatched state window")
            row = rows.pop(key)
            if cue["status"] != "speech":
                if row.get("chosen") or row.get("trials") or row["status"] == "replaced":
                    raise ValueError("Unexpected decision on a non-speech window")
                continue
            trials = cue["candidates"]
            if sorted(t["index"] for t in trials) != list(range(count)):
                raise ValueError("Expected two complete waves of candidates")
            if len(row["trials"]) != count:
                raise ValueError("Invalid report trials")
            if (row["status"] == "replaced") != bool(row["chosen"]):
                raise ValueError("Invalid recorded choice")
            for t in trials:
                recorded = row["trials"][t["index"]]
                if (
                    t["id"] in seen
                    or any(recorded.get(k) != t[k] for k in _TRIAL_FIELDS)
                    or recorded.get("seed") != t.get("seed")
                ):
                    raise ValueError("Trial differs from report")
                seen.add(t["id"])
            expected[key] = row["chosen"]
    if rows or not expected:
        raise ValueError("Missing state windows or no speech candidates")
    return expected


def _select(clips, config, policy):
    variants = config["variants"]
    choices = {}
    retained = set()
    # Only alter the list of available takes. Keep the complete group of neighbours,
    # the original references, onsets and scores. attach() writes to the copied cues.
    for clip in clips:
        cues = []
        for original in clip["cues"]:
            cue = original.copy()
            cue.pop("sequence", None)
            cues.append(cue)
            if cue["status"] != "speech":
                continue
            first = [t for t in cue["candidates"] if t["index"] < variants]
            if (
                policy == "first"
                or (policy == "rescue" and any(t["accepted"] for t in first))
                or (policy == "threshold" and not takes.need_retry({"candidates": first}, config))
            ):
                cue["candidates"] = first
            retained.update(t["id"] for t in cue["candidates"])

        continuity.attach(dict(clip, cues=cues))
        for cue in cues:
            if cue["status"] != "speech":
                continue
            eligible = [t for t in cue["candidates"] if t["accepted"]]
            if not eligible:
                continue
            if cue.get("sequence"):
                take = next(t for t in eligible if t["id"] == cue["sequence"]["chosen"])
            else:
                take = max(eligible, key=lambda t: (t["score"], -t["index"]))
            choices[(clip["parent"], clip["id"], cue["key"])] = take
    return choices, retained


def replay(clips, report):
    """Return aggregate selection changes only. No saved cue, take, or file is modified."""
    config = report["config"]
    if not all(config.get(k) is True for k in ("refinement", "onsets", "continuity")):
        raise ValueError("Expected refinement with onsets and continuity")
    first, extra = config["variants"], config["retries"]
    if first < 1 or extra < 1:
        raise ValueError("Missing first or second wave")
    expected = _index(clips, report, first + extra)
    baseline, all_ids = _select(clips, config, "all")
    if any(baseline.get(k, {}).get("id") != v for k, v in expected.items()):
        raise ValueError("Full-pool choices do not reproduce the saved decisions")
    results = {}
    for policy in _POLICIES:
        choices, retained = (
            (baseline, all_ids) if policy == "all" else _select(clips, config, policy)
        )
        common = baseline.keys() & choices.keys()
        changed = [k for k in common if baseline[k]["id"] != choices[k]["id"]]
        removed = sum(baseline[k]["id"] not in retained for k in changed)
        results[policy] = dict(
            requests=len(retained),
            eligible=len(choices),
            lost_eligible=len(baseline.keys() - choices.keys()),
            changed_choices=len(changed),
            removed_choices=removed,
            indirect_changes=len(changed) - removed,
            text_changes=sum(baseline[k]["text"] != choices[k]["text"] for k in changed),
            flagged_lead_ins=sum(
                (t.get("lead_in") or {}).get("flag") is True for t in choices.values()
            ),
            unknown_lead_ins=sum(
                (t.get("lead_in") or {}).get("flag") is None for t in choices.values()
            ),
        )
    return results


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--run", type=Path, required=True, help="Completed development run directory"
    )
    root = parser.parse_args(argv).run
    files = [root / "state/onsets.json", root / "report.json"]
    before = [sha(path) for path in files]
    results = replay(*(load(path) for path in files))
    if before != [sha(path) for path in files]:
        raise RuntimeError("Run changed during replay")
    print(json.dumps(results, indent=2, allow_nan=False))


if __name__ == "__main__":
    main()
