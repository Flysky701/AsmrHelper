"""Front-end acoustic tests use generated mono signals only."""

import json

import numpy as np
import pytest

from src.asmr_remake.prosody import analyze_prosody, compare_prosody

SR = 24000


def tone(hz, sr=SR, scale=0.12):
    return scale * np.sin(2 * np.pi * hz * np.arange(sr) / sr)


def measure(x, sr=SR):
    saved = x.copy()
    info = analyze_prosody(x, sr)
    assert np.array_equal(saved, x)
    assert json.loads(json.dumps(info, allow_nan=False)) == info
    for key in (
        "active_ratio",
        "voiced_ratio",
        "pitch_confidence",
        "whisper_probability",
        "breathiness",
        "spectral_flatness",
    ):
        assert 0 <= info[key] <= 1
    assert info["active_s"] + info["silence_s"] == pytest.approx(len(x) / sr)
    assert info["voiced_s"] + info["unvoiced_s"] == pytest.approx(info["active_s"])
    assert (
        len(info["pitch_contour_st"])
        == len(info["energy_contour_db"])
        == len(info["voicing_contour"])
        == 24
    )
    return info


def distance(a, b):
    answer = compare_prosody(a, b)
    assert answer == json.loads(json.dumps(answer, allow_nan=False))
    assert all(0 <= c <= 1 for c in answer["components"].values())
    assert 0 <= answer["distance"] <= 1
    assert answer["distance"] == pytest.approx(compare_prosody(b, a)["distance"])
    return answer["distance"]


@pytest.mark.parametrize(
    ("sr", "freq"),
    [(8000, 110.0), (16000, 185.0), (22050, 310.4), (24000, 474.0), (44100, 265.0), (48000, 237.0)],
)
def test_steady_voiced_and_quiet_audio(sr, freq):
    x = tone(freq, sr, scale=0.0017).astype("float32")
    r = measure(x, sr)
    assert r["f0_hz"] == pytest.approx(freq, abs=0.7)
    assert r["voiced_ratio"] > 0.95 and r["pitch_confidence"] > 0.94
    assert r["whisper_probability"] < 0.08 and r["hnr_db"] > 18
    assert r["spectral_centroid_hz"] == pytest.approx(freq, abs=4.0)
    assert abs(r["f0_slope_st"]) < 0.1
    assert distance(r, r) == 0


def test_stable_fundamental_with_stronger_second_harmonic():
    r = measure(tone(155) + 2.1 * tone(310) + 0.52 * tone(465))
    assert r["f0_hz"] == pytest.approx(155, abs=1.0)
    assert r["f0_range_st"] < 0.25


def test_gain_independence_and_pitch_ranking():
    a = measure(tone(210))
    near = measure(tone(220))
    distant = measure(tone(396))
    assert distance(a, measure(0.02 * tone(210))) < 0.002
    assert distance(a, near) < distance(a, distant)
    assert distance(a, distant) > 0.18
    assert compare_prosody(a, distant)["components"]["pitch"] > 0.9


def test_broadband_noise_and_breathy_voicing():
    rng = np.random.default_rng(7214)
    n = rng.normal(0.0, 0.054, SR)
    pure = measure(tone(235))
    airy = measure(tone(235) + n)
    hiss = measure(n)
    assert airy["f0_hz"] == pytest.approx(235, abs=2.0)
    assert pure["breathiness"] < airy["breathiness"] < hiss["breathiness"]
    assert hiss["voiced_ratio"] < 0.10
    assert hiss["whisper_probability"] > 0.7
    assert hiss["hnr_db"] < airy["hnr_db"] < pure["hnr_db"]
    assert hiss["spectral_flatness"] > pure["spectral_flatness"] + 0.30
    assert distance(pure, airy) < distance(pure, hiss)


@pytest.mark.parametrize("x", [np.zeros(0), np.zeros(24), np.zeros(SR), np.full(SR, 0.025)])
def test_no_content_or_dc_is_silence(x):
    r = measure(x)
    assert r["active_s"] == r["f0_hz"] == r["whisper_probability"] == r["breathiness"] == 0.0
    assert distance(r, r) == 0.0 and distance(r, measure(tone(224))) == 1.0


def test_pitch_direction_and_energy_shape():
    t = np.arange(SR) / SR
    chirp = 0.1 * np.sin(2 * np.pi * (180.0 * t + 65.0 * t * t))
    up = measure(chirp)
    down = measure(chirp[::-1])
    assert up["f0_slope_st"] > 4 and down["f0_slope_st"] < -4
    assert compare_prosody(up, down)["components"]["contour"] > 0.4
    moving = measure((0.5 + 0.45 * np.cos(6 * np.pi * t)) * chirp)
    assert moving["energy_range_db"] > 12
    assert compare_prosody(up, moving)["components"]["energy"] > 0.20


def test_silence_between_phrases_and_short_inputs():
    pause = np.zeros(SR // 4)
    x = np.r_[pause, tone(225), pause, tone(230), pause]
    r = measure(x)
    assert r["active_s"] == pytest.approx(2.0, abs=0.04)
    assert r["silence_s"] == pytest.approx(0.75, abs=0.04)
    assert min(r["energy_contour_db"]) < -30
    assert measure(np.array([0.13, -0.1, 0.1]))["f0_hz"] == 0.0


@pytest.mark.parametrize("sr", [16000, 24000, 48000])
@pytest.mark.parametrize("polarity", [-1, 1])
def test_local_dc_in_speech_does_not_raise_the_silence_floor(sr, polarity):
    # Synthesis can carry a DC offset *only* during speech. A global mean
    # adjustment alone would turn all three quiet sections into activity.
    rng = np.random.default_rng(798)
    pause = rng.normal(0, 1e-5, sr // 2)
    speech = tone(210, sr) + polarity * 0.018
    x = np.r_[pause, speech, pause, speech, pause]
    info = measure(x, sr)
    assert info["active_s"] == pytest.approx(2, abs=0.045)
    assert info["silence_s"] == pytest.approx(1.5, abs=0.045)
    assert info["voiced_ratio"] > 0.96
    assert info["f0_hz"] == pytest.approx(210, abs=1)
    assert min(info["energy_contour_db"]) < -30


def test_invalid_audio_not_silently_flattened():
    with pytest.raises(ValueError):
        analyze_prosody(np.zeros((40, 2)), SR)
    with pytest.raises(ValueError):
        analyze_prosody(np.array([np.inf]), SR)
    with pytest.raises(ValueError):
        analyze_prosody(np.ones(240), 0)
