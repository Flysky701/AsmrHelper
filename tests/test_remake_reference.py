import json

import numpy as np
import pytest

from src.asmr_remake.reference import make_reference

SR = 48000


def silence(duration):
    return np.zeros((round(SR * duration), 2), dtype=np.float32)


def say(x, start, end, pitch=190, gains=(0.12, 0.055)):
    lo, hi = round(start * SR), round(end * SR)
    t = np.arange(hi - lo) / SR
    sine = np.sin(2 * np.pi * pitch * t)
    x[lo:hi] = sine[:, None] * np.array(gains)


def cue(start, end):
    return {"start": start, "end": end}


def test_one_ear_contiguous_and_json_safe():
    x = silence(10)
    say(x, 3.2, 6, gains=(-0.08, 0.18))
    original = x.copy()
    y, meta = make_reference(x, x, SR, dict(start=3, end=6.2, speech_start=3.2, speech_end=6))
    assert y.ndim == 1 and y.dtype == np.float32
    assert 2 <= len(y) / SR <= 7
    assert np.all(np.isfinite(y)) and np.max(abs(y)) <= 0.86
    assert meta["ear"] == "R" and meta["start"] < 3.2 and meta["end"] > 6
    assert abs(meta["end"] - meta["start"] - len(y) / SR) < 1e-6
    assert 2.6 < meta["active_s"] < 3
    assert y[0] == y[-1] == 0
    reference = x[round(SR * meta["start"]) : round(SR * meta["end"]), 1]
    assert np.corrcoef(reference, y)[0, 1] > 0.99
    np.testing.assert_array_equal(x, original)
    json.dumps(meta, allow_nan=False)


def test_opposite_turns_restrict_context_to_one_speaker():
    x = silence(8)
    say(x, 0.3, 2.4, gains=(0.06, 0.13))
    say(x, 3, 4, gains=(0.13, 0.06))
    say(x, 4.8, 5.6, gains=(0.06, 0.13))
    say(x, 6.1, 7.2, gains=(0.06, 0.13))
    y, meta = make_reference(x, x, SR, cue(2.95, 4.05))
    assert 2 <= len(y) / SR <= 2.4
    assert meta["start"] >= 2.4 and meta["end"] <= 4.8
    assert "opposite_ear" in meta["guards"]


def test_short_turn_prioritizes_safe_context_over_filling_two_seconds():
    x = silence(7)
    say(x, 0, 3, gains=(0.12, 0.05))
    say(x, 3.2, 4.1, gains=(0.05, 0.12))
    say(x, 4.3, 7, gains=(0.12, 0.05))
    y, meta = make_reference(x, x, SR, cue(3.15, 4.15))
    assert 0.99 < len(y) / SR < 2
    assert "short_context" in meta["warning"] and meta["ear"] == "R"
    assert meta["start"] >= 3 and meta["end"] <= 4.3


def test_distinct_pitch_with_same_ear_after_pause():
    x = silence(8)
    say(x, 0.3, 2.5, pitch=125)
    say(x, 3.1, 4, pitch=280)
    say(x, 5, 7.9, pitch=125)
    _, meta = make_reference(x, x, SR, cue(3.1, 4))
    assert "voice_change" in meta["guards"]
    assert meta["start"] >= 2.5 and meta["end"] <= 5


def test_same_speaker_extends_at_pause_and_retry_is_shorter():
    x = silence(8)
    say(x, 0.4, 2.5, pitch=170)
    say(x, 3, 4, pitch=180)
    say(x, 4.8, 6.2, pitch=185)
    first, meta = make_reference(x, x, SR, cue(2.95, 4.05))
    retry, alternative = make_reference(x, x, SR, cue(2.95, 4.05), variant=1)
    assert 2 <= len(retry) / SR < len(first) / SR <= 7
    assert meta["active_s"] > 2.7 and not meta["guards"]
    assert meta["start"] < 0.4 and meta["end"] > 4
    assert alternative["variant"] == 1


def test_reject_loud_contact_in_original_and_preserve_quiet_guide():
    guide = silence(5)
    say(guide, 1, 3.5, gains=(0.003, 0.001))
    x = guide.copy()
    x[2 * SR : 2 * SR + 300, 0] += 0.95
    y, meta = make_reference(x, guide, SR, cue(1, 3.5))
    assert meta["source"] == "guide" and meta["ear"] == "L"
    assert np.std(y) > 0.3


def test_retry_can_restore_correlated_original_detail():
    guide = silence(5)
    say(guide, 1, 3.5)
    ambient = silence(5)
    say(ambient, 1, 3.5, pitch=4100, gains=(0.05, 0.05))
    x = guide + ambient
    _, first = make_reference(x, guide, SR, cue(1, 3.5))
    _, retry = make_reference(x, guide, SR, cue(1, 3.5), variant=1)
    assert first["source"] == "guide"
    assert retry["source"] == "blend" and 0 < retry["original_fraction"] <= 0.5


def test_missing_guide_uses_original_and_silence_is_reported():
    x = silence(2.5)
    say(x, 0.2, 2.2, gains=(0.02, 0.12))
    y, meta = make_reference(x, np.zeros_like(x), SR, cue(0.15, 2.25))
    assert meta["source"] == "original" and "missing_guide" in meta["warning"]
    assert meta["ear"] == "R" and np.std(y) > 0.3
    x[:] = 0
    muted, meta = make_reference(x, x, SR, cue(0.3, 1))
    assert np.all(muted == 0) and "no_target_activity" in meta["warning"]


def test_long_and_short_tracks_at_recording_edges():
    x = silence(21)
    say(x, 0, 21)
    y, meta = make_reference(x, x, SR, cue(0, 21))
    assert len(y) <= 7 * SR and meta["start"] < 10.5 < meta["end"]
    assert meta["duration_s"] <= 7
    x = x[: SR - 13]
    out, meta = make_reference(x, x, SR, cue(0, len(x) / SR))
    assert len(out) == len(x)
    assert "short_context" in meta["warning"]


@pytest.mark.parametrize(
    "bad",
    [
        cue(-0.1, 0.1),
        cue(0, 4),
        cue(1, 1),
        cue(0.5, np.inf),
        dict(start=0, end=1, speech_end=2),
        {},
    ],
)
def test_bad_intervals_are_rejected(bad):
    x = silence(2)
    with pytest.raises(ValueError):
        make_reference(x, x, SR, bad)


def test_bad_tracks_and_variant_are_rejected():
    x = silence(2)
    for bad in (x[:-1], x[:, 0], x.astype(int), x * float("nan")):
        with pytest.raises(ValueError):
            make_reference(x, bad, SR, cue(0.1, 0.6))
    with pytest.raises(ValueError, match="variant"):
        make_reference(x, x, SR, cue(0.1, 0.6), variant=3)
