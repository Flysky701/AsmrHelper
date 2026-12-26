"""Exercise the engineering audit with tiny, generated WAVs only."""

import copy
import json
import math

import numpy as np
import pytest
import soundfile as sf

from src.asmr_remake.common import pcm_sha, sha
from src.asmr_remake.comparison import compare_runs


def write(path, obj):
    path.parent.mkdir(exist_ok=True, parents=True)
    path.write_text(json.dumps(obj, ensure_ascii=False), encoding="utf8")
    return path


def report(root, side, rows, **extra):
    fields = {
        "fingerprint": "frozen",
        "config": {"target": "zh"},
        "seconds": 7.4,
        "timings": {"warmup": 1.4},
        "items": rows,
    }
    fields.update(extra)
    return write(root / side / "report.json", fields)


def row(root, side, ident, audio=None, *, status="complete", rate=48000, subtype="FLOAT"):
    entry = {
        "id": ident,
        "status": status,
        "language": "ja",
        "seconds": 1.5,
        "input_sha256": "a" * 64,
        "output": None,
        "pcm_sha256": None,
        "reasons": [],
        "cues": [
            {
                "source_text": "おはよう",
                "translation": "早上好",
                "chosen": "01",
                "start": 0,
                "end": 0.09,
                "status": "ready",
                "reason": "",
            }
        ],
    }
    if audio is not None:
        path = root / side / "clips" / f"{ident}.wav"
        path.parent.mkdir(exist_ok=True, parents=True)
        sf.write(path, audio, rate, subtype=subtype)
        pcm, _ = sf.read(path, dtype="float32", always_2d=True)
        entry.update(output=f"clips/{ident}.wav", pcm_sha256=pcm_sha(pcm), output_sha256=sha(path))
    return entry


def test_compare_pair_order_rms_and_pcm_bytes(tmp_path):
    x = np.full((240, 2), 0.25, dtype="float32")
    a = report(tmp_path, "first", [row(tmp_path, "first", "x", x), row(tmp_path, "first", "y", x)])
    moved = row(tmp_path, "next", "x", 2 * x)
    moved["seconds"] = 4.25
    b = report(
        tmp_path, "next", [row(tmp_path, "next", "y", x, subtype="PCM_16"), moved], seconds=10
    )
    out = tmp_path / "check"
    data = compare_runs(a, b, out)
    assert data == json.loads((out / "comparison.json").read_text("utf8"))
    assert data["issues"] == []
    s = data["summary"]
    assert s["comparable_runs"] and s["all_outputs_verified"]
    assert s["seconds_delta"] == pytest.approx(2.6)
    assert s["max_abs_diff"] == 0.25
    assert s["rms_diff_dbfs"] == pytest.approx(10 * math.log10(0.25**2 / 2))
    assert s["agreement"]["pcm_bytes_equal"] == {"count": 1, "total": 2, "rate": 0.5}
    assert s["agreement"]["source_text"]["rate"] == 1
    assert data["runs"]["a"]["timing"]["timings"] == {"warmup": 1.4}
    assert data["runs"]["b"]["sum_item_seconds"] == 5.75
    first, second = data["items"]
    assert first["id"] == "x" and first["seconds_delta"] == 2.75
    diff = first["audio"]
    assert diff["rms_diff_dbfs"] == pytest.approx(20 * math.log10(0.25))
    assert diff["level_delta_db"] == pytest.approx(20 * math.log10(2))
    assert diff["differing_pcm_bytes"] == np.count_nonzero(x.view("u1") != (2 * x).view("u1"))
    assert diff["total_pcm_bytes"] == x.nbytes
    assert not second["audio"]["file_equal"] and second["audio"]["pcm_bytes_equal"]
    assert second["audio"]["difference_silent"] and second["audio"]["rms_diff_dbfs"] is None
    md = (out / "comparison.md").read_text(encoding="utf8")
    assert "工程完成率" in md and "听感质量另由盲听评价" in md and "−∞" in md


def test_cues_exact_values_missing_window_and_null_choices(tmp_path):
    x = np.ones(128, dtype="float32") * 0.1
    a = row(tmp_path, "a", "item", x)
    b = row(tmp_path, "b", "item", x)
    extra = copy.deepcopy(a["cues"][0])
    extra.update(start=0.20, end=0.4, translation=None, chosen=None)
    a["cues"].append(extra)
    b["cues"].append(copy.deepcopy(extra))
    a["cues"].append(copy.deepcopy(extra))
    b["cues"][0].update(end=0.09001, source_text="用词变化", translation=None, chosen="B")
    result = compare_runs(
        report(tmp_path, "a", [a]), report(tmp_path, "b", [b]), tmp_path / "audit"
    )
    fields = result["summary"]["agreement"]
    assert fields["window"] == {"count": 1, "total": 3, "rate": 1 / 3}
    assert fields["source_text"] == fields["window"]
    assert fields["chosen"] == fields["translation"] == {"count": 0, "total": 1, "rate": 0}
    assert [r["index"] for r in result["items"][0]["cues"]["changes"]] == [1, 3]


