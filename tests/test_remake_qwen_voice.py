"""Synthetic prompt fixtures exercise all Qwen routes without loading a GPU."""

from contextlib import nullcontext
from dataclasses import dataclass
import json
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pytest
import soundfile as sf

from src.asmr_remake import qwen_voice as q


@dataclass
class FakePrompt:
    ref_code: str | None
    ref_spk_embedding: str
    ref_text: str | None
    x_vector_only_mode: bool


class FakeTTS:
    def __init__(self):
        self.created = []
        self.generated = []
        self.wave = np.sin(np.arange(6000) * 0.05).astype("f") * 0.12

    def create_voice_clone_prompt(self, ref_audio, ref_text, x_vector_only_mode):
        audio, rate = ref_audio
        assert audio.ndim == 1 and rate == 24000 and np.isfinite(audio).all()
        assert x_vector_only_mode == (ref_text is None)
        item = FakePrompt(
            None if x_vector_only_mode else "codes", q.pcm_sha(audio), ref_text, x_vector_only_mode
        )
        self.created.append(item)
        return [item]

    def generate_voice_clone(self, **kwargs):
        self.generated.append(kwargs)
        return [self.wave], 24000


@pytest.fixture
def voice(tmp_path, monkeypatch):
    model = FakeTTS()
    seeds = []
    torch = SimpleNamespace(inference_mode=nullcontext, manual_seed=seeds.append)
    monkeypatch.setattr(q, "_load", lambda *args: (model, "float32"))
    ref = tmp_path / "speaker.wav"
    src = tmp_path / "source.wav"
    t = np.arange(12000) / 48000
    sf.write(ref, 0.12 * np.sin(2 * np.pi * 320 * t), 48000, subtype="FLOAT")
    sf.write(
        src,
        np.column_stack([0.1 * np.sin(2 * np.pi * 230 * t), 0.02 * np.cos(2 * np.pi * 230 * t)]),
        48000,
        subtype="FLOAT",
    )
    task = {
        "key": "fake",
        "text": "你好",
        "target": "zh",
        "prompt_audio": str(src),
        "prompt_text": "こんにちは。",
        "reference": str(ref),
        "output": str(tmp_path / "test.wav"),
        "speech_s": 0.3,
        "seed": 325,
    }
    return model, torch, seeds, task


@pytest.mark.parametrize("mode", ["icl", "reference_icl", "xvector"])
def test_prompt_modes_and_output(voice, mode):
    model, torch, seeds, task = voice
    call = q.synthesizer(torch, "cpu", {"qwen_mode": mode})
    first = call(task)
    again = call(task)
    assert first == again and seeds == [325, 325]
    assert len(model.created) == (2 if mode == "reference_icl" else 1)
    args = model.generated[0]
    prompt = args["voice_clone_prompt"][0]
    assert args["language"] == "Chinese" and args["text"] == "你好。"
    assert prompt.ref_text == (None if mode == "xvector" else task["prompt_text"])
    assert prompt.ref_code == (None if mode == "xvector" else "codes")
    assert prompt.ref_spk_embedding == first["speaker_pcm_sha256"]
    if mode == "reference_icl":
        assert model.created[0].ref_spk_embedding != prompt.ref_spk_embedding
        assert model.created[0].ref_code == prompt.ref_code
    assert first["strategy"] == mode and first["seconds"] == 0.25
    assert not first["likely_truncated"]
    assert first["quality"]["overload_samples"] == 0
    assert first["quality"]["sample_peak"] > 0
    saved = sf.info(task["output"])
    assert (saved.channels, saved.samplerate, saved.subtype, saved.frames) == (
        1,
        48000,
        "FLOAT",
        12000,
    )
    wav, _ = sf.read(task["output"], dtype="float32")
    assert q.pcm_sha(wav) == first["pcm_sha256"]
    json.dumps(first, allow_nan=False)


def test_cached_prompt_tracks_content_and_source_text(voice):
    model, torch, _, task = voice
    call = q.synthesizer(torch, "cpu", {})
    original = call(task)
    call({**task, "prompt_text": "こんばんは。"})
    assert len(model.created) == 2
    sf.write(task["prompt_audio"], np.sin(np.arange(6000) * 0.03) * 0.1, 24000)
    later = call(task)
    assert len(model.created) == 3
    assert original["prompt_pcm_sha256"] != later["prompt_pcm_sha256"]


@pytest.mark.parametrize(
    "override",
    [
        {"target": "xx"},
        {"prompt_text": " "},
        {"speech_s": 0.0},
        {"speech_s": float("nan")},
        {"text": "<speech>"},
    ],
)
def test_invalid_inputs_are_not_silently_replaced(voice, override):
    model, torch, _, task = voice
    with pytest.raises(ValueError):
        q.synthesizer(torch, "cpu", {})({**task, **override})
    assert not model.generated
    assert not Path(task["output"]).exists()


@pytest.mark.parametrize(
    "bad", [np.zeros(6000), np.full(6000, np.nan), np.ones(120), np.ones((1400, 2))]
)
def test_invalid_generations_are_not_saved(voice, bad):
    model, torch, _, task = voice
    model.wave = bad
    with pytest.raises(ValueError, match="Unusable"):
        q.synthesizer(torch, "cpu", {})(task)
    assert not Path(task["output"]).exists()


def test_protected_prompt_files_and_invalid_mode(voice):
    model, torch, _, task = voice
    with pytest.raises(ValueError, match="qwen_mode"):
        q.synthesizer(torch, "cpu", {"qwen_mode": "instruct"})
    with pytest.raises(ValueError, match="overwrite"):
        q.synthesizer(torch, "cpu", {})({**task, "output": task["reference"]})
    assert not model.generated
