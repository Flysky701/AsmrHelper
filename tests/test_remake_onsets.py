"""Exercise the whole onset worker with a deterministic word-boundary provider."""

import json
from types import SimpleNamespace

import numpy as np
import pytest

from src.asmr_remake import onsets
from src.asmr_remake.common import SR, save_audio, sha
from src.asmr_remake.fit import trim_synthetic_padding
from src.asmr_remake.lead_in import assess_lead_in


@pytest.fixture
def scene(tmp_path):
    # An intake at 50–300 ms, then a word starting at 500 ms after placement.
    dry = np.zeros(round(0.9 * SR), dtype="f")
    rng = np.random.default_rng(13)
    noise = np.convolve(rng.standard_normal(SR // 4), np.ones(7) / np.sqrt(7), "same")
    dry[: len(noise)] = 0.025 * noise
    word = np.arange(len(dry) // 2) / SR
    dry[len(word) :] = 0.11 * np.sin(2 * np.pi * 240 * word)
    guide, path = tmp_path / "guide.wav", tmp_path / "take.wav"
    save_audio(path, dry)
    save_audio(guide, np.tile(np.column_stack((dry, dry / 2)), (2, 1)))
    _, meta = trim_synthetic_padding(dry, SR, SR, detect_padding=True)
    take = dict(
        id="voice",
        text="轻",
        accepted=True,
        path=str(path),
        file_sha256=sha(path),
        trim=meta,
        cadence=dict(offset=SR // 20),
    )
    cue = dict(
        key="q",
        status="speech",
        start=0.25,
        end=1.25,
        source_text="old",
        line={"source": "soft"},
        candidates=[take, dict(accepted=False)],
    )
    clip = dict(
        id="c",
        guide=str(guide),
        language="en",
        cues=[cue, dict(status="protected")],
        seconds=0.2,
        failures={},
        reasons=[],
    )
    return clip, take, dry


class Alignment:
    """The two padded variants must reach the aligner at the same 16 kHz scale."""

    def __init__(self, *, fault=None, drift=0.02, source=0.07):
        self.fault, self.drift, self.source = fault, drift, source
        self.batch_sizes = []

    def align(self, *, audio, text, language):
        self.batch_sizes.append(len(audio))
        result = []
        for (samples, sr), word, lang in zip(audio, text, language, strict=True):
            assert sr == 16000
            pad = len(samples) - sr - 3840
            assert pad in (2880, 5760)
            assert not samples[:pad].any() and not samples[-3840:].any()
            assert np.max(np.abs(samples)) == pytest.approx(0.8)
            source = word == "soft"
            assert lang == ("English" if source else "Chinese")
            if pad == 5760 and word == self.fault:
                raise RuntimeError("one padded view failed")
            if pad == 5760 and self.fault == "count" and not source:
                return []
            offset = pad / sr + (self.drift if pad == 5760 else 0.0)
            item = SimpleNamespace(
                text=word,
                start_time=offset + (self.source if source else 0.5),
                end_time=0.9 + offset,
            )
            result.append(SimpleNamespace(items=[item]))
        return result


def task_for(clip):
    (task,) = onsets.plan([clip], "zh")
    return task


@pytest.mark.parametrize(
    ("start", "drift", "flag", "reason"),
    [
        (0.07, 0.02, True, "check_new_voice"),
        (0.48, 0.02, False, "similar_source_onset"),
        (0.07, 0.11, None, "uncertain_alignment"),
    ],
)
def test_padded_views_are_compared_on_the_original_window_clock(scene, start, drift, flag, reason):
    clip, take, dry = scene
    task = task_for(clip)
    (window,) = task["cues"]
    assert (window["start_frame"], window["end_frame"]) == (12000, 60000)
    assert window["source"] == "soft" and [r["id"] for r in window["candidates"]] == ["voice"]
    fitted = onsets.fitted_audio(take, SR)
    np.testing.assert_array_equal(fitted, np.pad(dry, SR // 20))
    model = Alignment(source=start, drift=drift)
    info = onsets._measure(model, task, assess_lead_in)["measurements"]["voice"]
    assert model.batch_sizes == [4]
    assert info["flag"] is flag and info["reason"] == reason
    assert [v[0]["start"] for v in info["source_views"]] == pytest.approx([start, start + drift])
    assert [v[0]["start"] for v in info["target_views"]] == pytest.approx([0.50, 0.50 + drift])
    assert info["delayed_s"] == pytest.approx(0.50 - start - drift)
    json.dumps(info, allow_nan=False)


@pytest.mark.parametrize("fault", ["soft", "轻", "count"])
def test_one_missing_alignment_is_unknown_and_retry_is_isolated(scene, fault):
    clip, _, _ = scene
    task = task_for(clip)
    rows = task["cues"][0]["candidates"]
    rows.append(dict(rows[0], id="other", text="慢"))
    model = Alignment(fault=fault)
    info = onsets._measure(model, task, assess_lead_in)["measurements"]
    assert model.batch_sizes[0] == 4 and 1 in model.batch_sizes
    assert info["voice"]["flag"] is None and info["voice"]["reason"] == "aligner_failed"
    assert info["voice"]["error"]
    assert info["other"]["flag"] is (None if fault in ("soft", "count") else True)


def test_checksum_trim_and_both_placement_edges_are_enforced(scene):
    clip, take, _ = scene
    with pytest.raises(ValueError, match="Dry audio changed"):
        onsets.fitted_audio(dict(take, file_sha256="wrong"), SR)
    with pytest.raises(ValueError, match="Different padding"):
        onsets.fitted_audio(dict(take, trim={}), SR)
    for offset in (-1, SR // 10 + 1):
        with pytest.raises(ValueError, match="outside edit window"):
            onsets.fitted_audio(dict(take, cadence={"offset": offset}), SR)
    task = task_for(clip)
    with pytest.raises(ValueError, match="Source guide changed"):
        onsets._measure(Alignment(), dict(task, guide_sha256="wrong"), assess_lead_in)
    task["cues"][0]["start_frame"] = -1
    with pytest.raises(ValueError, match="out of range"):
        onsets._measure(Alignment(), task, assess_lead_in)


def test_fit_and_analysis_errors_stay_distinct_and_keep_available_evidence(scene):
    clip, _, _ = scene
    task = task_for(clip)
    rows = task["cues"][0]["candidates"]
    rows.append(dict(rows[0], id="damaged", file_sha256="wrong"))

    def failing_assessor(*args, **kwargs):
        raise ValueError("undefined onset")

    info = onsets._measure(Alignment(), task, failing_assessor)["measurements"]
    assert info["damaged"]["reason"] == "fit_failed" and info["damaged"]["flag"] is None
    assert info["voice"]["reason"] == "analysis_failed" and info["voice"]["flag"] is None
    assert len(info["voice"]["target_views"]) == len(info["voice"]["source_views"]) == 2


def test_worker_failure_is_reported_without_a_clean_flag_or_touching_rejected_takes(scene):
    clip, take, _ = scene
    protected = dict(id="untouched", cues=[dict(status="protected")])

    def run(stage, name, tasks):
        assert stage == name == "onsets" and [t["key"] for t in tasks] == ["c"]
        return {"c": dict(status="failed", seconds=0.4, result={"error": "unavailable"})}

    onsets.attach([clip, protected], SimpleNamespace(config={"target": "zh"}, run=run))
    assert clip["seconds"] == pytest.approx(0.6)
    assert clip["failures"]["onsets"]["error"] == "unavailable"
    assert clip["reasons"] == ["onset_measurement_failed"]
    assert take["lead_in"] == dict(flag=None, reason="unavailable")
    assert "lead_in" not in clip["cues"][0]["candidates"][1]
