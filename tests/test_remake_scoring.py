"""CPU-only synthetic takes. No model, recordings, subtitles or evaluation sets."""

from __future__ import annotations

import json

import numpy as np
import pytest

from src.asmr_remake.prosody import analyze_prosody
from src.asmr_remake.scoring import evaluate

SR = 48_000


def _speech(n=SR, pitch=195):
    t = np.arange(n) / SR
    phase = 2 * np.pi * np.cumsum(pitch * (1 + 0.05 * np.sin(4 * np.pi * t))) / SR
    envelope = 0.3 + 0.7 * np.sin(3 * np.pi * t) ** 2
    noise = np.random.default_rng(15863).normal(0, 0.005, n)
    return (envelope * (0.065 * np.sin(phase) + 0.01 * np.sin(2 * phase) + noise)).astype("f")


@pytest.fixture(scope="module")
def reference():
    return analyze_prosody(_speech(), SR)


def _rate(reference, wave=None, *, descriptor=None, **updates):
    wave = _speech() if wave is None else wave
    if descriptor is None:
        descriptor = analyze_prosody(wave, SR)
    args = dict(
        expected="Take it slowly.", heard="Take it slowly.", lang="en", slot_s=1, speech_s=1
    )
    args.update(updates)
    result = evaluate(reference, descriptor, audio=wave, sr=SR, **args)
    assert 0 <= result["score"] <= 1
    assert 0 <= result["prosody_distance"] <= 1
    assert type(result["accepted"]) is bool
    assert type(result["retry"]) is bool
    json.dumps(result, allow_nan=False)
    return result


@pytest.mark.parametrize(
    "lang,expected,heard",
    [
        ("zh", "聽聽，這個聲音。", "听听这个声音"),
        ("zh-Hant", "請閉上眼睛……", "请 闭 上 眼 睛"),
        ("ZH_TW", "來喝ＡＢＣ１２３！", "来喝abc123"),
        ("en", "It’s all RIGHT, isn't it?", "IT'S ALL RIGHT — isn’t it."),
        ("en-US", "ASMR, slowly...", "a s m r   SLOWLY"),
        ("it", "Caffè!", "CAFFE\u0300"),
        ("ja", "ﾏｯｻｰｼﾞ！", "マッサージ"),
        ("ko", "안녕 하세요?", "안녕하세요"),
        ("de", "Straße", "STRASSE"),
        ("en", "1,234.5", "1234.5"),
        ("en", "Hello ❤️", "Hello!"),
        ("it", "−2,5", "-2,5"),
    ],
)
def test_orthographic_variation(reference, lang, expected, heard):
    result = _rate(reference, descriptor=reference, expected=expected, heard=heard, lang=lang)
    assert result["accepted"] and not result["retry"]
    assert result["cer"] == 0.0
    assert result["reasons"] == []
    assert result["score"] == pytest.approx(1.0)


@pytest.mark.parametrize(
    "lang,expected,heard,edits,cer",
    [
        ("zh", "你好", "泥好", 1, 0.5),
        ("zh", "聽一聽", "听听", 1, 1 / 3),
        ("it", "è", "e", 1, 1),
        ("ja", "コーヒー", "コヒー", 1, 0.25),
        ("en", "milk", "silk", 1, 0.25),
        ("en", "one", "one two three", 8, 8 / 3),
        ("en", "21", "12", 2, 1),
        ("zh", "１．２", "12", 1, 1 / 3),
        ("it", "1,2", "12", 1, 1 / 3),
        ("en", "-3", "3", 1, 0.5),
        ("en", "10%", "10", 1, 1 / 3),
        ("en", "listen", "...", 6, 1),
    ],
)
def test_real_transcription_errors_preserved(reference, lang, expected, heard, edits, cer):
    result = _rate(reference, descriptor=reference, expected=expected, heard=heard, lang=lang)
    assert result["edits"] == edits and result["cer"] == pytest.approx(cer)
    assert not result["accepted"] and result["retry"]
    assert result["score"] < 0.5
    assert "missing_transcript" in result["reasons"] or "transcript_mismatch" in result["reasons"]


def test_cer_orders_unaccepted_takes(reference):
    good = _rate(reference, descriptor=reference)
    minor = _rate(reference, descriptor=reference, heard="Take it slow")
    wrong = _rate(reference, descriptor=reference, heard="Tomorrow")
    assert good["score"] > minor["score"] > wrong["score"]


def test_duration_uses_trimmed_samples_and_inclusive_cap(reference):
    exact = _rate(reference)
    at_limit = _rate(reference, _speech(50400))
    one_over = _rate(reference, _speech(50401))
    assert at_limit["accepted"] and at_limit["slot_ratio"] == 1.05
    assert not one_over["accepted"] and one_over["retry"]
    assert "overlong" in one_over["reasons"]
    assert exact["score"] > at_limit["score"] > one_over["score"]


