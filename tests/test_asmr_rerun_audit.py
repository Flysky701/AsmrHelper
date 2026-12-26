"""Rerun evidence from synthetic stereo WAVs and workflow-shaped local reports."""

import json

import numpy as np
import pytest

from scripts.asmr_rerun_audit import audit
from src.asmr_remake.common import SR, digest, load, pcm_sha, save_audio, sha, write


def clip(root, name, states="R", *, gain=0.25, offset=0):
    """R = replaced, F = failed, P = protected. Keep the original PCM for F/P."""
    source = np.full((SR // 5, 2), 0.125, dtype="float32")
    source[-1] = len(name) / 128
    mixed = source.copy()
    cues = []
    for i, state in enumerate(states):
        start = offset + 2 * i * (SR // 100)
        end = start + SR // 100
        if state == "R":
            mixed[start:end] = gain
        cues.append(
            {
                "key": str(i),
                "start": start / SR,
                "end": end / SR,
                "status": {"R": "replaced", "F": "failed", "P": "protected"}[state],
                "chosen": "take1" if state == "R" else None,
                "source_text": "private-transcript",
                "translation": "private-translation",
                "mixed_cer": 0 if state == "R" else None,
            }
        )
    original = root.parent / "source" / f"{name}.wav"
    target = root / "audio" / f"{name}.wav"
    save_audio(original, source)
    save_audio(target, mixed)
    count = states.count("R")
    status = "complete" if count else "no_speech"
    if "F" in states:
        status = "partial" if count else "failed"
    changed = int(np.count_nonzero((mixed != source).any(axis=1)))
    return {
        "id": name,
        "language": "ja",
        "seconds": 1.25,
        "status": status,
        "input_sha256": sha(original),
        "source_pcm_sha256": pcm_sha(source),
        "output": target.relative_to(root).as_posix(),
        "output_sha256": sha(target),
        "pcm_sha256": pcm_sha(mixed),
        "pass_through": not count,
        "frames": len(mixed),
        "duration_s": len(mixed) / SR,
        "changed_frames": changed,
        "outside_changed_frames": 0,
        "outside_frames": len(mixed) - count * (SR // 100),
        "replaced": count,
        "regions": len(cues),
        "protected": states.count("P"),
        "transcript_checks_passed": count,
        "reasons": [],
        "cues": cues,
    }


def report(root, *items):
    path = root / "report.json"
    write(
        path,
        {
            "schema": 1,
            "items": list(items),
            "seconds": 3.2,
            "config": {"target": "zh"},
            "manifest_sha256": digest("manifest"),
            "fingerprint": digest("lock"),
            "resumed": False,
            "command": ["private-command", "--out", str(root)],
            "events": [
                {
                    "name": "takes_0_generate",
                    "stage": "generate",
                    "tasks": 3,
                    "scheduled": 3,
                    "returncode": 0,
                    "seconds": 1.2,
                }
            ],
        },
    )
    return path


@pytest.fixture
def pair(tmp_path):
    return tuple(
        report(root, clip(root, "private-id")) for root in (tmp_path / "a", tmp_path / "b")
    )


def test_fresh_rerun_only_exports_aggregates(pair):
    result = audit(*pair)
    assert not result["issues"]
    assert result["summary"]["fresh_pair"] is True
    assert result["runs"]["a"]["reused_tasks"] == 0
    assert result["runs"]["b"]["resumed"] is False
    assert result["summary"]["paired_changed_pcm_equal"] == {"count": 1, "total": 1}
    serialized = json.dumps(result, ensure_ascii=False)
    assert "private-" not in serialized and str(pair[0].parent) not in serialized


def test_two_fallbacks_do_not_improve_changed_audio_agreement(tmp_path):
    a, b = tmp_path / "a", tmp_path / "b"
    left = report(a, clip(a, "speech"), clip(a, "fallback", "F"), clip(a, "quiet", "P"))
    right = report(b, clip(b, "quiet", "P"), clip(b, "speech", gain=0.5), clip(b, "fallback", "F"))
    result = audit(left, right)
    assert result["runs"]["a"]["failed_rows"] == 1
    assert result["runs"]["a"]["pass_through_items"] == 2
    assert result["runs"]["b"]["speech_windows"] == 2
    assert result["runs"]["b"]["replaced_windows"] == 1
    assert result["runs"]["b"]["mixed_exact"] == 1
    summary = result["summary"]
    assert summary["paired_changed_pcm_equal"] == {"count": 0, "total": 1}
    assert summary["both_unchanged_speech"] == summary["both_no_speech"] == 1
    assert summary["both_replaced"] == summary["neither"] == 1


def test_pair_by_window_and_exclude_protected_regions(tmp_path):
    a, b = tmp_path / "a", tmp_path / "b"
    left = report(a, clip(a, "mix", "RRFFP"), clip(a, "shift"))
    right = report(b, clip(b, "mix", "RFRFP"), clip(b, "shift", offset=48))
    summary = audit(left, right)["summary"]
    assert summary["both_replaced"] == summary["neither"] == 1
    assert summary["only_a"] == summary["only_b"] == 1
    assert summary["unpaired_windows"] == 2


@pytest.mark.parametrize("field", ["manifest_sha256", "fingerprint"])
def test_identity_drift(pair, field):
    b = load(pair[1])
    b[field] = digest("different")
    write(pair[1], b)
    assert not audit(*pair)["summary"]["fresh_pair"]


@pytest.mark.parametrize(
    "resumed, event, reused",
    [(True, {}, 0), (False, {"scheduled": 1}, 2), (False, {"returncode": 1}, 0)],
)
def test_resumption_reuse_and_worker_failure_are_distinct(pair, resumed, event, reused):
    b = load(pair[1])
    b["resumed"] = resumed
    b["events"][0].update(event)
    write(pair[1], b)
    result = audit(*pair)
    assert not result["summary"]["fresh_pair"]
    assert result["runs"]["b"]["resumed"] is resumed
    assert result["runs"]["b"]["reused_tasks"] == reused


def test_missing_execution_evidence_is_unknown(pair):
    b = load(pair[1])
    del b["resumed"], b["events"]
    write(pair[1], b)
    result = audit(*pair)
    assert not result["summary"]["fresh_pair"]
    assert result["runs"]["b"]["resumed"] is None
    assert result["runs"]["b"]["reused_tasks"] is None


@pytest.mark.parametrize(
    "fault", ["unchanged_pcm", "missing_status", "outside", "duplicate", "escape", "tamper"]
)
def test_unverifiable_output_cannot_count_as_matching_changed_audio(pair, fault):
    b = load(pair[1])
    item = b["items"][0]
    if fault == "unchanged_pcm":
        # Matching input identities, different containers, no actual replacement.
        a = load(pair[0])
        a["items"][0]["source_pcm_sha256"] = item["pcm_sha256"]
        write(pair[0], a)
        item["source_pcm_sha256"] = item["pcm_sha256"]
    elif fault == "missing_status":
        del item["status"]
    elif fault == "outside":
        item["outside_changed_frames"] = 1
    elif fault == "duplicate":
        b["items"].append(item.copy())
    elif fault == "escape":
        item["output"] = "../a/" + item["output"]
    else:
        (pair[1].parent / item["output"]).write_bytes(b"invalid")
    write(pair[1], b)
    result = audit(*pair)
    assert result["issues"] and "private-" not in json.dumps(result["issues"])
    assert not result["summary"]["fresh_pair"]
    assert result["summary"]["paired_changed_pcm_equal"]["total"] == 0


def test_copied_run_is_not_fresh(pair):
    pair[1].write_bytes(pair[0].read_bytes())
    result = audit(*pair)
    assert "identical_reports" in result["issues"]
    assert not result["summary"]["fresh_pair"]


def test_manifest_rechecks_actual_changed_frames(tmp_path, pair):
    manifest = tmp_path / "inputs.json"
    write(manifest, {"items": [{"id": "private-id", "path": "source/private-id.wav"}]})
    with pytest.raises(ValueError, match="Manifest"):
        audit(*pair, manifest)
    for path in pair:
        report_data = load(path)
        report_data["manifest_sha256"] = sha(manifest)
        write(path, report_data)
    assert audit(*pair, manifest)["summary"]["source_checked"]

    # Both hashes still match. Shift the claimed edit without moving its waveform.
    b = load(pair[1])
    b["items"][0]["cues"][0].update(start=0.04, end=0.05)
    write(pair[1], b)
    result = audit(*pair, manifest)
    assert "source_verification_failed" in result["issues"]
    assert not result["summary"]["source_checked"]
    assert result["summary"]["paired_changed_pcm_equal"]["total"] == 0
