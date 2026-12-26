import json
import math

import numpy as np
import pytest

from src.asmr_remake.fit import fit_candidate, trim_candidate

SR = 48000


def tone(n, hz=220, amp=0.15):
    return (amp * np.sin(2 * np.pi * hz * np.arange(n) / SR)).astype(np.float32)


def test_trim_preserves_quiet_breaths_and_interior_pause_bit_for_bit():
    rng = np.random.default_rng(107)
    breath = rng.normal(0, 2e-5, SR // 4).astype(np.float32)
    body = np.r_[breath, tone(SR // 2), np.zeros(SR), tone(SR // 2), breath].astype(np.float32)
    x = np.pad(body, (SR, SR // 2))
    before = x.copy()
    y, info = trim_candidate(x, SR)
    left, right = info["start_frame"], info["end_frame"]
    assert 0 < left <= SR - round(SR * 0.06)
    assert len(x) - SR // 2 + round(SR * 0.09) <= right < len(x)
    np.testing.assert_array_equal(y, x[left:right])
    np.testing.assert_array_equal(y[SR - left : SR - left + len(body)], body)
    np.testing.assert_array_equal(x, before)
    assert info["output_frames"] == len(y)
    assert not info["silent"]
    json.dumps(info, allow_nan=False)


def test_silent_boundaries_do_not_discard_a_faint_word_in_a_long_take():
    inhale = tone(SR // 3, hz=430, amp=2e-5)
    x = np.pad(np.r_[inhale, tone(6 * SR), inhale], SR // 5)
    y, info = trim_candidate(x, SR)
    assert info["start_frame"] < SR // 5
    assert info["end_frame"] > len(x) - SR // 5
    assert len(y) > 6 * SR + 2 * len(inhale)


def test_only_whisper_and_level_scaled_copy_use_same_boundaries():
    rng = np.random.default_rng(37)
    x = np.pad(rng.normal(0, 2e-6, SR // 2).astype(np.float32), SR // 3)
    y, first = trim_candidate(x, SR)
    _, second = trim_candidate(x * 5000, SR)
    assert first["start_frame"] == second["start_frame"] > 0
    assert first["end_frame"] == second["end_frame"] < len(x)
    assert np.max(np.abs(y)) == np.max(np.abs(x))


def test_low_level_breath_can_begin_and_end_without_silence():
    rng = np.random.default_rng(702)
    breath = rng.normal(0, 2e-5, SR // 3).astype(np.float32)
    x = np.r_[breath, tone(SR), breath]
    y, info = trim_candidate(x, SR)
    assert info["leading_s"] == info["trailing_s"] == 0.0
    np.testing.assert_array_equal(y, x)


def test_trim_stationary_low_noise_edges_without_modifying_interior():
    rng = np.random.default_rng(19)
    x = rng.normal(0, 3e-6, 3 * SR).astype(np.float32)
    x[SR : 2 * SR] += tone(SR)
    y, info = trim_candidate(x, SR)
    assert 0.8 < info["leading_s"] < 1 and 0.8 < info["trailing_s"] < 1
    np.testing.assert_array_equal(y, x[info["start_frame"] : info["end_frame"]])


def test_no_trim_if_edges_are_active_or_too_short():
    x = np.pad(tone(SR), SR // 25)
    y, info = trim_candidate(x, SR)
    np.testing.assert_array_equal(y, x)
    assert not info["silent"]
    for n in (1, 128, SR):
        silence = np.zeros(n, dtype=np.float32)
        muted, info = trim_candidate(silence, SR)
        np.testing.assert_array_equal(muted, silence)
        assert info["silent"]


@pytest.mark.parametrize("size", [1, SR - 1, SR])
def test_shorter_or_exact_takes_never_retimed_or_padded(size):
    x = tone(size)
    out, info = fit_candidate(x, SR, SR)
    np.testing.assert_array_equal(x, out)
    assert info["speed"] == 1.0 and info["pitch_shift_st"] == 0
    assert info["method"] == "unchanged"


def test_exact_five_percent_speed_limit_is_inclusive_and_uniform():
    x = tone(50400, hz=400)
    before = x.copy()
    y, info = fit_candidate(x, SR, SR)
    expect = tone(SR, hz=420)
    assert len(y) == SR and y.dtype == x.dtype
    assert info["speed"] == 1.05 and info["pitch_shift_st"] == pytest.approx(12 * math.log2(1.05))
    assert np.max(abs(y[1000:-1000] - expect[1000:-1000])) < 1e-5
    np.testing.assert_array_equal(x, before)
    json.dumps(info, allow_nan=False)


def test_over_five_percent_even_one_sample_is_rejected():
    with pytest.raises(ValueError, match="5%"):
        fit_candidate(tone(50401), SR, SR)


def test_prime_lengths_preserve_beginning_and_final_word():
    x = tone(48001)
    x[:9000] = 0.2
    x[-5000:] = -0.3
    y, info = fit_candidate(x, SR, SR)
    assert len(y) == SR and np.isfinite(y).all()
    assert y[0] == pytest.approx(0.2, abs=1e-4)
    assert y[-1] == pytest.approx(-0.3, abs=1e-4)
    assert info["speed"] == 48001 / SR


def test_downsampling_filters_unrepresentable_high_frequencies():
    x = tone(50400, hz=23500)
    y, _ = fit_candidate(x, SR, SR)
    assert np.std(y[1200:-1200]) < np.std(x) * 0.001


@pytest.mark.parametrize(
    "bad", [np.zeros((1, 2)), np.zeros(0), np.array([np.nan]), np.array([np.inf]), np.array([1, 2])]
)
def test_bad_waveform_rejected(bad):
    with pytest.raises(ValueError):
        trim_candidate(bad, SR)
    with pytest.raises(ValueError):
        fit_candidate(bad, SR, SR)


@pytest.mark.parametrize("bad", [0, -1, 3.5, True])
def test_bad_frame_or_rate_argument_rejected(bad):
    x = tone(100)
    with pytest.raises(ValueError):
        trim_candidate(x, bad)
    with pytest.raises(ValueError):
        fit_candidate(x, SR, bad)
    with pytest.raises(ValueError):
        fit_candidate(x, bad, SR)
def test_overlong_synthetic_noise_floor():
    from src.asmr_remake.fit import trim_synthetic_padding
    sr = 48000
    y = np.random.default_rng(39).normal(0, 1e-5, sr * 3)
    y[sr:sr+10000] *= 8000
    y[sr+16000:sr+20000] *= 1800
    y[sr-6000:sr-4800] *= 135
    z, meta = trim_synthetic_padding(y, sr, sr)
    assert meta["method"] == "synthetic_floor"
    assert meta["discarded_energy_fraction"] < 1e-4
    assert meta["start_frame"] <= sr-6000 and meta["end_frame"] >= sr+20000
    assert np.array_equal(z, y[meta["start_frame"]:meta["end_frame"]])
    assert 26000 < len(z) < sr
    # No trimming of a short high-floor take.
    assert len(trim_synthetic_padding(y, sr, 4*sr)[0]) == len(y)
