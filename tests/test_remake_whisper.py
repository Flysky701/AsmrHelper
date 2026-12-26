"""Synthetic transcripts and waveforms. No weights, GPUs or network needed."""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pytest

from src.asmr_remake import whisper

_TASK = {"source": "source.wav", "guide": "guide.wav", "language": "en"}
_TORCH = SimpleNamespace(cuda=SimpleNamespace(is_available=lambda: True))


def _tone():
    t = np.arange(48000) / 48000
    return np.column_stack([0.05 * np.sin(220 * 2 * np.pi * t), np.zeros_like(t)]).astype("f")


def _segment(text=" Hi", start=0.25, end=0.75, confidence=0.9, log=-0.25, prob=0.01):
    word = SimpleNamespace(word=text, start=start, end=end, probability=confidence)
    return SimpleNamespace(
        text=text, start=start, end=end, avg_logprob=log, no_speech_prob=prob, words=[word]
    )


class _Model:
    def __init__(self, segments):
        self.segments = segments
        self.calls = []

    def transcribe(self, signal, **kwargs):
        self.calls.append((signal, kwargs))
        info = SimpleNamespace(language=kwargs["language"] or "it", language_probability=0.91)
        return iter(self.segments), info


@pytest.fixture
def model(monkeypatch):
    fake = _Model([_segment()])
    monkeypatch.setattr(whisper, "_load", lambda device, threads: fake)
    monkeypatch.setattr(whisper, "_windows_dll_path", lambda torch: object())
    monkeypatch.setattr(whisper, "sound", lambda path: _tone())
    monkeypatch.setattr(whisper, "_vad", lambda signal: [])
    return fake


def test_matches_verbatim_parameters_and_keeps_original_input(model):
    call = whisper.recognizer(_TORCH, "cuda", {})
    result = call({**_TASK, "key": "x", "seed": 300})
    data, options = model.calls[0]
    np.testing.assert_array_equal(data, whisper.asr_audio(whisper.link(_tone()), False))
    assert options == {
        "language": "en",
        "beam_size": 5,
        "word_timestamps": True,
        "temperature": 0.0,
        "vad_filter": False,
        "condition_on_previous_text": False,
        "hallucination_silence_threshold": 1.4,
    }
    assert result["language"] == "en" and result["language_forced"]
    assert result["language_probability"] is None
    assert result["device"] == "cuda" and result["fallback"] is None
    assert result["compute_type"] == "float16"
    assert result["status"] == "ok" and result["text"] == "Hi"
    assert result["words"][0]["text"] == " Hi"
    assert result["parts"][0]["word_start"] == 0 and result["parts"][0]["word_end"] == 1
    assert result["vad"] == result["source_vad"] == []
    assert result["gaps"] == [
        {"start": 0.0, "end": 0.25, "status": "no_vad"},
        {"start": 0.75, "end": 1.0, "status": "no_vad"},
    ]
    json.dumps(result, allow_nan=False)


def test_language_detection_and_segment_spacing(model):
    model.segments = [_segment(" Ciao", end=0.5), _segment(" a tutti!", start=0.5)]
    result = whisper.recognizer(_TORCH, "cpu", {})({**_TASK, "language": "auto"})
    assert result["language"] == "it" and result["language_probability"] == pytest.approx(0.91)
    assert not result["language_forced"] and model.calls[0][1]["language"] is None
    assert result["text"] == "Ciao a tutti!"
    assert len(result["parts"]) == 2


@pytest.mark.parametrize(
    "edits", [{"confidence": 0.01}, {"log": -2.1}, {"prob": 0.98}, {"log": float("nan")}]
)
def test_low_confidence_evidence_stays_in_result(model, edits):
    model.segments = [_segment(" 囁き", **edits)]
    output = whisper.recognizer(_TORCH, "cpu", {})({**_TASK, "language": "ja"})
    assert output["status"] == "low_confidence" and output["text"] == "囁き"
    assert len(output["words"]) == len(output["parts"]) == 1
    assert output["words"][0]["low_confidence"] or output["parts"][0]["low_confidence"]
    assert output["words"][0]["confidence"] == edits.get("confidence", 0.9)
    json.dumps(output, allow_nan=False)


def test_silence_keeps_entire_gap_without_hallucinating(model, monkeypatch):
    monkeypatch.setattr(whisper, "sound", lambda path: np.zeros((48000, 2), dtype="f"))
    output = whisper.recognizer(_TORCH, "cpu", {})({**_TASK, "language": "auto"})
    assert not model.calls and output["status"] == "silence"
    assert output["text"] == "" and output["words"] == output["parts"] == []
    assert output["gaps"] == [{"start": 0.0, "end": 1.0, "status": "silence"}]
    assert output["language"] == "und"


