"""Summarize paired replacement coverage without adding files to the frozen pipeline."""

from __future__ import annotations

import argparse
import json
import re
import sys
from collections import Counter
from pathlib import Path
from tempfile import TemporaryDirectory

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from src.asmr_remake.common import SR, load, pcm_sha, read_items, sha, sound
from src.asmr_remake.comparison import compare_runs


def _hash(value):
    return isinstance(value, str) and re.fullmatch(r"[0-9a-f]{64}", value) is not None


def _execution(report, issues):
    resumed = report.get("resumed")
    if resumed is not False:
        issues.add("resumed" if resumed is True else "unknown_resume")
    result = {
        "resumed": resumed if type(resumed) is bool else None,
        "reused_tasks": None,
        "worker_failures": None,
    }
    events = report.get("events")
    if not isinstance(events, list) or not events:
        issues.add("missing_job_events")
        return result
    reused = failures = 0
    for event in events:
        if (
            not isinstance(event, dict)
            or any(type(event.get(k)) is not int for k in ("scheduled", "tasks", "returncode"))
            or not 0 <= event["scheduled"] <= event["tasks"]
            or not event["tasks"]
        ):
            issues.add("invalid_job_events")
            return result
        reused += event["tasks"] - event["scheduled"]
        failures += event["returncode"] != 0
    if reused:
        issues.add("reused_jobs")
    if failures:
        issues.add("worker_failure")
    return dict(result, reused_tasks=reused, worker_failures=failures)


def _windows(row, output):
    """Check the original report against the verified output. Index by frame, not cue order."""
    cues = row.get("cues")
    if not isinstance(cues, list) or not _hash(row.get("source_pcm_sha256")):
        return None
    if (
        not _hash(row.get("input_sha256"))
        or not _hash(row.get("output_sha256"))
        or output["sample_rate"] != SR
        or output["channels"] != 2
        or row.get("frames") != output["frames"]
    ):
        return None
    windows = {}
    for cue in cues:
        if not isinstance(cue, dict) or cue.get("status") not in (
            "protected",
            "failed",
            "unclear",
            "speech",
            "replaced",
        ):
            return None
        if cue["status"] == "protected":
            continue
        times = (cue.get("start"), cue.get("end"))
        if not all(type(t) in (int, float) and 0 <= t <= row["frames"] / SR + 1e-9 for t in times):
            return None
        window = tuple(round(t * SR) for t in times)
        if window[0] >= window[1] or window in windows:
            return None
        windows[window] = cue["status"] == "replaced"
    count = sum(windows.values())
    changed = row.get("changed_frames")
    if (
        type(changed) is not int
        or not 0 <= changed <= row["frames"]
        or row.get("outside_changed_frames") != 0
        or bool(changed) != (output["pcm_sha256"] != row["source_pcm_sha256"])
        or row.get("pass_through") is not (count == 0)
        or row.get("replaced") != count
        or bool(count) != bool(changed)
        or (row["status"] == "complete" and (not count or count != len(windows)))
        or (row["status"] == "no_speech" and windows)
        or (row["status"] == "failed" and count)
    ):
        return None
    return windows


def _check_source(source, row, path, windows):
    """Optionally verify actual changed frames, including every declared edit."""
    rendered = sound(path)
    if source.shape != rendered.shape or pcm_sha(rendered) != row["pcm_sha256"]:
        return False
    changed = (source.view("u4") != rendered.view("u4")).any(axis=1)
    if int(changed.sum()) != row["changed_frames"]:
        return False
    outside = np.ones(len(changed), dtype=bool)
    for (start, end), replaced in windows.items():
        if replaced:
            if not changed[start:end].any():
                return False
            outside[start:end] = False
    return not changed[outside].any()


