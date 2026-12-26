"""Synthetic partition and sample-preservation checks. No model or media access."""

from __future__ import annotations

import json

import numpy as np
import pytest

from src.asmr_remake.chunk import divide, join

SR = 48000


def _signal(seconds, gaps=(), *, sr=SR, pressure=0.0):
    # Opposite-phase speech must not vanish when assessing a possible cut.
    t = np.arange(round(seconds * sr)) / sr
    speech = 0.06 * np.sin(2 * np.pi * 237 * t)
    for a, b in gaps:
        speech[round(a * sr) : round(b * sr)] = 0
    bass = pressure * np.sin(2 * np.pi * 59 * t)
    return np.column_stack((bass + speech, bass - speech)).astype("f")


def _check(x, parts, *, sr=SR, limit=27):
    end = 0
    for i, r in enumerate(parts):
        assert r["start_frame"] == end
        assert end < r["end_frame"] <= end + round(limit * sr)
        assert type(r["risk"]) is bool
        assert r["risk"] == (r["risk_start"] or r["risk_end"])
        assert r["risk_start"] == (parts[i - 1]["risk_end"] if i else False)
        end = r["end_frame"]
    assert end == len(x)
    if parts:
        assert not parts[-1]["risk_end"]
    json.dumps(parts, allow_nan=False)


@pytest.mark.parametrize("n", [0, 1, 20 * SR + 1, 27 * SR])
def test_short_track_is_always_one_piece_unless_empty(n):
    x = np.zeros((n, 2), dtype="f")
    parts = divide(x, SR)
    _check(x, parts)
    assert len(parts) == int(n != 0)
    if parts:
        assert not parts[0]["risk"]
    y = join(x, [None] * len(parts), parts, SR)
    assert np.array_equal(x, y) and not np.shares_memory(x, y)


def test_cap_plus_one_frame_balances_without_tiny_tail():
    x = np.zeros((27 * SR + 1, 2), dtype="f")
    parts = divide(x, SR)
    _check(x, parts)
    assert len(parts) == 2 and 12 * SR < parts[0]["end_frame"] < 15 * SR
    assert all(not p["risk"] for p in parts)


def test_looks_ahead_instead_of_forcing_next_cut():
    # The nearest pause to 20 s is too far from the last pause. Two safe
    # boundaries at 24 s and 48 s are available when considered jointly.
    x = _signal(66, [(19.7, 20.3), (24.0, 24.6), (48.0, 48.4)], pressure=0.7)
    x.flags.writeable = False
    ranges = divide(x, SR)
    _check(x, ranges)
    assert len(ranges) == 3 and not any(r["risk"] for r in ranges)
    assert 24.05 < ranges[0]["end_frame"] / SR < 24.55
    assert 48.05 < ranges[1]["end_frame"] / SR < 48.35
    assert divide(x, SR) == ranges


def test_near_ear_activity_blocks_an_apparent_pause_in_the_other_ear():
    x = _signal(37, [(17.9, 19.1), (22.1, 22.6)])
    t = np.arange(SR * 2) / SR
    x[17 * SR : 19 * SR, 1] += 0.05 * np.sin(2 * np.pi * 720 * t)
    parts = divide(x, SR)
    _check(x, parts)
    assert len(parts) == 2 and 22.1 < parts[0]["end_frame"] / SR < 22.6
    assert all(not r["risk"] for r in parts)


def test_short_dip_and_antiphase_program_do_not_count_as_silence():
    x = _signal(39, [(19.49, 19.55)])
    parts = divide(x, SR)
    _check(x, parts)
    assert len(parts) == 2 and parts[0]["risk_end"] and parts[1]["risk_start"]
    assert all(r["risk"] for r in parts)


def test_pressure_only_still_has_low_activity_boundaries():
    x = _signal(36, [(0, 36)], pressure=0.7)
    parts = divide(x, SR)
    _check(x, parts)
    assert all(not r["risk"] for r in parts)


def test_soft_room_noise_and_isolated_click():
    sr = 8000
    x = _signal(38, [(17, 21)], sr=sr)
    x += np.random.default_rng(62).normal(0, 0.0003, x.shape)
    x[19 * sr, 1] = 0.95
    parts = divide(x, sr)
    _check(x, parts, sr=sr)
    cut = parts[0]["end_frame"] / sr
    assert 17 < cut < 21 and abs(cut - 19) > 0.055
    assert not parts[0]["risk"]


@pytest.mark.parametrize("sr", [8000, 44100, 48000])
def test_non_default_duration_custom_rate_and_fractional_tail(sr):
    x = _signal(3.0, sr=sr)[:-7]
    parts = divide(x, sr, target_s=0.56, maximum_s=0.75)
    _check(x, parts, sr=sr, limit=0.75)
    renders = [x[p["start_frame"] : p["end_frame"]] for p in parts]
    renders[1] = None
    assert join(x, renders, parts, sr).tobytes() == x.tobytes()


