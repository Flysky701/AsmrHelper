"""English transcript evidence without CT2, a microphone or pretrained models."""

import sys
from copy import deepcopy
from types import SimpleNamespace

import numpy as np
import pytest

from src.asmr_remake import acoustic_evidence as evidence
from src.asmr_remake.common import SR, save_audio


def choices(alt="hold still", support=(2, 2)):
    return dict(
        key="q", text="hold it", options=["hold it", alt], support=list(support), speech_s=1.0
    )


def scores(row, margins=(0.71, 0.72, 0.73)):
    base, alt = map(evidence.spoken_form, row["options"])
    return [{base: -margin, alt: 0.0} for margin in margins]


def test_consensus_can_only_choose_observed_words_and_keeps_the_original_evidence():
    row = choices("don’t move")
    before = deepcopy(row)
    assert evidence.spoken_form("DON’T move!") == " Don't move."
    selected = evidence.adjust(row, scores(row))
    assert selected["text"] == "don’t move"
    assert selected["options"] == [row["options"][1]] and selected["support"] == [2]
    assert selected["discarded_options"] == row["options"] and row == before
    assert selected["acoustic"]["leader"] == 1
    assert selected["acoustic"]["margins"] == pytest.approx([0.71, 0.72, 0.73])


@pytest.mark.parametrize(
    "margins",
    [
        (1.1, 1.2, -0.1),  # A conflicting physical view.
        (0.30, 0.7, 0.8),  # The worst view must clear its margin.
        (0.35, 0.46, 1.2),  # One very strong view cannot pull up the median.
    ],
)
def test_ambiguous_or_disagreeing_views_keep_all_alternatives(margins):
    row = choices()
    out = evidence.adjust(row, scores(row, margins))
    assert out["text"] == row["text"] and out["options"] == row["options"]
    assert "discarded_options" not in out


def test_margin_is_against_the_strongest_competitor_in_each_view():
    row = choices()
    views = scores(row)
    row["options"].append("stay still")
    row["support"].append(2)
    for view, score in zip(views, (-1.5, -1.6, -0.15), strict=True):
        view[" Stay still."] = score
    result = evidence.adjust(row, views)
    assert result["acoustic"]["margins"] == pytest.approx([0.71, 0.72, 0.15])
    assert result["options"] == row["options"]


@pytest.mark.parametrize(
    ("alt", "support", "field"),
    [
        ("hold", (2, 2), "drop"),
        ("let me put these right here now", (2, 2), "grow"),
        ("hold still", (3, 1), "unsupported"),
        ("hold it here", (3, 0), "unsupported"),
    ],
)
def test_acoustic_fit_cannot_erase_words_expand_or_override_weak_support(alt, support, field):
    row = choices(alt, support)
    out = evidence.adjust(row, scores(row))
    assert out["text"] == row["text"] and out["options"] == row["options"]
    if field == "unsupported":
        assert not out["acoustic"]["supported"]
    else:
        assert out["acoustic"][field]


def test_zero_vote_equal_length_correction_needs_an_extra_margin_in_all_views():
    row = choices(support=(3, 0))
    borderline = evidence.adjust(row, scores(row, (0.45, 0.9, 0.85)))
    assert not borderline["acoustic"]["supported"] and borderline["text"] == row["text"]
    clear = evidence.adjust(row, scores(row, (0.51, 0.9, 0.85)))
    assert clear["text"] == "hold still" and clear["support"] == [0]


def test_missing_invalid_and_canonical_duplicate_readings_never_decide():
    row = choices()
    with pytest.raises(ValueError, match="Three audio views"):
        evidence.adjust(row, scores(row)[:2])
    for bad in (None, np.nan, -np.inf):
        views = scores(row)
        if bad is None:
            del views[1][" Hold it."]
        else:
            views[1][" Hold it."] = bad
        assert evidence.adjust(row, views) == row
    for alt in ["Hold it!!!", "..."]:
        ambiguous = choices(alt)
        assert evidence.adjust(ambiguous, scores(ambiguous)) == ambiguous
    single = dict(options=["only one"])
    assert evidence.adjust(single, []) == single