def test_all_statuses_missing_ids_duplicates_and_conflicts(tmp_path):
    x = np.ones(150, dtype="float32") * 0.3
    first = [
        row(tmp_path, "a", str(i), x, status=status)
        for i, status in enumerate(["complete", "partial", "review", "no_speech", "failed"])
    ]
    second = [row(tmp_path, "b", str(i), x) for i in [0, 1, 3, 4, 5]]
    second.append(copy.deepcopy(second[1]))
    second[2]["input_sha256"] = "b" * 64
    first[4].update(output=None, reasons=["缺少|候选\n下一行"])
    result = compare_runs(
        report(tmp_path, "a", first),
        report(tmp_path, "b", second, fingerprint="other", config={"target": "ja"}),
        tmp_path / "audit",
    )
    assert result["summary"]["union_ids"] == 6
    assert result["runs"]["a"]["status_counts"] == {
        "complete": 1,
        "review": 1,
        "no_speech": 1,
        "partial": 1,
        "failed": 1,
    }
    assert result["runs"]["a"]["engineering_complete"]["rate"] == 1 / 6
    assert result["runs"]["b"]["duplicates"] == ["1"]
    assert result["runs"]["a"]["missing_ids"] == ["5"]
    assert result["runs"]["b"]["missing_ids"] == ["2"]
    assert result["summary"]["same_input_pairs"] == 2
    assert result["summary"]["verified_audio_pairs"] == 1
    assert not result["summary"]["comparable_runs"]
    assert len(result["items"][1]["b"]) == 2 and not result["items"][1]["audio"]
    assert not result["items"][3]["same_input"]
    assert "输入哈希" in "".join(result["items"][3]["issues"])
    md = (tmp_path / "audit/comparison.md").read_text(encoding="utf8")
    for text in ("流程指纹", "配置不同", "集合不同", "重复编号", "缺少\\|候选 下一行"):
        assert text in md


@pytest.mark.parametrize(
    "failure", ["pcm", "file", "missing", "unreadable", "path", "null", "passthrough"]
)
def test_false_completions(tmp_path, failure):
    x = np.zeros(180, dtype="float32")
    a = row(tmp_path, "a", "clip", x)
    b = row(tmp_path, "b", "clip", x)
    path = tmp_path / "b" / b["output"]
    if failure == "pcm":
        b["pcm_sha256"] = "invalid"
    elif failure == "file":
        b["output_sha256"] = "invalid"
    elif failure == "missing":
        path.unlink()
    elif failure == "unreadable":
        path.write_bytes(b"bad")
    elif failure == "path":
        b["output"] = "../a/clips/clip.wav"
    elif failure == "null":
        b["output"] = None
    else:
        b["input_sha256"] = sha(path)
    result = compare_runs(
        report(tmp_path, "a", [a]), report(tmp_path, "b", [b]), tmp_path / "check"
    )
    assert result["items"][0]["issues"]
    assert result["runs"]["b"]["reported_complete"]["rate"] == 1
    assert result["runs"]["b"]["engineering_complete"]["rate"] == 0
    assert result["summary"]["verified_audio_pairs"] == 0
    assert not result["summary"]["all_outputs_verified"]
    assert not result["summary"]["comparable_runs"]


@pytest.mark.parametrize(
    "rate,channels,frames", [(16000, 2, 128), (48000, 1, 128), (48000, 2, 125)]
)
def test_different_layout_never_trims_or_resamples(tmp_path, rate, channels, frames):
    first = row(tmp_path, "a", "x", np.zeros((128, 2)))
    second = row(tmp_path, "b", "x", np.zeros((frames, channels)), rate=rate)
    result = compare_runs(
        report(tmp_path, "a", [first]), report(tmp_path, "b", [second]), tmp_path / "check"
    )
    assert not result["items"][0]["audio"]["aligned"]
    assert result["summary"]["max_abs_diff"] is None
    assert result["summary"]["agreement"]["pcm_bytes_equal"]["total"] == 0


def test_empty_and_conflicting_paths(tmp_path):
    a = report(tmp_path, "a", [])
    b = report(tmp_path, "b", [], seconds=None)
    out = tmp_path / "check"
    result = compare_runs(a, b, out)
    assert result["runs"]["a"]["engineering_complete"]["rate"] is None
    assert not result["summary"]["comparable_runs"]
    with pytest.raises(ValueError, match="overwrite"):
        compare_runs(write(out / "comparison.json", {"items": []}), b, out)
    with pytest.raises(ValueError, match="Missing item id"):
        compare_runs(report(tmp_path, "a", [{}]), b, out)


def test_reused_output_is_not_independent(tmp_path):
    item = row(tmp_path, "first", "one", np.zeros(64))
    first = report(tmp_path, "first", [item])
    second = write(first.parent / "copy.json", json.loads(first.read_text("utf8")))
    result = compare_runs(first, second, tmp_path / "check")
    assert result["items"][0]["shared_output"]
    assert not result["summary"]["comparable_runs"]
    assert result["summary"]["verified_audio_pairs"] == 0


def test_signed_zero_distinguishes_byte_identity_from_rms(tmp_path):
    first = row(tmp_path, "first", "one", np.zeros(64, dtype="float32"))
    second = row(tmp_path, "second", "one", -np.zeros(64, dtype="float32"))
    result = compare_runs(
        report(tmp_path, "first", [first]), report(tmp_path, "second", [second]), tmp_path / "check"
    )
    metrics = result["items"][0]["audio"]
    assert metrics["difference_silent"] and metrics["max_abs_diff"] == 0
    assert not metrics["pcm_bytes_equal"] and metrics["differing_pcm_bytes"] == 64
