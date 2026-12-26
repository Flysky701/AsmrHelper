"""No external recordings, ML runtime, GPU or network required."""

import json

import numpy as np
import pytest
from scipy import signal

from src.asmr_remake.ambience import protect_ambience

SR = 48_000


def _scene(tilt=0.0, delay=0, seed=14):
    """A phrase over diffuse, stationary texture, with an over-suppressed bed."""
    rng = np.random.default_rng(seed)
    x = rng.normal(size=(3 * SR, 2)).astype("float32") * 0.003
    t = np.arange(SR) / SR
    shape = signal.butter(3, (450, 5500), btype="bandpass", fs=SR, output="sos")
    mono = signal.sosfilt(shape, rng.normal(size=SR)) * 0.065 * np.sin(np.pi * t) ** 2
    q = np.zeros_like(x)
    q[SR : 2 * SR, 0] = mono * 10 ** (tilt / 40)
    q[SR : 2 * SR, 1] = np.roll(mono, delay) * 10 ** (-tilt / 40)
    bed = x.copy()
    bed[SR : 2 * SR] *= 0.2
    edit = dict(
        start=0.900011,
        end=2.099989,
        speech_start=1.0,
        speech_end=2.0,
        audio=np.sin(2 * np.pi * 440 * t[:12000]) * 0.01,
    )
    return x + q, q, bed, [edit]


def _window(edit):
    return slice(round(edit["start"] * SR), round(edit["end"] * SR))


def _side(wave):
    return (wave[:, 0] - wave[:, 1]) / 2


def test_ambient_recovery_and_unedited_samples_are_exact():
    x, q, bed, segments = _scene()
    # Outside the edit the returned samples must come from the caller's bed,
    # even if it differs from the original due to earlier processing.
    bed[400, 0] = 0.25
    saved = [v.copy() for v in (x, q, bed, segments[0]["audio"])]
    x.flags.writeable = q.flags.writeable = bed.flags.writeable = False
    y, report = protect_ambience(x, q, bed, segments)
    assert y.dtype == np.float32 and y.shape == bed.shape
    assert not np.shares_memory(y, bed)
    assert report["changed"] and report["applied"] == 1
    assert report["segments"][0]["reason"] == "active"
    assert report["segments"][0]["risk_db"] <= -35
    json.dumps(report, allow_nan=False)
    sl = _window(segments[0])
    assert report["segments"][0]["start_frame"] == sl.start
    assert report["segments"][0]["end_frame"] == sl.stop
    np.testing.assert_array_equal(y[: sl.start + 1], bed[: sl.start + 1])
    np.testing.assert_array_equal(y[sl.stop - 1 :], bed[sl.stop - 1 :])
    # Recover the *actual* side signal. Mid stays the same to rounding.
    speech = slice(SR, 2 * SR)
    truth = _side(x[speech])
    old = np.linalg.norm(_side(bed[speech]) - truth)
    assert np.linalg.norm(_side(y[speech]) - truth) < old * 0.85
    np.testing.assert_allclose(y.mean(axis=1), bed.mean(axis=1), atol=2e-9, rtol=0)
    for a, b in zip(saved, (x, q, bed, segments[0]["audio"]), strict=True):
        np.testing.assert_array_equal(a, b)
    # Replacing the translation must not change the recovered ambience.
    other = [dict(segments[0], audio=np.zeros(30))]
    again, second = protect_ambience(x, q, bed, other)
    np.testing.assert_array_equal(y, again)
    assert report == second


@pytest.mark.parametrize("tilt,delay", [(-0.5, 0), (2.0, 0), (0, 1), (6.0, 0)])
def test_slight_level_or_time_offset_keeps_current_bed(tilt, delay):
    x, q, bed, segments = _scene(tilt, delay)
    y, report = protect_ambience(x, q, bed, segments)
    np.testing.assert_array_equal(y, bed)
    assert not report["changed"] and report["applied"] == 0
    assert report["segments"][0]["reason"] in {"offcenter", "unstable_or_offcenter"}
    json.dumps(report, allow_nan=False)