def test_missing_guide_speech_annotates_source_instead_of_claiming_silence(model, monkeypatch):
    source = _tone()
    monkeypatch.setattr(
        whisper, "sound", lambda path: source if path.name == "source.wav" else source * 0
    )
    monkeypatch.setattr(whisper, "_vad", lambda x: [{"start": 0.2, "end": 0.8}] if x.any() else [])
    result = whisper.recognizer(_TORCH, "cpu", {})(_TASK)
    assert not model.calls and result["status"] == "unrecognized"
    assert not result["vad"] and result["source_vad"]
    assert result["gaps"][1] == {"start": 0.2, "end": 0.8, "status": "unrecognized"}


def test_vad_failure_surfaces_without_discarding_whisper(model, monkeypatch):
    def failure(signal):
        raise RuntimeError("test VAD unavailable")

    monkeypatch.setattr(whisper, "_vad", failure)
    result = whisper.recognizer(_TORCH, "cpu", {})(_TASK)
    assert "VAD unavailable" in result["vad_errors"]["guide"]
    assert result["text"] == "Hi" and result["gaps"][0]["status"] == "vad_unavailable"


def test_missing_transcript_and_missing_alignment_are_separate(model):
    call = whisper.recognizer(_TORCH, "cpu", {})
    model.segments = []
    result = call(_TASK)
    assert result["status"] == "unrecognized" and result["gaps"][0]["status"] == "no_vad"
    segment = _segment()
    segment.words = None
    model.segments = [segment]
    result = call(_TASK)
    assert result["text"] == "Hi" and result["words"] == []
    assert len(result["parts"]) == 1 and len(result["gaps"]) == 2


def test_overlapping_regions_split_only_unrecognized_intervals():
    gaps = whisper._gaps(
        [{"start": 0.3, "end": 0.6}, {"start": 0.5, "end": 0.7}],
        [{"start": 0.2, "end": 0.8}, {"start": 0.4, "end": 1.3}],
        1.0,
        False,
    )
    assert gaps == [
        {"start": 0.0, "end": 0.2, "status": "no_vad"},
        {"start": 0.2, "end": 0.3, "status": "unrecognized"},
        {"start": 0.7, "end": 1.0, "status": "unrecognized"},
    ]


def test_out_of_sync_input_rejected_before_inference(model, monkeypatch):
    monkeypatch.setattr(
        whisper, "sound", lambda p: _tone()[:24000] if p.name == "guide.wav" else _tone()
    )
    with pytest.raises(ValueError, match="timeline"):
        whisper.recognizer(_TORCH, "cpu", {})(_TASK)
    assert not model.calls


def test_missing_cuda_falls_back_if_enabled(model):
    torch = SimpleNamespace(cuda=SimpleNamespace(is_available=lambda: False))
    result = whisper.recognizer(torch, "cuda", {})(_TASK)
    assert result["device"] == "cpu" and "CUDA unavailable" in result["fallback"]
    assert result["compute_type"] == "int8"
    with pytest.raises(RuntimeError, match="CUDA unavailable"):
        whisper.recognizer(torch, "cuda", {"whisper_cpu_fallback": False})


def test_lazy_cuda_failure_retries_entire_take_and_keeps_cpu(model, monkeypatch):
    def partial():
        yield _segment("partial")
        raise RuntimeError("cuBLAS failed during decoding")

    gpu = _Model(partial())
    loads = []

    def load(device, threads):
        loads.append((device, threads))
        return gpu if device == "cuda" else model

    monkeypatch.setattr(whisper, "_load", load)
    call = whisper.recognizer(_TORCH, "cuda", {"whisper_cpu_threads": 2})
    first = call(_TASK)
    second = call(_TASK)
    assert first["text"] == second["text"] == "Hi"
    assert first["device"] == second["device"] == "cpu" and "cuBLAS" in first["fallback"]
    assert loads == [("cuda", 2), ("cpu", 2)]
    assert len(model.calls) == 2 and len(gpu.calls) == 1


def test_unrelated_model_error_never_retries_on_cpu(model, monkeypatch):
    def bad(device, threads):
        raise ValueError("invalid token vocabulary")

    monkeypatch.setattr(whisper, "_load", bad)
    with pytest.raises(ValueError, match="token vocabulary"):
        whisper.recognizer(_TORCH, "cuda", {})


@pytest.mark.parametrize(
    "options",
    [{"whisper_cpu_fallback": "false"}, {"whisper_cpu_threads": 0}, {"whisper_cpu_threads": True}],
)
def test_invalid_config(options):
    with pytest.raises(ValueError):
        whisper.recognizer(_TORCH, "cpu", options)


def test_missing_local_tokenizer_stops_before_download(monkeypatch):
    monkeypatch.setattr(whisper, "_MODEL", Path("missing-local-whisper-model"))
    with pytest.raises(FileNotFoundError):
        whisper.recognizer(_TORCH, "cpu", {})