def audit(a: Path, b: Path, manifest: Path | None = None) -> dict:
    """Return aggregate evidence only. Never follow a manifest path supplied by a report."""
    paths = {"a": a.resolve(), "b": b.resolve()}
    before = {side: sha(path) for side, path in paths.items()}
    data = {side: load(path) for side, path in paths.items()}
    # Reuse the existing file, PCM, format and shared-inode checks. Keep its private
    # per-item diagnostics out of the summary and out of the two run directories.
    with TemporaryDirectory() as tmp:
        comparison = compare_runs(a, b, Path(tmp))
    if any(before[k] != run["report_sha256"] for k, run in comparison["runs"].items()):
        raise RuntimeError("Report changed during audit")

    issues = set()
    if not comparison["summary"]["comparable_runs"]:
        issues.add("comparison_failed")
    if paths["a"].parent == paths["b"].parent:
        issues.add("same_run_directory")
    if before["a"] == before["b"]:
        issues.add("identical_reports")
    for key in ("fingerprint", "manifest_sha256"):
        if not _hash(data["a"].get(key)) or data["a"][key] != data["b"].get(key):
            issues.add("mismatched_or_missing_" + key)
    runs = {}
    rows = {}
    for side, report in data.items():
        runs[side] = _execution(report, issues)
        runs[side].update(
            seconds=comparison["runs"][side]["seconds"],
            failed_rows=sum(row.get("status") == "failed" for row in report["items"]),
            pass_through_items=0,
            speech_windows=0,
            replaced_windows=0,
            mixed_exact=0,
        )
        rows[side] = {row["id"]: row for row in report["items"]}

    sources = None
    if manifest is not None:
        manifest_hash = sha(manifest)
        if any(report.get("manifest_sha256") != manifest_hash for report in data.values()):
            raise ValueError("Manifest does not match both reports")
        sources = {s["id"]: s for s in read_items(manifest)}
        if sha(manifest) != manifest_hash or any(sources.keys() != r.keys() for r in rows.values()):
            raise ValueError("Manifest or item set changed")

    totals = Counter()
    for item in comparison["items"]:
        if (
            not item["same_input"]
            or not item["audio"].get("aligned")
            or item.get("shared_output")
            or any(
                item[side][0]["issues"] or not item[side][0]["output"]["valid"] for side in paths
            )
        ):
            issues.add("unverified_pair")
            continue
        name = item["id"]
        pair = {side: records[name] for side, records in rows.items()}
        windows = {k: _windows(row, item[k][0]["output"]) for k, row in pair.items()}
        if (
            None in windows.values()
            or pair["a"]["source_pcm_sha256"] != pair["b"]["source_pcm_sha256"]
        ):
            issues.add("inconsistent_edit_evidence")
            continue
        if sources is not None:
            spec = sources[name]
            source = sound(Path(spec["path"]))
            if (
                spec["sha256"] != pair["a"]["input_sha256"]
                or pcm_sha(source) != pair["a"]["source_pcm_sha256"]
                or any(
                    not _check_source(source, row, paths[k].parent / row["output"], windows[k])
                    for k, row in pair.items()
                )
            ):
                issues.add("source_verification_failed")
                continue

        totals["verified_pairs"] += 1
        for side, row in pair.items():
            runs[side]["pass_through_items"] += row["pass_through"]
            runs[side]["speech_windows"] += len(windows[side])
            runs[side]["replaced_windows"] += row["replaced"]
            runs[side]["mixed_exact"] += sum(
                cue["status"] == "replaced" and cue.get("mixed_cer") == 0 for cue in row["cues"]
            )
        left, right = windows["a"], windows["b"]
        totals["unpaired_windows"] += len(left.keys() ^ right.keys())
        for w in left.keys() & right.keys():
            key = {
                (True, True): "both_replaced",
                (True, False): "only_a",
                (False, True): "only_b",
                (False, False): "neither",
            }[left[w], right[w]]
            totals[key] += 1
        if all(row["replaced"] for row in pair.values()):
            totals["changed_pairs"] += 1
            totals["equal_pairs"] += item["audio"]["pcm_bytes_equal"]
        elif all(row["pass_through"] for row in pair.values()):
            if left and right:
                totals["both_unchanged_speech"] += 1
            elif all(row["status"] == "no_speech" for row in pair.values()):
                totals["both_no_speech"] += 1

    summary = {
        k: totals[k]
        for k in (
            "verified_pairs",
            "both_unchanged_speech",
            "both_no_speech",
            "both_replaced",
            "only_a",
            "only_b",
            "neither",
            "unpaired_windows",
        )
    }
    summary.update(
        union_ids=len(comparison["items"]),
        fresh_pair=not issues,
        source_checked=manifest is not None and totals["verified_pairs"] == len(sources) > 0,
        paired_changed_pcm_equal={"count": totals["equal_pairs"], "total": totals["changed_pairs"]},
    )
    return {"schema": 1, "runs": runs, "summary": summary, "issues": sorted(issues)}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--a", required=True, type=Path)
    parser.add_argument("--b", required=True, type=Path)
    parser.add_argument(
        "--manifest", type=Path, help="Trusted local input list for direct PCM checks"
    )
    args = parser.parse_args(argv)
    result = audit(args.a, args.b, args.manifest)
    print(json.dumps(result, indent=2, allow_nan=False))
    return int(not result["summary"]["fresh_pair"])


if __name__ == "__main__":
    raise SystemExit(main())