def test_mixed_directions_are_decided_per_phrase():
    a = _scene()
    b = _scene(tilt=0.8, seed=77)
    x, q, bed = [np.concatenate([u, v]) for u, v in zip(a[:3], b[:3], strict=True)]
    shifted = dict(b[3][0])
    for name in ("start", "end", "speech_start", "speech_end"):
        shifted[name] += 3
    y, report = protect_ambience(x, q, bed, [shifted, a[3][0]])
    assert report["applied"] == 1
    assert [row["reason"] for row in report["segments"]] == ["active", "offcenter"]
    np.testing.assert_array_equal(y[3 * SR :], bed[3 * SR :])
    mask = np.ones(len(bed), bool)
    mask[_window(a[3][0])] = False
    np.testing.assert_array_equal(y[mask], bed[mask])


def test_energy_budget_is_measured_after_float32_rounding():
    x, q, bed, segments = _scene()
    y, report = protect_ambience(x, q, bed, segments, SR, energy_cap=True)
    row = report["segments"][0]
    assert report["changed"] and 0.0 < row["gain"] < 1.0
    assert max(row["speech_db"], row["full_db"]) <= -35 + 0.01
    s = _window(segments[0])
    delta = y[s].astype("float64") - bed[s]
    ref = q[s].astype("float64")
    sos = signal.butter(4, (250, 7600), fs=SR, btype="bandpass", output="sos")
    for channel in [lambda z: z, lambda z: signal.sosfiltfilt(sos, z, axis=0)]:
        ratio = np.linalg.norm(channel(delta)) / np.linalg.norm(channel(ref))
        assert 20 * np.log10(ratio) <= -35 + 0.01
    np.testing.assert_array_equal(y[: s.start], bed[: s.start])
    np.testing.assert_array_equal(y[s.stop :], bed[s.stop :])
    json.dumps(report, allow_nan=False)


def test_missing_support_and_no_edits_return_copy():
    x, q, bed, segments = _scene()
    cases = [
        (x, q, bed, []),
        (x[:0], q[:0], bed[:0], []),
        (x, q * 0, bed, segments),
        (x, q, x, segments),
        (x, q, bed, [dict(start=0, end=3, audio=np.ones(8))]),
        (x[:1200], q[:1200], bed[:1200], [dict(start=0, end=0.02, audio=np.ones(8))]),
    ]
    for original, guide, prior, edits in cases:
        y, report = protect_ambience(original, guide, prior, edits)
        np.testing.assert_array_equal(y, prior)
        assert not np.shares_memory(y, prior)
        assert not report["changed"] and report["applied"] == 0
        json.dumps(report, allow_nan=False)


def test_missing_or_unstable_room_sound_is_not_reconstructed():
    x, q, bed, segments = _scene()
    for mix in (q.copy(), x.copy()):
        mix[SR : 2 * SR] += (x - q)[SR : 2 * SR] * 6
        y, report = protect_ambience(mix, q, bed, segments)
        np.testing.assert_array_equal(y, bed)
        assert report["reason"] == "unstable_or_offcenter"


def test_arithmetic_failure_abstains_and_invalid_inputs_are_rejected():
    x, q, bed, segments = _scene()
    huge = np.full_like(x, np.finfo(np.float32).max)
    y, report = protect_ambience(huge, q, bed, segments)
    np.testing.assert_array_equal(y, bed)
    assert report["reason"] == "numerical_error"
    json.dumps(report, allow_nan=False)
    invalid = [
        (x[:, 0], q, bed, segments, SR),
        (x, q[1:], bed, segments, SR),
        (x, q, bed, segments, 44100),
        (x, q, bed, segments * 2, SR),
        (x.astype("int16"), q, bed, segments, SR),
        (x, q, bed, [dict(start=0.1, end=0.2, audio=np.array([np.nan]))], SR),
        (x, q, np.full_like(bed, np.nan), segments, SR),
    ]
    for args in invalid:
        with pytest.raises(ValueError):
            protect_ambience(*args)
