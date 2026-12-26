"""Only deterministic synthetic tracks. No microphone, models, media, or network."""

import json

import numpy as np
import pytest

from src.asmr_remake.lead_in import assess_lead_in

SR = 48000


def views(start=0.5, end=0.95):
    return [[dict(text="轻", start=start + delta, end=end + delta)] for delta in (0, 0.02)]


def example():
    rng = np.random.default_rng(7401)
    signal = np.zeros(SR, dtype=np.float32)
    t = np.arange(SR) / SR
    # A noise-like, band-limited intake ending before a voiced word.
    noise = np.convolve(rng.standard_normal(SR), np.ones(7) / np.sqrt(7), mode="same")
    signal[2400:14400] = 0.025 * noise[2400:14400]
    signal[24000:45600] = 0.11 * np.sin(2 * np.pi * 240 * t[24000:45600])
    return signal


def test_leading_activity_is_advisory_and_gain_invariant():
    mono = example()
    x = np.stack((mono, mono), axis=1)
    original = x.copy()
    bed = 0.2 * x
    untouched = bed.copy()
    target, source = views(), views(0.07)
    info = assess_lead_in(x, target, source, bed=bed)
    assert info["flag"] is True and info["reason"] == "check_new_voice"
    assert info["delayed_s"] == pytest.approx(0.41)
    event = info["leading"]["events"][0]
    assert event["start"] == pytest.approx(0.05)
    assert event["end"] == pytest.approx(0.3)
    assert event["vs_bed_db"] == pytest.approx(20 * np.log10(5), abs=0.001)
    assert assess_lead_in(mono * 0.01, target, source)["flag"] is True
    assert x.tobytes() == original.tobytes() and bed.tobytes() == untouched.tobytes()
    assert json.loads(json.dumps(info, allow_nan=False)) == info


def test_ambience_and_original_breath_are_not_new_voice():
    x = example()
    aligned = views(0.48)
    result = assess_lead_in(x, views(), aligned)
    assert result["leading"]["active"] and result["reason"] == "similar_source_onset"
    assert result["flag"] is False
    # Same mixture, alternate decomposition. Original layer only contains the intake.
    voice = x.copy()
    voice[:20000] = 0
    bed = x - voice
    assert np.array_equal(voice + bed, x)
    result = assess_lead_in(voice, views(), views(0.07), bed=bed)
    assert result["flag"] is False and not result["leading"]["active"]


def test_offset_moves_the_clock_and_not_the_raw_samples():
    x = example()
    assert assess_lead_in(x, views(), views(0.41))["flag"] is False
    shifted = assess_lead_in(x, views(), views(0.41), offset_frames=9600, source_duration_s=1.2)
    assert shifted["flag"] is True and shifted["delayed_s"] == pytest.approx(0.27)
    assert shifted["leading"]["events"][0]["start"] == pytest.approx(0.05)


@pytest.mark.parametrize("kind", ["tap", "low_pressure", "brief_hiss", "silence", "guard"])
def test_trigger_like_onsets_do_not_raise_a_leading_flag(kind):
    x = example()
    noise = x[2400 : 2400 + 2400].copy()
    x[:24000] = 0
    if kind == "tap":
        x[4800] = 0.5
    if kind == "low_pressure":
        x[2400:14400] = 0.025 * np.sin(2 * np.pi * 72 * np.arange(12000) / SR)
    if kind == "brief_hiss":
        x[2400:4800] = noise
    if kind == "guard":
        x[21600:24000] = noise
    result = assess_lead_in(x, views(), views(0.05))
    assert result["flag"] is False


def test_internal_breath_does_not_count_as_an_extra_leading_sound():
    x = example()
    x[16400:22400] = x[5000:11000]
    t = [
        [dict(start=0.01, end=0.24, text="轻"), dict(start=0.60, end=0.93, text="声")]
        for _ in range(2)
    ]
    info = assess_lead_in(x, t, views(0.01))
    assert info["flag"] is False
    assert info["internal"][0]["activity"]["active"]


def test_disagreement_and_invalid_anchors_abstain():
    x = example()
    t = views()
    s = views(0.05)
    wrong_word = views()
    wrong_word[1][0]["text"] = "风"
    inconsistent = [t[0], views(0.30)[1]]
    for bad in (
        [],
        [[]],
        [[], []],
        wrong_word,
        inconsistent,
        views(-1),
        views(0.82, 0.34),
        views(np.nan),
    ):
        report = assess_lead_in(x, bad, s)
        assert report["flag"] is None
        json.dumps(report, allow_nan=False)
    assert assess_lead_in(x, t, inconsistent)["flag"] is None
    assert assess_lead_in(np.zeros_like(x), t, s)["flag"] is None


def test_invalid_waveforms_and_geometry_raise_value_error():
    x = example()
    for z in (x[:0], np.full_like(x, np.nan), x.astype(int), np.column_stack([x, x, x])):
        with pytest.raises(ValueError):
            assess_lead_in(z, views(), views())
    for kw in [
        dict(sr=22050),
        dict(offset_frames=True),
        dict(offset_frames=-1),
        dict(source_duration_s=0),
        dict(bed=x[1:]),
    ]:
        with pytest.raises(ValueError):
            assess_lead_in(x, views(), views(), **kw)
