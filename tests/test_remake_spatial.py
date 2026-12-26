"""Black-box invariants for automatic replacement, with no repository media."""

import json

import numpy as np
import pytest
from scipy import signal

from src.asmr_remake.spatial import render_replacement

SR = 48000


def tone(n, freq=349.0, level=0.125):
    return level * np.sin((2 * np.pi * freq / SR) * np.arange(n))


def rms(x):
    return float(np.sqrt(np.mean(x**2)))


def test_empty_edit_and_multiple_windows_are_exact_outside():
    rng = np.random.default_rng(413)
    old = np.column_stack((tone(SR), tone(SR, 315)))
    src = (old + rng.normal(0, 0.015, old.shape)).astype("float32")
    original = src.copy()
    result, bed, voice, stats = render_replacement(src, old, SR, [])
    assert np.array_equal(result, src) and np.array_equal(bed, src)
    assert not np.any(voice) and stats["segments"] == []
    phrase = tone(7200, 270.0).astype("float32")
    saved = phrase.copy()
    # Input order is immaterial. A cue is never shifted outside its guards.
    edits = [
        dict(start=0.5, end=0.95, speech_start=0.64, speech_end=0.87, audio=phrase),
        dict(start=0.08, end=0.23, audio=phrase),
    ]
    result, bed, voice, stats = render_replacement(src, old, SR, edits)
    mask = np.ones(SR, dtype=bool)
    mask[3840:11040] = False
    mask[24000:45600] = False
    assert np.array_equal(original, src) and np.array_equal(saved, phrase)
    assert np.array_equal(result[mask], original[mask])
    assert np.array_equal(bed[mask], original[mask])
    assert not np.any(voice[mask])
    assert result.dtype == original.dtype
    np.testing.assert_allclose(result, bed + voice, atol=1.0e-7)
    assert not np.shares_memory(result, original)
    assert len(stats["segments"]) == 2
    assert 0.64 <= stats["segments"][1]["placed_start"]
    assert 0.87 >= stats["segments"][1]["placed_end"]
    json.dumps(stats, allow_nan=False)


@pytest.mark.parametrize("near", [0, 1])
def test_quiet_single_ear_cancels_low_level_source_even_if_underestimated(near):
    src = np.zeros((SR // 2, 2))
    src[:, near] = tone(len(src), 306, 0.004)
    result, bed, voice, _ = render_replacement(
        src, src * 0.65, SR, [dict(start=0, end=0.5, audio=tone(14000, 581))]
    )
    assert rms(bed[2000:-2000, near]) < 0.025 * rms(src[:, near])
    assert rms(voice[:, near]) > 9 * rms(voice[:, 1 - near])
    # Spectral peak in the near ear must come from the unchanged replacement.
    peak = np.argmax(abs(np.fft.rfft(result[:, near], n=SR)))
    assert abs(peak - 581) <= 1


def test_original_pressure_and_separate_high_frequency_contact_survive():
    n = SR // 2
    guide = np.column_stack([tone(n, 345), tone(n, 345, 0.08)])
    actions = np.column_stack([tone(n, 64, 0.32), tone(n, 76, 0.18)])
    contact = np.zeros(n)
    contact[11520:11592] = tone(72, 6800, 0.24) * np.hanning(72)
    actions[:, 1] += contact
    src = actions + guide
    _, bed, _, _ = render_replacement(
        src, guide, SR, [dict(start=0.0, end=0.5, audio=tone(n, 580))]
    )
    section = slice(1800, -1800)
    # Compare actual known pressure and trigger, not inferred model scores.
    assert rms((bed - actions)[section]) < 0.04 * rms(actions[section])
    event = slice(11450, 11660)
    filt = signal.butter(4, 3400.0, fs=SR, output="sos", btype="highpass")
    recovered = signal.sosfiltfilt(filt, bed[:, 1])
    assert np.corrcoef(recovered[event], contact[event])[0, 1] > 0.98
    assert abs(np.argmax(abs(recovered)) - np.argmax(abs(contact))) <= 1


def test_level_and_delay_reverse_with_the_original_motion():
    rng = np.random.default_rng(9163)
    n = SR
    a = rng.normal(0, 0.045, n)
    delayed = np.pad(a[:-24], (24, 0))
    blend = np.clip((np.arange(n) / SR - 0.38) / 0.24, 0.0, 1.0)
    src = np.column_stack(
        [
            (1 - blend) * a + blend * delayed * 0.18,
            blend * a + (1 - blend) * delayed * 0.18,
        ]
    )
    replacement = rng.normal(0, 0.093, n)
    _, _, voice, info = render_replacement(
        src, src, SR, [dict(start=0, end=1.0, audio=replacement)]
    )
    for part, near in [(voice[3000:15000], 0), (voice[-15000:-3000], 1)]:
        assert rms(part[:, near]) > 3 * rms(part[:, 1 - near])
        cross = signal.correlate(part[:, 1 - near], part[:, near], method="fft")
        assert abs(np.argmax(cross) - (len(part) - 1) - 24) <= 1
    assert info["segments"][0]["audio_frames"] == len(replacement)


def test_loud_transient_has_headroom_and_no_global_gain():
    n = SR // 2
    guide = np.column_stack([tone(n, 530, 0.35)] * 2)
    src = guide.copy()
    src[12000, :] += 0.87
    audio = tone(16000, 273)
    audio[8000] = 8
    result, _, _, _ = render_replacement(
        src, guide, SR, [dict(start=0.055, end=0.445, audio=audio)]
    )
    assert np.array_equal(result[:2100], src[:2100])
    assert np.max(abs(signal.resample_poly(result, 4, 1, axis=0))) < 0.985


def test_missing_guide_keeps_existing_bed_and_does_not_invent_movement():
    src = np.column_stack([tone(9600, 89, 0.12), tone(9600, 76, 0.17)])
    _, bed, voice, report = render_replacement(
        src, np.zeros_like(src), SR, [dict(start=0.0, end=0.2, audio=tone(3000))]
    )
    assert np.array_equal(bed, src)
    assert np.array_equal(voice[:, 0], voice[:, 1])
    assert not report["segments"][0]["has_voice_reference"]


@pytest.mark.parametrize(
    "bad",
    [
        [dict(start=0, end=0.1, audio=tone(4801))],
        [dict(start=0.01, end=0.15, audio=tone(10)), dict(start=0.14, end=0.18, audio=tone(10))],
        [dict(start=0, end=0.1, audio=np.zeros((100, 2)))],
        [dict(start=0, end=0.1, audio=np.array([np.nan]))],
        [dict(start=0, end=0.1, speech_start=0.11, audio=tone(10))],
        [dict(start=0, end=0.1, audio=np.array([]))],
        [dict(start=-0.01, end=0.1, audio=tone(10))],
    ],
)
def test_invalid_window_raises_instead_of_truncating(bad):
    x = np.zeros((9600, 2))
    with pytest.raises(ValueError):
        render_replacement(x, x, SR, bad)
