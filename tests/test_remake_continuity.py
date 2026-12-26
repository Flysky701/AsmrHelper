"""Sequence selection uses source-relative delivery and only eligible whole takes."""

import json
from copy import deepcopy

import numpy as np
import pytest

from src.asmr_remake import continuity, takes


def voice(st=0, **extra):
    p = dict(
        f0_hz=160 * 2 ** (st / 12),
        active_s=0.72,
        voiced_s=0.6,
        voiced_ratio=0.8,
        pitch_confidence=0.95,
        whisper_probability=0.1,
        breathiness=0.25,
        band_levels_db=[-14, -12, -12, -14, -24, -28, -32, -40],
        spectral_tilt_db=-11.0,
        hnr_db=18.0,
    )
    return {**p, **extra}


def take(key, score=0.9, st=0, index=0, **extra):
    return dict(id=key, index=index, accepted=True, score=score, prosody=voice(st), **extra)


def cue(key, start, *candidates):
    return dict(
        key=key,
        status="speech",
        source_text="softly",
        prompt_audio="unused.wav",
        speech_start=start,
        speech_end=start + 0.8,
        ild_db=5.0,
        speaker_id="one",
        prosody=voice(),
        candidates=list(candidates),
    )


def test_two_neighbors_outweigh_a_small_local_advantage_but_never_override_rejection():
    left = cue("left", 0, take("first", st=4))
    right = cue("right", 3, take("last", st=4))
    # High-scoring context match, plus a failed analysis without any features.
    reject = dict(take("rejected", 1.0, st=4), accepted=False)
    failed = dict(accepted=False, id="broken")
    mid = cue("middle", 1, reject, failed, take("solo", 0.93, -4), take("smooth", 0.88, 4, 1))
    skipped = cue("skipped", 2, failed)
    cues = [left, mid, skipped, right]
    before = deepcopy(cues)
    assert continuity.optimize([left, mid])[1][1]["chosen"] == "solo"
    picks = continuity.optimize(cues)
    assert [row["key"] for row, _ in picks] == ["left", "middle", "right"]
    assert [p["chosen"] for _, p in picks] == ["first", "smooth", "last"]
    assert picks[1][1]["independent"] == "solo"
    assert picks[1][1]["score"] == 0.88
    assert all(p["transition_cost"] == 0 for _, p in picks)
    assert cues == before
    assert continuity.optimize([skipped]) == []
    far = dict(right, speech_start=10.0, speech_end=10.8)
    picks = continuity.optimize([left, mid, far])
    assert picks[1][1]["chosen"] == "solo"
    assert picks[-1][1]["transition_cost"] == 0


def test_attachment_and_final_choice_cannot_recover_a_disqualified_take():
    chosen = take("preferred")
    other = take("other", 0.8, index=1)
    q = cue("one", 0, chosen, other)
    rejected = cue("two", 1, dict(accepted=False))
    continuity.attach({"id": "scene", "cues": [q, rejected]})
    assert q["sequence"]["chosen"] == "preferred"
    assert "sequence" not in rejected
    chosen["accepted"] = False
    with pytest.raises(ValueError, match="unique eligible take"):
        takes.choose(q)
    other["accepted"] = False
    assert takes.choose(q) is None
    assert q["status"] == "failed" and q["reason"] == "no_accepted_take"
    assert "chosen" not in q


def test_ties_and_grouping_by_speaker_position_and_locality():
    options = [take("a", index=2), take("c", index=1), take("b", index=1)]
    q = cue("a", 0, *options)
    neighbor = cue("b", 1, *reversed(options))
    opposite = dict(cue("c", 2, *options), ild_db=-5.0)
    other = dict(cue("d", 3, *options), speaker_id="two")
    late = cue("e", 23, *options)
    protected = dict(cue("noise", 24, *options), status="protected")
    clip = dict(id="scene", cues=[q, neighbor, opposite, other, late, protected])
    continuity.attach(clip)
    for row in (q, neighbor):
        assert row["sequence"]["chosen"] == row["sequence"]["independent"] == "b"
        assert row["sequence"]["members"] == ["a", "b"]
    for row in (opposite, other, late):
        assert row["sequence"]["members"] == [row["key"]]
    assert "sequence" not in protected
    json.dumps(clip, allow_nan=False)


def test_whisper_transition_is_allowed_and_unreliable_f0_does_not_count():
    whisper = voice(f0_hz=0, voiced_s=0.01, voiced_ratio=0.04, whisper_probability=0.96)
    quiet = dict(take("quiet"), prosody=whisper)
    q = dict(cue("second", 1, quiet), prosody=deepcopy(whisper))
    first = cue("first", 0, take("loud", st=4))
    result = continuity.optimize([first, q])[1][1]
    assert result["alerts"] == []
    assert result["deviation"] == result["transition_cost"] == 0
    weak = voice(st=12, voiced_s=0.119)
    z, confidence = continuity.profile(voice(), dict(prosody=weak))
    assert confidence == 0 and z[0] == 0
    with pytest.raises(ValueError, match="Nonfinite"):
        continuity.profile(voice(), dict(prosody=voice(breathiness=np.nan)))


def test_review_flags_penalize_without_rejecting_the_only_eligible_take():
    shifted = take("shift", score=0.95, st=8, lead_in={"flag": True})
    q = cue("shift", 0, shifted)
    _, result = continuity.optimize([q])[0]
    assert set(result["alerts"]) == {"added_lead_in", "pitch_shift"}
    assert result["chosen"] == "shift" and shifted["accepted"]
    q["candidates"].append(take("clean", 0.82, index=1, lead_in={"flag": None}))
    _, result = continuity.optimize([q])[0]
    assert result["chosen"] == "clean" and not result["alerts"]
    quiet = dict(take("whisper"), prosody=voice(voiced_ratio=0.05, whisper_probability=0.95))
    assert continuity.optimize([cue("s", 0, quiet)])[0][1]["alerts"] == ["voicing_shift"]
