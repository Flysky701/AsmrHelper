"""Deterministic, file-free checks for the ASMR edit meter."""

from __future__ import annotations

import json

import numpy as np
import pytest
from scipy import signal

from src.asmr_remake.quality import quality_report

SR = 48_000


def stereo(frames, seed=28, scale=0.01):
    return np.random.default_rng(seed).normal(0, scale, (frames, 2)).astype(np.float32)


def measure(x, y, windows=None, **kwargs):
    if windows is None:
        windows = [(0, len(x) / SR)]
    report = quality_report(x, y, SR, windows, **kwargs)
    json.dumps(report, allow_nan=False)
    return report


@pytest.mark.parametrize(
    ("frames", "windows", "status"),
    [
        (0, [], "empty"),
        (0, [(0, 1)], "empty"),
        (1, [], "no_edits"),
        (SR, [], "no_edits"),
        (SR // 5, [(0, 0.2)], "ok"),
        (17, [(0, 0.1)], "ok"),
    ],
)
def test_empty_or_silent_has_no_fabricated_peak_or_risk(frames, windows, status):
    x = np.zeros((frames, 2), dtype=np.float32)
    report = measure(x, x, windows, new_voice=x, bed=x)
    assert report["status"] == status
    assert report["outside_unchanged"] and report["changed_frames"] == 0
    assert not report["errors"] and not report["warnings"]
    assert report["sample_peak"] == 0 and report["true_peak_dbtp"] is None
    assert report["channel_rms_dbfs"] == [None, None]
    assert report["mix_max_abs_error"] == 0
    assert report["grain"]["output"]["risk_fraction"] is None


def test_union_is_half_open_and_a_single_quiet_sample_is_visible():
    x = stereo(3000)
    y = x.copy()
    windows = [
        (a / SR, b / SR)
        for a, b in [(81, 200), (50, 106), (-5, 1), (201, 201), (2910, 3500), (200, 210)]
    ]
    for index in (0, 50, 209, 2910, 2999):
        y[index] *= 0.98
    report = measure(x, y, windows)
    assert [w["frames"] for w in report["windows"]] == [1, 160, 90]
    assert report["outside_frames"] == len(x) - 251
    assert report["outside_changed_frames"] == 0 and report["outside_unchanged"]
    assert report["changed_frames"] == 5

    y[210, 1] = np.nextafter(y[210, 1], np.float32(1))
    report = measure(x, y, windows)
    assert report["status"] == "fail"
    assert report["errors"] == ["outside_changed"]
    assert not report["outside_unchanged"]
    assert report["outside_first_changed_frame"] == 210
    assert report["outside_max_abs"] == abs(float(y[210, 1]) - float(x[210, 1]))
    assert report["outside_changed_frames"] == report["outside_changed_samples"] == 1


def test_windows_and_interpolator_cross_internal_block_edges_without_a_seam():
    x = stereo(132001)
    y = x.copy()
    y[65534:65540] += 0.04
    y[65530] *= 0
    y[131070:131079] += 0.02
    a = [(65534 / SR, 65540 / SR), (131070 / SR, 131079 / SR)]
    report = measure(x, y, a)
    assert report["outside_first_changed_frame"] == 65530
    assert report["outside_changed_frames"] == 1
    assert report["outside_changed_samples"] == 2
    assert report["edited_frames"] == 15
    assert report["changed_frames"] == 16
    full = np.abs(signal.resample_poly(y.astype(np.float64), 4, 1, axis=0))
    assert report["true_peak_dbtp"] == pytest.approx(20 * np.log10(full.max()), abs=1e-9)


def test_reconstruction_readonly_stereo_and_optional_layers():
    x = stereo(SR // 2)[:, ::-1]
    voice = np.zeros_like(x)
    voice[4800:14000, 0] = np.hanning(9200) * 0.003
    y = x + voice
    before = [t.copy() for t in [x, y, voice]]
    for track in (x, y, voice):
        track.flags.writeable = False
    windows = [(0.1, 0.3)]
    report = measure(x, y, windows, new_voice=voice, bed=x)
    assert report["mix_max_abs_error"] < 1e-7
    assert report["new_voice_outside_frames"] == 0
    assert report["outside_unchanged"]
    for src, ref in zip((x, y, voice), before, strict=True):
        np.testing.assert_array_equal(src, ref)
    assert measure(x, y, windows, bed=x)["mix_max_abs_error"] is None
    leaked = voice.copy()
    leaked[0, 1] = 0.1
    bad = measure(x, y, windows, new_voice=leaked, bed=x)
    assert bad["mix_max_abs_error"] == pytest.approx(0.1)
    assert bad["new_voice_outside_frames"] == 1
    assert {"voice_outside_edits", "mix_mismatch"} <= set(bad["warnings"])


def test_overload_intersample_and_flat_rails_are_separate():
    x = np.zeros((66000, 2))
    y = x.copy()
    y[:, 0] = 0.90 * np.resize([1, -1, -1, 1], len(y))
    report = measure(x, y, [])
    assert report["true_peak_dbtp"] > 1
    assert report["overload_samples"] == report["flat_rail_centers"] == 0
    assert "intersample_overload" in report["warnings"]
    y[65534:65539, 0] = -1
    y[2, :] = [1.1, -1.2]
    report = measure(x, y, [])
    assert report["sample_peak"] == 1.2
    assert report["overload_samples"] == 2
    assert report["full_scale_samples"] == 5
    assert report["flat_rail_centers"] == 3
    assert "sample_overload" in report["errors"]
    assert "flat_rail" in report["warnings"]


@pytest.mark.parametrize("name", ["original", "output", "new_voice", "bed"])
def test_nonfinite_audio_is_reported_without_exposing_nan_to_json(name):
    args = {k: stereo(4600) for k in ("original", "output", "new_voice", "bed")}
    args[name][100] = [np.nan, np.inf]
    report = quality_report(**args, sr=SR, windows=[(0, 0.08)])
    assert report["status"] == "fail"
    assert report["nonfinite_samples"] == report["nonfinite_by_track"][name] == 2
    assert report["grain"][name] is None
    assert report["mix_max_abs_error"] is None
    json.dumps(report, allow_nan=False)


def test_seams_are_relative_to_original_and_screen_silent_replacements():
    x = stereo(SR // 2)
    x[4800, 1] = 0.67
    windows = [(0.1, 0.32)]
    clean = measure(x, x, windows)
    assert clean["windows"][0]["edge_jump"] == 0
    y = x.copy()
    y[4800:15360, 0] += 0.25
    report = measure(x, y, windows)
    assert report["windows"][0]["edge_jump"] == pytest.approx(0.25)
    assert "boundary_jump" in report["warnings"]
    silent = np.zeros_like(x)
    report = measure(x, silent, new_voice=silent)
    assert {"silent_output", "silent_new_voice"} <= set(report["warnings"])


@pytest.mark.parametrize("lag", [96, 191, 480, 768, 960])
def test_periodic_whisper_grains_are_localized_without_a_saved_reference(lag):
    frames = SR // 2
    x = stereo(frames, seed=736)
    base = stereo(frames, seed=522)
    y = x.copy()
    y[4800:19200, 1] = np.resize(base[:lag, 1], 14400)
    report = measure(x, y, [(0, 0.5)])
    stats = report["grain"]
    assert stats["output"]["risk_fraction"] > 0.40
    assert stats["original"]["risk_fraction"] < 0.05
    assert "output_repeated_grains" in report["warnings"]
    example = stats["output"]["worst"][0]
    assert example["channel"] == 1
    assert 0.06 <= example["start_seconds"] <= 0.4
    assert example["lag_ms"] == pytest.approx(lag * 1000 / SR, abs=1e-5)


def test_quiet_processed_voice_can_be_checked_under_unrelated_trigger():
    x = stereo(24000, 3, scale=0.04)
    v = stereo(24000, 6, scale=0.0003)
    v[:, 0] += 0.8 * np.roll(v[:, 0], 142)
    report = measure(x, x + v, new_voice=v, bed=x)
    assert "new_voice_repeated_grains" in report["warnings"]
    assert "output_repeated_grains" not in report["warnings"]
    assert report["grain"]["new_voice"]["risk_fraction"] > 0.8
    assert report["grain"]["output"]["risk_fraction"] < 0.05


def test_jittered_overlap_add_in_one_interval_only():
    rng = np.random.default_rng(142)
    x = rng.normal(0, 0.04, (SR, 2))
    y = x.copy()
    start = SR // 2
    y[start:] = 0
    size = 1700
    taper = np.hanning(size)[:, None]
    # Time-varying delay, unlike a sustained tone or a tiled test pattern.
    for i in range(0, SR - start - size, 624):
        source = start + round(i * 0.76) + rng.integers(0, 120)
        y[start + i : start + i + size] += x[source : source + size] * taper
    report = measure(x, y, [(0, 0.4), (0.5, 1.0)])
    first, second = report["windows"]
    assert first["warnings"] == []
    assert "output_repeated_grains" in second["warnings"]
    assert second["output"]["risk_fraction"] > 0.15
    assert 0.5 <= second["output"]["worst_grain"]["start_seconds"] < 1


def test_separate_short_edits_do_not_form_a_spurious_sustained_whistle():
    t = np.arange(SR // 2) / SR
    x = np.zeros((len(t), 2))
    y = np.column_stack([0.1 * np.sin(2 * np.pi * 3100 * t), x[:, 1]])
    windows = [(0, 0.15), (0.24, 0.39)]
    y[7200:11520] = 0
    y[18720:] = 0
    report = measure(x, y, windows)
    assert report["grain"]["output"]["stationary_tone"] is None
    assert report["outside_unchanged"]


def test_no_new_false_alarm_for_existing_repetition_or_a_short_click():
    x = np.resize(stereo(192), (24000, 2))
    clean = measure(x, x)
    assert clean["grain"]["original"]["risk_fraction"] > 0.8
    assert not clean["warnings"]
    x = np.zeros_like(x)
    y = x.copy()
    y[111, 1] = 0.45
    report = measure(x, y)
    assert report["status"] == "ok"
    assert report["grain"]["output"]["stationary_tone"] is None


def test_sustained_high_line_is_not_confused_with_a_pitched_low_note():
    t = np.arange(SR // 2) / SR
    x = stereo(len(t), 1, scale=0.001)
    x[:, 0] += 0.1 * np.cos(2 * np.pi * 270 * t)
    y = x.copy()
    y[2400:19600, 1] += 0.02 * np.sin(2 * np.pi * 7500 * t[2400:19600])
    report = measure(x, y)
    tone = report["grain"]["output"]["stationary_tone"]
    assert tone["frequency_hz"] == pytest.approx(7500, abs=15)
    assert tone["channel"] == 1
    assert 0.29 < tone["seconds"] < 0.42
    assert "output_stationary_tone" in report["warnings"]
    assert "output_repeated_grains" not in report["warnings"]
    assert report["grain"]["original"]["stationary_tone"] is None


@pytest.mark.parametrize("windows", [[(1, 0)], [(0, np.inf)], [(np.nan, 0)], [(1,)], [None]])
def test_invalid_windows(windows):
    with pytest.raises(ValueError, match="window"):
        measure(stereo(1), stereo(1), windows)


def test_bad_layout_rate_or_length_rejected():
    x = stereo(100)
    for a in [x.T, x[:, 0], x.astype(np.int16), np.zeros((100, 3)), x[:-1]]:
        with pytest.raises(ValueError):
            measure(x, a)
        with pytest.raises(ValueError):
            measure(x, x, new_voice=a)
    for sr in [False, 0, -1, np.nan, 48000.5]:
        with pytest.raises(ValueError):
            quality_report(x, x, sr, [])
