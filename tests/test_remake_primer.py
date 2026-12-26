"""Regression tests for local, transcript-verified Mandarin conditioning."""

import copy
from types import SimpleNamespace

import numpy as np
import pytest
import soundfile as sf

from src.asmr_remake import conditioning, primer
from src.asmr_remake.common import SR, pcm_sha, save_audio, sha
from src.asmr_remake.fit import trim_synthetic_padding


def cue(root, key, side=5.0, speaker="speaker"):
    x = (-0.6 * np.cos(2 * np.pi * 210 * np.arange(SR) / SR)).astype("f")
    file = root / ("voice" + key + ".wav")
    save_audio(file, x)
    _, trim = trim_synthetic_padding(x, SR, SR)
    p = dict(
        active_s=1.0,
        active_ratio=1.0,
        duration_s=1.0,
        whisper_probability=0.1,
        voiced_ratio=0.8,
        pitch_confidence=0.7,
        f0_hz=210.0,
    )
    t = dict(
        text="谢谢",
        strategy="plain",
        prosody=p,
        accepted=True,
        cer=0,
        trim=trim,
        reasons=[],
        path=str(file),
        file_sha256=sha(file),
        id="take-" + key,
        prosody_distance=0.26,
    )
    return dict(
        key=key,
        status="speech",
        speaker_id=speaker,
        source_text="Thanks",
        prosody=p,
        line={"text": "谢谢"},
        slot_frames=SR,
        ild_db=side,
        speech_start=int(key) * 1.1,
        speech_end=int(key) * 1.1 + 1.0,
        prompt_audio=str(file),
        candidates=[t],
    )


def run(root, group, name="0", mode="omni_dual"):
    request = dict(strategy=mode, clip="one", cue=name)
    primer.attach([dict(id="one", cues=group)], [request], root)
    return request


@pytest.mark.parametrize("route", ["omni_dual", "omni_join", "omni_zh"])
def test_private_prompts_replay_exactly_including_negative_zero(tmp_path, route):
    from pathlib import Path

    units = [cue(tmp_path, "0"), cue(tmp_path, "1")]
    r = run(tmp_path, units, mode=route)
    assert run(tmp_path, units, mode=route) == r
    prompt = r.get("second", r)
    assert prompt["primer"]["same"] == (route == "omni_dual")
    wave, rate = sf.read(prompt["prompt_audio"], dtype="float32")
    assert rate == SR and np.signbit(wave[0]) and wave[0] == 0.0
    assert pcm_sha(wave) == prompt["primer"]["pcm"]
    if route == "omni_join":
        assert prompt["prompt_text"] == "Thanks. 谢谢。" and len(wave) > 2 * SR
    else:
        assert prompt["prompt_text"] == "谢谢。" and len(wave) == SR
    p = Path(prompt["prompt_audio"])
    save_audio(p, wave + 0.025)
    repeat = run(tmp_path, units, mode=route)
    assert repeat["fallback"] == "Changed primer" and repeat["strategy"] == "omni_icl"
    assert repeat["planned_strategy"] == route


@pytest.mark.parametrize(
    "reason", ["other_side", "other_speaker", "corrupt", "asr", "artefact", "not_speech"]
)
def test_unsafe_primer_never_crosses_into_another_voice(tmp_path, reason):
    a, b = cue(tmp_path, "0"), cue(tmp_path, "1")
    a["candidates"] = []
    if reason == "other_side":
        b["ild_db"] = -6.0
    if reason == "other_speaker":
        b["speaker_id"] = "another"
    if reason == "corrupt":
        b["candidates"][0]["file_sha256"] = "bad"
    if reason == "asr":
        b["candidates"][0]["cer"] = 0.1
    if reason == "artefact":
        b["candidates"][0]["reasons"] = ["repeated_grains"]
    if reason == "not_speech":
        b["status"] = "protected"
    r = run(tmp_path, [a, b])
    assert r["fallback"] and "second" not in r and r["strategy"] == "omni_icl"


@pytest.mark.parametrize("n1,n2", [(9, 6), (6, 9), (6, 6)])
def test_conditional_logits_blend_only_target_and_keep_unconditional(tmp_path, n1, n2):
    torch = pytest.importorskip("torch")
    count = 3
    task = torch.arange(2 * 8 * n1).reshape(2, 8, n1)
    expected = task.clone()
    ref = dict(
        input_ids=torch.full((1, 8, n2), 101), audio_mask=torch.ones((1, n2), dtype=torch.bool)
    )

    def forward(input_ids, audio_mask, attention_mask):
        assert torch.equal(input_ids[2, :, n2 - count : n2], task[0, :, -count:])
        assert torch.all(input_ids[2, :, : n2 - count] == 101)
        assert attention_mask[2, 0, :n2, :n2].all()
        assert not attention_mask[2, 0, :n2, n2:].any()
        assert not audio_mask[2, n2:].any()
        return SimpleNamespace(
            logits=torch.arange(3).float().view(3, 1, 1, 1).expand(3, 8, max(n1, n2), 5)
        )

    fn = conditioning.fuse(torch, forward, ref, count, torch.full((8,), 0.25))
    result = fn(
        input_ids=task,
        audio_mask=torch.ones((2, n1), dtype=torch.bool),
        attention_mask=torch.ones((2, 1, n1, n1), dtype=torch.bool),
    ).logits
    assert result.shape == (2, 8, n1, 5)
    assert torch.equal(expected, task)
    assert (
        torch.all(result[1] == 1)
        and torch.all(result[0, :, :-count] == 0)
        and torch.all(result[0, :, -count:] == 0.5)
    )


def test_context_restores_model_after_exception(tmp_path):
    torch = pytest.importorskip("torch")

    class Model:
        config = SimpleNamespace(num_audio_codebook=8, audio_mask_id=1024)

        def forward(self):
            return "original"

        def create_voice_clone_prompt(self, *a, **kw):
            return SimpleNamespace(ref_text="你好", ref_audio_tokens=None)

        def _prepare_inference_inputs(self, *a):
            return {"input_ids": torch.ones((1, 8, 35))}

    m = Model()
    row = cue(tmp_path, "0")
    req = run(tmp_path, [row])
    req.update(text="谢谢", target="zh", speech_s=1.0)
    with pytest.raises(RuntimeError, match="trial"):
        with conditioning.paired(torch, m, req):
            assert "forward" in m.__dict__
            raise RuntimeError("trial")
    assert "forward" not in m.__dict__ and m.forward() == "original"
    bad = copy.deepcopy(req)
    bad["mix"] = [1.7] * 8
    with pytest.raises(ValueError, match="weights"):
        with conditioning.paired(torch, m, bad):
            pytest.fail()
