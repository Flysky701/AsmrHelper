import json
from types import SimpleNamespace

import numpy as np
import pytest
from scipy.special import expit

from src.asmr_eval.asmrvad import CHUNK, WhisperASMRVad, measure_window, speech_segments


def _model(*chunks):
    calls = []
    responses = iter(chunks)

    def extract(chunk, *, sampling_rate, return_tensors):
        assert chunk.shape == (CHUNK,)
        assert chunk.dtype == np.float32 and sampling_rate == 16000 and return_tensors == "np"
        calls.append(chunk)
        return SimpleNamespace(input_features=np.ones((1, 80, 3000), dtype=np.float32))

    def run(outputs, inputs):
        assert outputs == ["frame_logits"] and inputs["mel"].shape == (1, 80, 3000)
        return (next(responses),)

    model = WhisperASMRVad.__new__(WhisperASMRVad)
    model.extractor = extract
    model.session = SimpleNamespace(run=run)
    model.input_name = "mel"
    return model, calls


def test_logits_sigmoid_and_remove_whisper_padding():
    logits = np.full((1, 1500), -4.0, dtype=np.float32)
    logits[0, 50:90] = 4.0
    logits[0, 120:1300] = 8.0
    model, calls = _model(logits)
    pred = model.predict(np.ones(2 * 48000, dtype=np.float32), 48000)
    assert pred["duration_s"] == 2 and len(pred["frame_logits"]) == 100
    np.testing.assert_array_equal(pred["frame_logits"], logits[0, :100])
    np.testing.assert_allclose(pred["probabilities"], expit(logits[0, :100]))
    assert pred["segments"] == [(0.98, 1.82)]
    assert np.all(calls[0][32000:] == 0)


def test_no_chunk_boundary_break_and_preserve_last_partial_frame():
    first = np.full((1, 1500), -10.0)
    second = first.copy()
    first[:, -8:] = 3
    second[:, :11] = 3
    model, calls = _model(first, second)
    x = np.ones(CHUNK + 320 * 10 + 3, dtype=np.float32)
    pred = model.predict(x, 16000)
    assert len(calls) == 2 and len(pred["frame_logits"]) == 1511
    assert pred["segments"] == [(29.82, len(x) / 16000)]
    assert calls[1][3202] == 1 and calls[1][3203] == 0


def test_hysteresis_short_pause_and_filtering():
    p = np.zeros(120)
    p[3:14] = 1.0
    p[20:32] = 0.5
    p[45:51] = 0.7
    p[51:60] = 0.4
    p[65:72] = 0.8
    p[90:96] = 0.7
    assert speech_segments(p, 2.4) == [(0.38, 0.66), (0.88, 1.46)]
    assert speech_segments(np.zeros(200), 4) == []


def test_window_overlap_weights_partial_frames_and_never_scores_labels():
    p = np.array([0.0, 0.5, 1.0])
    row = measure_window(p, [(0.01, 0.035)], 0.015, 0.05)
    assert row["overlap_s"] == pytest.approx(0.020)
    assert row["coverage"] == pytest.approx(0.020 / 0.035)
    assert row["mean_probability"] == pytest.approx((0.02 * 0.5 + 0.01) / 0.035)
    assert row["threshold_s"] == pytest.approx(0.030)
    assert row["max_probability"] == 1
    json.dumps(row, allow_nan=False)


def test_nonexistent_speech_is_an_empty_interval_set():
    row = measure_window(np.zeros(50), [], 0, 1.0)
    assert row["overlaps"] == [] and row["coverage"] == 0
    assert speech_segments(np.ones(50), 0) == []


@pytest.mark.parametrize(
    "invalid", [np.empty(0), np.ones((8, 2)), np.array([np.inf]), np.array([1, 3])]
)
def test_invalid_pcm_before_inference(invalid):
    model, calls = _model()
    with pytest.raises(ValueError):
        model.predict(invalid, 16000)
    assert not calls


@pytest.mark.parametrize(
    "bad", [np.array([np.nan]), np.array([-1]), np.array([1.2]), np.zeros((30, 2))]
)
def test_invalid_probability_rejected(bad):
    with pytest.raises(ValueError):
        speech_segments(bad, 0.01)


def test_invalid_shapes_and_times():
    model, _ = _model(np.zeros(1500))
    with pytest.raises(ValueError, match="logits"):
        model.predict(np.ones(160), 16000)
    with pytest.raises(ValueError):
        measure_window(np.zeros(2), [], -0.1, 0.2)
    with pytest.raises(ValueError):
        speech_segments(np.ones(2), 0.5)