def test_original_speech_span_and_slot_have_distinct_roles(reference):
    matched = _rate(reference, slot_s=2)
    rushed = _rate(reference, slot_s=2, speech_s=1.7)
    compressed = _rate(reference, slot_s=3, speech_s=2.1)
    assert matched["score"] > rushed["score"] > compressed["score"]
    assert rushed["accepted"] and "duration_mismatch" in compressed["reasons"]


def test_pitch_timbre_and_breathiness_affect_ranking(reference):
    exact = _rate(reference)
    shifted = _rate(reference, _speech(pitch=360))
    noise = _rate(reference, np.random.default_rng(66).normal(0, 0.015, SR))
    assert exact["score"] > shifted["score"] > noise["score"]
    assert shifted["prosody_components"]["pitch"] > 0
    assert noise["prosody_components"]["timbre"] > 0
    assert "prosody_mismatch" in noise["reasons"]
    assert noise["retry"]


def test_whisper_without_pitch_can_pass():
    noise = np.random.default_rng(12).normal(0, 0.004, SR)
    description = analyze_prosody(noise, SR)
    assert description["f0_hz"] == 0
    assert _rate(description, noise)["accepted"]


@pytest.mark.parametrize(
    "name", ["repeated_grains", "stationary_tone", "flat_rail", "sample_overload"]
)
def test_waveform_screen_independent_of_prosody_agreement(reference, name):
    waves = {
        "repeated_grains": np.tile(np.random.default_rng(66).normal(0, 0.015, 192), 250),
        "stationary_tone": _speech() + 0.025 * np.sin(2 * np.pi * 4060 * np.arange(SR) / SR),
        "flat_rail": np.clip(_speech() * 30, -1, 1),
        "sample_overload": _speech() * 15,
    }
    wave = waves[name]
    desc = analyze_prosody(wave, SR)
    result = _rate(desc, wave)
    assert result["prosody_distance"] == 0
    assert result["score"] < _rate(reference)["score"]
    assert not result["accepted"] and result["retry"]
    assert name in result["reasons"]
    if name == "sample_overload":
        assert result["quality"]["overload_samples"] == np.count_nonzero(abs(wave) > 1)


def test_short_line_soft_penalty_only(reference):
    wave = _speech()
    wave[: SR // 3] += 0.025 * np.sin(2 * np.pi * 4060 * np.arange(SR // 3) / SR)
    result = _rate(reference, wave)
    assert result["accepted"]
    assert "output_stationary_tone" in result["quality"]["warnings"]
    assert result["components"]["cleanliness"] < 1


@pytest.mark.parametrize(
    "updates,reason",
    [
        ({"expected": "， 。"}, "empty_target"),
        ({"expected": "❤️"}, "empty_target"),
        ({"slot_s": 0}, "invalid_window"),
        ({"slot_s": np.nan}, "invalid_window"),
        ({"speech_s": float("inf")}, "invalid_window"),
        ({"speech_s": -1}, "invalid_window"),
    ],
)
def test_invalid_request_does_not_schedule_more_generation(reference, updates, reason):
    result = _rate(reference, descriptor=reference, **updates)
    assert not result["accepted"] and not result["retry"]
    assert result["score"] == 0 and reason in result["reasons"]


def test_no_speech_reference_does_not_trigger_generation():
    silent = analyze_prosody(np.zeros(SR), SR)
    result = _rate(silent)
    assert not result["accepted"] and not result["retry"]
    assert "silent_source" in result["reasons"]


@pytest.mark.parametrize(
    "wave,reason",
    [
        (np.empty(0), "empty_audio"),
        (np.zeros(1200), "silent_audio"),
        (np.full(1200, 0.25), "silent_audio"),
        (np.array([0, np.nan]), "nonfinite_samples"),
        (np.array([np.inf]), "nonfinite_samples"),
    ],
)
def test_bad_generated_audio_is_retryable(reference, wave, reason):
    result = _rate(reference, wave, descriptor=reference)
    assert not result["accepted"] and result["retry"]
    assert reason in result["reasons"] and result["score"] == 0


def test_inputs_untouched_and_result_reproducible(reference):
    speech = _speech()
    speech.setflags(write=False)
    original = json.dumps(reference)
    first = _rate(reference, speech)
    second = _rate(reference, speech)
    assert first == second
    assert original == json.dumps(reference)
    np.testing.assert_array_equal(speech, _speech())


@pytest.mark.parametrize("bad", [np.zeros((100, 2)), np.ones(42, dtype=np.int16)])
def test_audio_contract(reference, bad):
    with pytest.raises(ValueError, match="one-dimensional"):
        _rate(reference, bad, descriptor=reference)