def test_piece_interiors_are_exact_and_failed_piece_is_source():
    original = np.arange(180, dtype="f").reshape(90, 2) / 500
    original[2, 1] = -0.0
    original.flags.writeable = False
    first = original[:31].copy()
    last = original[52:].copy()
    first[2, 1] = +0.0
    first[4:10, 1] = -0.75
    first[20:26, 0] = -0.05
    last[0:5] *= -1
    ranges = [
        dict(start_frame=0, end_frame=31, edit_windows=[(20 / SR, 26 / SR), (3.6 / SR, 10.3 / SR)]),
        dict(start_frame=31, end_frame=52, edit_windows=[]),
        dict(start_frame=52, end_frame=90, edit_windows=[(0, 5 / SR)]),
    ]
    expected = original.copy()
    expected[4:10] = first[4:10]
    expected[20:26] = first[20:26]
    expected[52:57] = last[:5]
    first.flags.writeable = last.flags.writeable = False
    result = join(original, [first, None, last], ranges, SR)
    assert result.tobytes() == expected.tobytes()
    assert not np.shares_memory(result, original)
    assert not np.shares_memory(result, first)


def test_no_crossfade_for_pre_rendered_contiguous_waveform():
    x = _signal(0.7)
    rendered = x * -0.75
    cut = 4111
    ranges = [dict(start_frame=0, end_frame=cut), dict(start_frame=cut, end_frame=len(x))]
    result = join(x, [rendered[:cut], rendered[cut:]], ranges, SR)
    np.testing.assert_array_equal(result, rendered)


@pytest.mark.parametrize("position", [0, 4, 10, 19])
def test_rejects_even_one_changed_sample_outside_half_open_edits(position):
    x = np.zeros((20, 2), dtype="f")
    y = x.copy()
    y[position, 1] = np.finfo("f").tiny
    bounds = [dict(start_frame=0, end_frame=20, edit_windows=[(5 / SR, 10 / SR)])]
    with pytest.raises(ValueError, match="outside"):
        join(x, [y], bounds, SR)


@pytest.mark.parametrize("windows", [[], [(0, 0)]])
def test_no_edit_list_permits_no_changes(windows):
    x = np.zeros((20, 2), dtype="f")
    with pytest.raises(ValueError, match="outside"):
        join(x, [x + 0.1], [dict(start_frame=0, end_frame=20, edit_windows=windows)], SR)


@pytest.mark.parametrize(
    "windows",
    [
        [(0, 10 / SR), (9 / SR, 13 / SR)],
        [(0, 21 / SR)],
        [(-0.1, 0)],
        [(1, 0)],
        [(0, np.nan)],
        [(0,)],
        None,
    ],
)
def test_invalid_local_windows(windows):
    x = np.zeros((20, 2), dtype="f")
    with pytest.raises(ValueError):
        join(x, [x], [dict(start_frame=0, end_frame=20, edit_windows=windows)], SR)


@pytest.mark.parametrize(
    "intervals",
    [
        [(0, 8), (7, 20)],
        [(0, 8), (9, 20)],
        [(1, 20)],
        [(0, 21)],
        [(0, 19)],
        [(0, 0), (0, 20)],
        [(0, 8.5), (8.5, 20)],
        [(False, 20)],
        [],
    ],
)
def test_rejects_overlap_holes_invalid_order_or_partial_coverage(intervals):
    x = np.zeros((20, 2), dtype="f")
    ranges = [dict(start_frame=a, end_frame=b) for a, b in intervals]
    with pytest.raises(ValueError):
        join(x, [None] * len(ranges), ranges, SR)


@pytest.mark.parametrize(
    "pieces",
    [
        [],
        [None, None],
        [np.zeros((19, 2))],
        [np.zeros((20, 1))],
        [np.full((20, 2), np.nan)],
        [np.full((20, 2), 1e200)],
    ],
)
def test_missing_or_malformed_pieces(pieces):
    x = np.zeros((20, 2), dtype="f")
    with pytest.raises(ValueError):
        join(x, pieces, divide(x, SR), SR)


@pytest.mark.parametrize(
    "target,maximum", [(0, 1), (0.1, 0), (2, 1), (np.inf, 30), (2, np.nan), (1e-9, 1e-8)]
)
def test_invalid_limits(target, maximum):
    with pytest.raises(ValueError):
        divide(np.zeros((8, 2)), SR, target_s=target, maximum_s=maximum)


@pytest.mark.parametrize(
    "signal", [np.zeros((20, 1)), np.ones((20, 2), dtype="i"), np.full((4, 2), np.nan)]
)
def test_bad_original_audio(signal):
    with pytest.raises(ValueError):
        divide(signal, SR)
    with pytest.raises(ValueError):
        join(signal, [], [], SR)