def test_decoder_requires_every_token_and_preserves_the_probability_floor(monkeypatch):
    monkeypatch.setitem(
        sys.modules, "faster_whisper.audio", SimpleNamespace(pad_or_trim=lambda x: x)
    )
    reply = SimpleNamespace(text_token_probs=[0.25, 0.0])
    model = SimpleNamespace(
        feature_extractor=lambda y: y,
        encode=lambda feats: feats,
        model=SimpleNamespace(align=lambda *args: [reply]),
    )
    tokenizer = SimpleNamespace(encode=lambda text: [1, 2], sot_sequence=[8])
    x = np.zeros(4800, dtype="f")
    result = evidence._scores(model, tokenizer, x, ["hold it!"])
    assert result[" Hold it."] == pytest.approx((np.log(0.25) + np.log(1e-7)) / 2**0.72)
    for invalid in ([0.5], [np.nan, 0.3]):
        reply.text_token_probs = invalid
        with pytest.raises(ValueError, match="Incomplete token scores"):
            evidence._scores(model, tokenizer, x, ["hold it!"])
    tokenizer.encode = lambda text: list(range(286))
    with pytest.raises(ValueError, match="decoder budget"):
        evidence._scores(model, tokenizer, x, ["hold it!"])


def test_three_real_signal_views_and_per_region_failure_reach_the_translation_task(
    tmp_path, monkeypatch
):
    # A bad region must not poison a reliable neighboring reading.
    source, guide = tmp_path / "source.wav", tmp_path / "voice.wav"
    t = np.arange(SR) / SR
    a = np.sin(2 * np.pi * 900 * t).astype("f") * 0.05
    b = np.sin(2 * np.pi * 320 * t).astype("f") * 0.10
    save_audio(source, np.column_stack((a, a)))
    save_audio(guide, np.column_stack((b, b)))
    clip = dict(
        id="c",
        source=str(source),
        guide=str(guide),
        seconds=0.1,
        reasons=[],
        failures={},
        cues=[dict(key="q", start=0.1, end=0.4), dict(key="bad", start=0.5, end=0.8)],
    )
    original = choices()
    bad = dict(choices("go slower"), key="bad")
    single = dict(key="one", options=["single"])
    task = dict(key="c", entries=[original, bad, single])
    shim = SimpleNamespace(Tokenizer=lambda *args, **kwargs: object())
    monkeypatch.setitem(sys.modules, "faster_whisper.tokenizer", shim)
    monkeypatch.setattr(evidence.whisper, "_windows_dll_path", lambda _: None)
    model = SimpleNamespace(model=SimpleNamespace(is_multilingual=True), hf_tokenizer=None)
    monkeypatch.setattr(evidence.whisper, "_load", lambda *args: model)
    seen = []

    def score(model, tokenizer, y, options):
        if options == bad["options"]:
            raise ValueError("missing token")
        seen.append(y.copy())
        return scores(original)[len(seen) - 1]

    monkeypatch.setattr(evidence, "_scores", score)
    rank = evidence.ranker(None, "cpu", {})
    pending = []

    def run(stage, name, items):
        assert (stage, name) == ("evidence", "english_evidence")
        pending.extend(items)
        (item,) = items
        return {"c": dict(status="ok", seconds=0.2, result=rank(item))}

    evidence.apply([clip], [task], SimpleNamespace(run=run))
    assert [r["key"] for r in pending[0]["rows"]] == ["q", "bad"]
    assert len(seen) == 3 and seen[0].shape == (14400,)
    np.testing.assert_allclose(seen[0], b[4800:19200], atol=1e-7)
    np.testing.assert_allclose(seen[1], evidence.highpass(a, 180.0)[4800:19200], atol=1e-7)
    np.testing.assert_allclose(seen[2], 0.72 * seen[0] + 0.28 * seen[1], atol=1e-7)
    assert task["entries"][0]["text"] == "hold still" and task["entries"][1:] == [bad, single]
    assert clip["seconds"] == pytest.approx(0.3)
    assert clip["reasons"] == ["english_evidence_unavailable"]
    assert clip["english_evidence"][0]["original"] == original
    assert clip["english_evidence"][1]["error"] == "missing token"
    with pytest.raises(ValueError, match="Changed audio"):
        rank(dict(pending[0], guide_sha256="wrong"))
    with pytest.raises(ValueError, match="Invalid region"):
        rank(dict(pending[0], rows=[dict(start=-1, end=30)]))


def test_worker_failure_keeps_the_full_choice_set_and_records_the_error(tmp_path):
    audio = tmp_path / "clip.wav"
    save_audio(audio, np.zeros(4800, dtype="f"))
    clip = dict(
        id="c",
        source=str(audio),
        guide=str(audio),
        seconds=0.0,
        reasons=[],
        failures={},
        cues=[dict(key="q", start=0, end=0.1)],
    )
    task = dict(key="c", entries=[choices()])
    before = deepcopy(task)
    failed = dict(status="failed", seconds=0.6, result=dict(error="no alignment"))
    evidence.apply([clip], [task], SimpleNamespace(run=lambda *args: {"c": failed}))
    assert task == before and clip["seconds"] == 0.6
    assert clip["reasons"] == ["english_evidence_failed"]
    assert clip["failures"]["english_evidence"] == failed["result"]
