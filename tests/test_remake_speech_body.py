"""Reference-independent timing tests for whole-utterance selection."""

import json
import numpy as np
import pytest
from src.asmr_remake.speech_body import speech_body, compare_body, adjust_body
from src.asmr_remake.cadence import landmarks, placement

SR = 48000


def tone(d, amp=0.15, pitch=220):
    t = np.arange(round(SR * d)) / SR
    return (amp * np.sin(2 * np.pi * pitch * t)).astype("f")


def run(x, y, leading=0, extra=0):
    slot = len(x) + leading + extra
    lead = placement(landmarks(x, SR), landmarks(y, SR), leading, slot, SR)
    return lead, compare_body(
        speech_body(x, SR), speech_body(y, SR), lead["offset"], slot, leading, SR
    )


def test_early_weak_sound_does_not_count_as_an_on_time_word():
    src = tone(1.45)
    candidate = np.r_[tone(0.036, 0.0033, 3200), np.zeros(round(SR * 0.789)), tone(0.625)]
    orig = candidate.copy()
    stage, plan = run(src, candidate)
    assert abs(stage["onset_s"]) < 0.02 and stage["risk"] is None
    assert plan["onset_s"] > 0.72 and plan["span_ratio"] < 0.5
    before = dict(score=0.87, accepted=True, retry=False, reasons=[])
    adjust_body(before, plan)
    assert before["reasons"] == ["late_or_short_body"]
    assert before["score"] < 0.49 and before["retry"] and not before["accepted"]
    np.testing.assert_array_equal(candidate, orig)
    json.dumps(before, allow_nan=False)


def test_weak_air_is_treated_as_a_line_and_not_timed_against_a_loud_click():
    rng = np.random.default_rng(451)
    breath = rng.normal(size=SR) * 0.0001
    breath[13900] = 0.93
    clean = breath.copy()
    clean[13900] = 0
    _, plan = run(breath, clean)
    assert not plan["reasons"] and plan["cost"] < 0.03
    _, quiet = run(clean, clean * 1e-3)
    assert quiet["cost"] < 0.001


def test_overshoot_and_legal_position_shift_are_accounted_for():
    _, slower = run(tone(1.0), tone(1.05))
    assert slower["cost"] < 0.015 and not slower["reasons"]
    _, timed = run(tone(0.8), np.r_[np.zeros(2400), tone(0.8)], 4800, 4800)
    assert timed["cost"] < 0.03 and not timed["reasons"]
    initial = dict(score=0.43, accepted=False, reasons=["transcript_mismatch"])
    adjust_body(initial, timed)
    assert not initial["accepted"] and initial["score"] <= 0.43
    assert initial["reasons"] == ["transcript_mismatch"]


def test_no_voice_and_invalid_input():
    assert speech_body(np.zeros(2500), SR) is None
    for x in (np.zeros((48000, 2)), np.zeros(0), np.array([np.nan])):
        with pytest.raises(ValueError):
            speech_body(x, SR)
    x = speech_body(tone(0.5), SR)
    assert compare_body(x, None, 0, SR, 0, SR)["reasons"] == ["no_core"]
    with pytest.raises(ValueError):
        compare_body(x, x, SR, SR, 0, SR)
    with pytest.raises(ValueError):
        compare_body(x, x, 0, SR, -1, SR)
