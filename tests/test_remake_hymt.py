import hashlib
import json
from pathlib import Path

import pytest

from scripts import install_hymt
from src.asmr_remake import hymt


def _task(count):
    return dict(
        source_lang="ja",
        target="zh",
        entries=[
            dict(key=f"key-{i}", text=f"source{i}", speech_s=0.25 if i == 0 else 2.0)
            for i in range(count)
        ],
    )


def test_pinned_offline_copy_and_corruption_handling(tmp_path, monkeypatch):
    data = b"stand-in for a local model file"
    source = tmp_path / "source"
    destination = tmp_path / "models"
    source.mkdir()
    filename = "weights.dat"
    monkeypatch.setattr(
        install_hymt, "FILES", {filename: (len(data), hashlib.sha256(data).hexdigest())}
    )
    with pytest.raises(FileNotFoundError):
        install_hymt.install(destination)
    (source / filename).write_bytes(b"wrong")
    with pytest.raises(ValueError, match="offline source"):
        install_hymt.install(destination, source=source)
    (source / filename).write_bytes(data)
    install_hymt.install(destination, source=source)
    assert (destination / filename).read_bytes() == data
    install_hymt.install(destination)
    (destination / filename).write_bytes(b"do not replace")
    with pytest.raises(ValueError):
        install_hymt.install(destination, source=source)
    assert (destination / filename).read_bytes() == b"do not replace"
    with pytest.raises(ValueError):
        install_hymt.install(destination, source=source, download=True)


def test_installer_pins_only_flat_model_assets():
    assert install_hymt.MODEL == hymt.MODEL and install_hymt.REVISION == hymt.REVISION
    assert {
        "model.safetensors",
        "tokenizer.json",
        "chat_template.jinja",
        "LICENSE.txt",
    } <= install_hymt.FILES.keys()
    for name, (size, digest) in install_hymt.FILES.items():
        assert Path(name).name == name and Path(name).suffix in {
            ".md",
            ".json",
            ".jinja",
            ".txt",
            ".safetensors",
        }
        assert size > 0 and len(digest) == 64 and len(bytes.fromhex(digest)) == 32


def test_decode_only_numbered_ordered_corresponding_rows():
    assert hymt._decode("[1] 甲\n[2] 乙", 2, "zh") == ["甲", "乙"]
    assert hymt._decode("1. 甲\n2、乙", 2, "zh") == ["甲", "乙"]
    assert hymt._decode("```text\n甲\n```", 1, "zh") == ["甲"]
    for bad in ("[2] 甲\n[1] 乙", "甲\n乙", "[1] 甲", "[1] 甲\n[2] い", "[1] 甲\n[1] 甲"):
        with pytest.raises(ValueError):
            hymt._decode(bad, 2, "zh")


def test_fewer_rows_retry_with_neighbours_preserves_original_ids():
    seen = []
    responses = iter(["[1] 甲", "甲", "乙"])

    def generate(prompt, count):
        seen.append((prompt, count))
        return next(responses)

    data = hymt._handler(generate)(_task(2))
    assert [r["key"] for r in data["lines"]] == ["key-0", "key-1"]
    assert [r["text"] for r in data["lines"]] == ["甲", "乙"]
    assert [n for _, n in seen] == [2, 1, 1]
    assert "source1" in seen[1][0] and "source0" in seen[2][0]
    assert data["attempts"][0]["reason"]
    json.dumps(data, allow_nan=False)


def test_compact_alternative_only_for_over_budget_lines():
    responses = iter(["[1] 甲乙丙\n[2] 乙丙", "[1] 甲\n[2] 乙"])
    result = hymt._handler(lambda *_: next(responses), compact=True)(_task(2))
    first, second = result["lines"]
    assert first["text"] == "甲乙丙" and first["short"] == "甲" and first["short_units"] == 1
    assert second["text"] == second["short"] == "乙丙"
    assert result["attempts"][1]["mode"] == "compact"


def test_does_not_invent_missing_translations():
    engine = hymt._handler(lambda *_: "")
    assert engine(_task(0)) == {"lines": [], "attempts": []}
    record = engine(_task(1))["lines"][0]
    assert record["intent"] == "unclear" and record["text"] == record["short"] == ""
    task = _task(1)
    task["entries"][0]["text"] = "..."
    record = engine(task)["lines"][0]
    assert record["intent"] == "sound" and record["units"] == 0
    with pytest.raises(ValueError):
        engine(dict(task, target="unsupported"))


def test_batch_boundaries_keep_context_without_exposing_keys():
    seen = []

    def generate(prompt, count):
        seen.append(prompt)
        return "\n".join(f"[{i}] 甲" for i in range(1, count + 1)) if count > 1 else "乙"

    out = hymt._handler(generate)(_task(11))
    assert len(out["lines"]) == 11 and len(seen) == 2
    assert "source10" in seen[0] and "source9" in seen[1]
    assert "key-" not in seen[0]
