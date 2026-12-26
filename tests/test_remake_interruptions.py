"""Synthetic continuity checks. No dependency on speaker, text or pretrained models."""

import json

import numpy as np
import pytest

from src.asmr_remake.interruptions import compare_pauses, measure_pauses

SR = 48000


def tone(seconds, amp=0.1, hz=220, sr=SR):
    return amp * np.sin(np.arange(round(sr * seconds)) * (2 * np.pi * hz / sr))


def gap(seconds, sr=SR):
    return np.zeros(round(sr * seconds))


def plan(source, other, leading=0, placement=0, slot=None, sr=SR):
    if slot is None:
        slot = max(leading + len(source), placement + len(other))
    return compare_pauses(
        measure_pauses(source, sr), measure_pauses(other, sr), placement, slot, leading, sr
    )


@pytest.mark.parametrize("sr", [8000, 16000, 22050, 44100, 48000])
def test_short_onset_gap_and_word(sr):
    source = tone(1.7, sr=sr)
    other = np.r_[tone(0.21, sr=sr), gap(0.73, sr), tone(0.76, sr=sr)]
    copy = other.copy()
    result = plan(source, other, sr=sr)
    assert result["reasons"] == ["new_internal_pause"]
    assert 0.67 < result["max_new_s"] < 0.78 and result["cost"] > 0.8
    assert result["events"][0]["severe"]
    assert np.array_equal(copy, other)
    json.dumps(result, allow_nan=False)
    json.dumps(measure_pauses(other, sr), allow_nan=False)


def test_tiny_whisper_gain_invariant_and_steady_air_between_words():
    rng = np.random.default_rng(30)
    air = rng.normal(size=SR)
    source = air * 1e-7
    other = source.copy()
    other[SR // 5 : SR * 4 // 5] = 0
    assert not plan(source, source * 1e-4)["reasons"]
    assert plan(source, other)["reasons"]
    assert plan(source, other) == plan(source * 1e4, other * 0.01)
    breath = np.r_[tone(0.3), air * 0.002, tone(0.3)]
    assert not plan(tone(1.6), breath)["reasons"]


def test_middle_click_and_edge_transients():
    interrupted = np.r_[tone(0.42), gap(0.74), tone(0.5)]
    interrupted[round(SR * 0.82)] = 0.85
    assert plan(tone(1.66), interrupted)["reasons"]
    edges = np.r_[gap(0.8), tone(0.74), gap(0.8)]
    edges[800] = 0.8
    edges[-800] = 0.8
    result = plan(tone(0.74), edges)
    assert result["cost"] == 0 and not result["events"]


def test_paired_pause_and_placement():
    source = np.r_[tone(0.41), gap(0.68), tone(0.82)]
    # A shifted word, a corresponding pause and legal extra leading silence.
    other = np.r_[gap(0.3), tone(0.53), gap(0.7), tone(0.73), gap(0.25)]
    result = plan(source, other, leading=SR // 2, placement=SR // 10)
    assert not result["reasons"] and result["cost"] == 0
    assert result["events"][0]["reference_s"] > 0.62
    assert not plan(source, tone(1.91))["events"]
    tiny = np.r_[tone(0.6), gap(0.12), tone(0.5)]
    short = plan(tone(1.22), tiny)
    assert short["cost"] == 0 and not short["reasons"]


def test_fitting_and_padding():
    source = np.r_[tone(0.4), gap(0.8), tone(0.4)]
    y = np.r_[tone(0.42), gap(0.84), tone(0.42)]
    result = plan(source, y, slot=len(source))
    assert result["cost"] == 0 and not result["reasons"]
    assert 0.74 < result["events"][0]["duration_s"] < 0.84
    lead = round(0.21 * SR)
    result = plan(tone(1.6), source, placement=lead)
    assert abs(result["events"][0]["start_s"] - 0.61) < 0.04
    assert result["reasons"]


def test_extension_does_not_mask_second_interruption():
    source = np.r_[tone(0.45), gap(0.65), tone(1.67)]
    other = np.r_[tone(0.45), gap(0.65), tone(0.57), gap(0.65), tone(0.45)]
    result = plan(source, other)
    assert [e["severe"] for e in result["events"]] == [False, True]
    assert result["reasons"]
    source = np.r_[tone(0.45), gap(0.15), tone(0.8)]
    assert plan(source, np.r_[tone(0.4), gap(0.73), tone(0.27)])["reasons"]


def test_weak_first_word_does_not_create_a_false_positive_against_itself():
    x = np.r_[tone(0.32, 0.008), gap(0.72), tone(0.56)]
    assert plan(x, x)["cost"] == 0


def test_internal_clause_break_has_lower_risk_than_isolated_inhale():
    source = tone(5.2)
    split = plan(source, np.r_[tone(2.8), gap(0.7), tone(1.7)])
    inhale = plan(source, np.r_[tone(0.29), gap(0.7), tone(4.21)])
    assert not split["reasons"] and 0 < split["cost"] <= 0.35
    assert inhale["reasons"] and inhale["cost"] > split["cost"]
    assert inhale["events"][0]["isolated_edge"]


def test_short_closure_does_not_use_up_the_corresponding_pause():
    source = np.r_[tone(0.64), gap(0.72), tone(0.64)]
    candidate = np.r_[tone(0.43), gap(0.09), tone(0.12), gap(0.72), tone(0.64)]
    checked = plan(source, candidate)
    assert not checked["reasons"] and checked["cost"] == 0
    assert checked["events"][-1]["reference_s"] > 0.65
    longer = np.r_[tone(0.64), gap(1.5), tone(0.64)]
    assert not plan(longer, source)["reasons"]


def test_bad_inputs_and_absence_of_a_measurable_line():
    assert measure_pauses(gap(0.3), SR) is None
    assert measure_pauses(np.array([0.2]), SR) is None
    for invalid in (np.array([]), np.array([np.nan]), np.array([np.inf]), np.zeros((300, 2))):
        with pytest.raises(ValueError):
            measure_pauses(invalid, SR)
    x = measure_pauses(tone(0.8), SR)
    for a, b, pos in ((x, None, 0), (None, x, 0), (x, x, None)):
        result = compare_pauses(a, b, pos, SR, 0, SR)
        assert not result["available"] and not result["reasons"] and not result["cost"]
    for pos, leading, slot in ((-1, 0, SR), (SR, 0, SR), (0, -1, SR), (0, SR, SR), (0, 0, 0)):
        with pytest.raises(ValueError):
            compare_pauses(x, x, pos, slot, leading, SR)
    with pytest.raises(ValueError):
        compare_pauses(x, x, 0, SR, 0, 22050)
    with pytest.raises(ValueError):
        measure_pauses(np.ones(200), 100)
