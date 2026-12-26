import json
from contextlib import nullcontext
from types import SimpleNamespace

import numpy as np
import pytest
import soundfile as sf

from src.asmr_eval.tagging import MAX_SAMPLES, SAMPLE_RATE, VoiceTagger, evaluate, parse_tags


class _Stub:
    def __init__(self, *responses):
        self.responses = iter(responses)
        self.received = []

    def infer(self, pcm):
        self.received.append(pcm.copy())
        current = next(self.responses)
        if isinstance(current, Exception):
            raise current
        text, tokens = current
        return {**parse_tags(text), "tokens": tokens}


def _sample(tmp_path, samples=None, sr=SAMPLE_RATE):
    if samples is None:
        samples = np.array([-0.004, 0.005, 0.0001], dtype="float32")
    path = tmp_path / "audio.wav"
    sf.write(path, samples, sr, subtype="FLOAT")
    return {"id": "item-1", "kind": "mix", "ref_id": "original-1", "path": str(path)}


def test_raw_tag_order_and_categories():
    raw = " gentle, breathy voice, ASMR style, whispered, very quiet, gentle, rising intonation,  "
    result = parse_tags(raw)
    assert result["raw"] == raw
    assert result["tags"] == [
        "gentle",
        "breathy voice",
        "ASMR style",
        "whispered",
        "very quiet",
        "gentle",
        "rising intonation",
    ]
    assert result["attributes"]["whisper"] == ["ASMR style", "whispered"]
    assert result["attributes"]["phonation"] == ["breathy voice"]
    assert result["attributes"]["airflow"] == ["breathy voice"]
    assert result["attributes"]["loudness"] == ["whispered", "very quiet"]
    assert result["attributes"]["intonation"] == ["rising intonation"]
    assert result["attributes"]["naturalness"] == []
    assert parse_tags(",,, ")["tags"] == []


def test_evaluate_preserves_amplitude_and_recomputes(tmp_path):
    samples = np.array([0.005, -0.003, 0.0, 0.001], dtype="float32")
    stub = _Stub(*[("normal speaking", [1, 2])] * 2)
    result = evaluate([_sample(tmp_path, samples)], stub)
    assert len(stub.received) == 2
    for heard in stub.received:
        np.testing.assert_array_equal(heard, samples)
    row = result["items"][0]
    assert row["ref_id"] == "original-1" and row["kind"] == "mix"
    assert row["silent"] is False
    assert row["duration_s"] == 4 / SAMPLE_RATE
    assert row["repeat_exact"] and result["n_repeat_exact"] == 1
    assert result["n_errors"] == 0
    json.dumps(result, allow_nan=False)


@pytest.mark.parametrize("second", [("quiet", [3]), ("loud", [1])])
def test_different_repeats_remain_visible(tmp_path, second):
    result = evaluate([_sample(tmp_path)], _Stub(("quiet", [1]), second))
    row = result["items"][0]
    assert not row["repeat_exact"] and result["n_repeat_exact"] == 0
    assert (row["raw"], row["tokens"]) == ("quiet", [1])
    assert row["repeat_runs"][0]["raw"] == second[0]
    assert row["repeat_runs"][0]["tokens"] == second[1]


@pytest.mark.parametrize(
    "samples, sr",
    [
        (np.zeros(0), SAMPLE_RATE),
        (np.zeros(MAX_SAMPLES + 1), SAMPLE_RATE),
        (np.zeros((30, 2)), SAMPLE_RATE),
        (np.array([np.nan]), SAMPLE_RATE),
        (np.zeros(20), 48000),
    ],
)
def test_invalid_windows_are_not_silently_changed(tmp_path, samples, sr):
    stub = _Stub()
    result = evaluate([_sample(tmp_path, samples, sr)], stub)
    assert not stub.received
    row = result["items"][0]
    assert "error" in row and not row["raw"] and not row["tags"]


def test_30s_and_single_pass(tmp_path):
    result = evaluate(
        [_sample(tmp_path, np.zeros(MAX_SAMPLES))], _Stub(("unsupported tag", [42])), repeats=1
    )
    row = result["items"][0]
    assert row["tags"] == ["unsupported tag"]
    assert row["silent"] is True
    assert row["duration_s"] == 30
    assert "repeat_exact" not in row and "repeat_runs" not in row


def test_failing_row_does_not_hide_other_results(tmp_path):
    first = _sample(tmp_path)
    second = dict(first, id="item-2")
    stub = _Stub(("quiet", [5]), RuntimeError("decoder"), ("new", [2]), ("new", [2]))
    result = evaluate([first, second], stub)
    bad, good = result["items"]
    assert bad["raw"] == "quiet" and "decoder" in bad["error"]
    assert result["n_errors"] == 1
    assert good["raw"] == "new" and good["repeat_exact"]


def test_duplicate_ids_bad_repeat_count_and_absent_tags(tmp_path):
    first = _sample(tmp_path)
    stub = _Stub((",, ", []))
    with pytest.raises(ValueError, match="Duplicate"):
        evaluate([first, first], stub)
    with pytest.raises(ValueError, match="positive"):
        evaluate([first], stub, repeats=0)
    result = evaluate([first], stub)
    assert result["items"][0]["raw"] == ",, "
    assert result["n_errors"] == 1


@pytest.mark.parametrize("pcm", [np.zeros((120, 2)), np.ones(MAX_SAMPLES + 1), np.array([np.inf])])
def test_direct_api_rejects_invalid_inputs_before_model(pcm):
    with pytest.raises(ValueError):
        VoiceTagger.infer(SimpleNamespace(), pcm)


def test_inference_keeps_whisper_decoding_settings_and_raw_text():
    pcm = np.zeros(SAMPLE_RATE, dtype=np.float32)
    features = SimpleNamespace(to=lambda **kwargs: (kwargs["device"], kwargs["dtype"]))
    mask = SimpleNamespace(to=lambda **kwargs: kwargs["device"])
    generated = np.array([[1, 2, 3]], dtype=int)
    raw = " breathy, quiet  "

    class Processor:
        def __call__(self, waveform, *, sampling_rate, return_tensors, return_attention_mask):
            assert waveform is pcm
            assert sampling_rate == 16000 and return_tensors == "pt"
            assert return_attention_mask
            return SimpleNamespace(input_features=features, attention_mask=mask)

        def batch_decode(self, output, *, skip_special_tokens):
            assert output is generated and skip_special_tokens
            return [raw]

    def generate(inputs, *, attention_mask, max_new_tokens, do_sample):
        assert inputs == ("cpu", "float32")
        assert attention_mask == "cpu"
        assert max_new_tokens == 256 and do_sample is False
        return SimpleNamespace(cpu=lambda: generated)

    stub = SimpleNamespace(
        device="cpu",
        dtype="float32",
        _torch=SimpleNamespace(inference_mode=nullcontext),
        processor=Processor(),
        model=SimpleNamespace(generate=generate),
    )
    result = VoiceTagger.infer(stub, pcm)
    assert result["raw"] == raw and result["tags"] == ["breathy", "quiet"]
    assert result["tokens"] == [1, 2, 3]
    json.dumps(result, allow_nan=False)
