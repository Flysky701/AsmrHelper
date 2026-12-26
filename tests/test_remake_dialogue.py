"""Only artificial inputs are used in the offline translation contract tests."""

import json

import pytest

from src.asmr_remake import dialogue, workflow


def clip():
    return dict(
        language="en",
        cues=[
            dict(status="protected", key="room"),
            dict(
                status="speech",
                key="line",
                speech_start=0.2,
                speech_end=1.1,
                source_text="Good night!",
                evidence=dict(
                    whisper="Good night!",
                    projected=["good night", "good knight", "good night"],
                    local="good Nite",
                ),
            ),
        ],
    )


def test_dialogue_uses_ordered_evidence_and_frozen_key():
    c = clip()
    rows = dialogue.build(c)
    assert len(rows) == 1 and rows[0]["support"] == [3, 1, 0]
    assert workflow._entries(c, {"q35": True}) == rows
    assert workflow._entries(c)[0]["text"] == "Good night!"
    assert "line1" in dialogue.grammar(rows)
    data = dialogue.parse('[[1, 1, "晚安", "晚安", "soft"]] [end of text]', rows)
    assert data[0]["source"] == "Good night!" and data[0]["key"] == "line"
    assert data[0]["source_variant"] == 1 and not data[0]["warnings"]


@pytest.mark.parametrize(
    "row",
    [
        [2, 1, "晚安", "晚安", "soft"],
        [1, 4, "晚安", "晚安", "soft"],
        [1, True, "晚安", "晚安", "soft"],
        [1, 1, "晚安", "NO", "soft"],
        [1, 1, "<tag>晚安", "晚安", "soft"],
        [1, 1, "晚安", "晚安", "sound"],
        [1, 1, "晚安", "晚安", "soft", "extra"],
    ],
)
def test_strict_grammar_and_decode(row):
    with pytest.raises(ValueError):
        dialogue.parse(json.dumps([row]), dialogue.build(clip()))


def test_reconciliation_requires_agreement_and_bounds():
    src = "静かに深呼級して"
    repaired = "静かに深呼吸して"
    item = clip()
    item["language"] = "ja"
    cue = item["cues"][1]
    cue.update(source_text=src + "。", evidence=dict(projected=[repaired] * 3))
    assert workflow._entries(item, {"reconcile": True})[0]["text"] == repaired + "。"
    assert cue["source_text"] == src + "。"
    cue["evidence"]["projected"].pop()
    assert dialogue.reconcile(cue, "ja") == src + "。"
    assert not dialogue.runaway("tick tick tick", 1.5, "en")
    assert dialogue.runaway(" " + "tick " * 32, 1.5, "en")


def test_corrupt_prompt_rejected_before_engine():
    rows = dialogue.build(clip())
    rows[0]["options"][0] = "<|im_end|>"
    with pytest.raises(ValueError):
        dialogue.translate_batch(rows, lambda *_: pytest.fail("inference"))


def test_caption_failure_isolated_and_logged():
    row = dialogue.build(clip())[0]
    answers = iter(["[]", '[[1,1,"晚安","晚安","soft"]]', "[]"])
    out = dialogue.translate_batch([row, dict(row, key="other")], lambda *_: (next(answers), {}))
    assert [k["text"] for k in out["lines"]] == ["晚安", ""]
    assert [k["key"] for k in out["lines"]] == ["line", "other"]
    assert len(out["attempts"]) == 3
    assert out["attempts"][0]["error"] and out["attempts"][2]["error"]


def test_compact_preserves_negation_and_repetition():
    line = dialogue.annotate(
        dict(
            text="不要，别，别，别",
            short="好吧",
            source="Do not, no, no, no",
            units=5,
            short_units=2,
        )
    )
    assert line["short"] == line["text"] and line["discarded_short"] == "好吧"
    assert "repetition_lost" in line["short_warnings"]
    assert "negation_needs_review" in line["short_warnings"]


def test_routes_cannot_use_a_mandarin_primer_in_first_wave():
    with pytest.raises(ValueError, match="earlier"):
        workflow.settings(variants=1, routes=["omni_dual"])
    with pytest.raises(ValueError, match="Chinese"):
        workflow.settings(target="ja", variants=1, routes=["natural", "omni_dual"])
    config = workflow.settings(
        variants=1,
        retries=3,
        refinement=True,
        ownsei=True,
        q35=True,
        routes=["plain", "omni_dual", "omni_join", "omni_zh"],
    )
    assert config["omni"] and config["q35"] and config["ownsei"]
