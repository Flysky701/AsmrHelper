"""All timing tests use synthetic waveforms without real speech or model imports."""
import json

import numpy as np
import pytest

from src.asmr_remake.cadence import adjust, landmarks, placement
from src.asmr_remake.fit import trim_synthetic_padding
from src.asmr_remake.spatial import render_replacement

SR = 48000


def tone(seconds):
    t = np.arange(round(seconds * SR)) / SR
    return (.09 * np.sin(t * 2 * np.pi * 250)).astype("f")


def test_quiet_prefix_is_not_a_spoken_onset_and_offset_is_bounded():
    x = tone(.65)
    y = np.r_[np.zeros(3000), x, np.zeros(1500)]
    y[200] = -.01
    plan = placement(landmarks(x, SR), landmarks(y, SR), 4800, SR, SR)
    assert abs(plan["onset_s"]) < .006 and abs(plan["release_s"]) < .006
    assert plan["offset"] == pytest.approx(1800, abs=240)
    assert plan["risk"] is None
    assert plan == placement(landmarks(x*.0003, SR), landmarks(y*.000002, SR), 4800, SR, SR)
    json.dumps(plan, allow_nan=False)


def test_uniform_overshoot_estimated_and_activity_mismatch_cannot_pass():
    original = landmarks(tone(1.), SR)
    v = placement(original, landmarks(tone(1.05), SR), 0, SR, SR)
    assert v["offset"] == 0
    assert v["span_ratio"] == pytest.approx(1.)
    w = placement(original, landmarks(np.pad(tone(.2), round(.4 * SR)), SR), 0, SR, SR)
    result = {"score":.9, "accepted": True, "reasons": [], "retry": False}
    adjust(result, w)
    assert result["score"] < .49 and result["retry"] and not result["accepted"]
    assert result["reasons"] == ["activity_mismatch"]
    mute = placement(original, landmarks(np.zeros(SR), SR), 0, SR, SR)
    assert mute["risk"] == "no_speech_landmarks"
    with pytest.raises(ValueError):
        placement(original, original, 1, SR, SR)


def test_only_synthetic_long_padding_is_trimmable():
    y = np.random.default_rng(73).normal(0, 1e-5, SR * 2)
    y[SR//2:SR] += tone(.5)
    y[-SR//2:-SR//4] += tone(.25) * .015
    x, data = trim_synthetic_padding(y, SR, 3 * SR, detect_padding=True)
    assert .30 < data["leading_s"] < .5
    assert data["end_frame"] > 7*SR//4
    assert np.array_equal(x, y[data["start_frame"]:data["end_frame"]])
    assert data["discarded_energy_fraction"] < 1e-5
    assert len(trim_synthetic_padding(y, SR, 3 * SR)[0]) == len(y)


def test_provided_offset_moves_the_whole_voice_only():
    x = np.tile(tone(1.)[:,None], (1,2))
    edit = {"start":.1, "end":.8, "audio": tone(.3), "offset_frames": 4000}
    expected = round(.1*SR) + 4000
    mix, bed, voice, report = render_replacement(x, x, SR, [edit], ambience=True)
    assert report["segments"][0]["placed_start"] == expected/SR
    assert np.all(voice[:expected] == 0)
    np.testing.assert_array_equal(x[:4800], mix[:4800])
    np.testing.assert_array_equal(x[38400:], mix[38400:])
    assert "ambience" in report
    assert np.max(np.abs(mix - bed - voice)) < 1e-6
    for offset in (-1, True, 50000, 3.5):
        with pytest.raises(ValueError, match="offset"):
            render_replacement(x,x,SR,[dict(edit,offset_frames=offset)])
