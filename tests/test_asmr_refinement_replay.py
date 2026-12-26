"""Counterfactual take selection using only synthetic, pre-scored candidates."""

import json
from copy import deepcopy

import pytest
from scripts.asmr_refinement_replay import replay
from test_remake_continuity import cue, take


@pytest.fixture
def run():
    # At the cutoff the left cue loses its +4 st retry. Both right candidates
    # remain below the cutoff, but continuity now favors the -4 st neighbor.
    left = cue("left", 0, take("a", 0.80, -4), take("b", 0.99, 4, 1))
    right = cue("right", 1, take("c", 0.77, -4), take("d", 0.76, 4, 1))
    rejected = dict(take("e", 0.99), accepted=False)
    rescue = cue("rescue", 23, rejected, take("f", 0.9, index=1))
    clip = dict(id="block1", parent="record1", language="en", cues=[left, right, rescue])
    item = dict(id="record1", cues=[])
    fields = ("id", "strategy", "text", "score", "accepted")
    for row, chosen in zip(clip["cues"], ["b", "d", "f"], strict=True):
        trials = []
        for t in row["candidates"]:
            t["strategy"] = ("direct", "compact")[t["index"]]
            t["text"] = "秘密短句" if t["id"] == "b" else "秘密长句"
            if t["accepted"]:
                t["lead_in"] = {"flag": False}
            trials.append({k: t[k] for k in fields})
        item["cues"].append(
            dict(block=clip["id"], key=row["key"], status="replaced", chosen=chosen, trials=trials)
        )
    clip["cues"].append(dict(key="noise", status="protected", candidates=[]))
    item["cues"].append(
        dict(block=clip["id"], key="noise", status="protected", chosen=None, trials=[])
    )
    config = dict(
        onsets=True, refinement=True, continuity=True, variants=1, retries=1, retry_score=0.8
    )
    return [clip], dict(config=config, items=[item])


def test_budget_and_sequence_effects(run):
    before = deepcopy(run)
    result = replay(*run)
    assert run == before
    serialized = json.dumps(result, ensure_ascii=False, allow_nan=False)
    assert "秘密" not in serialized and "softly" not in serialized
    fields = (
        "requests",
        "eligible",
        "changed_choices",
        "removed_choices",
        "indirect_changes",
        "text_changes",
    )
    expected = {
        "all": (6, 3, 0, 0, 0, 0),
        "rescue": (4, 3, 2, 2, 0, 1),
        "threshold": (5, 3, 2, 1, 1, 1),
        "first": (3, 2, 2, 2, 0, 1),
    }
    for policy, counts in expected.items():
        assert tuple(result[policy][k] for k in fields) == counts, policy
        assert result[policy]["lost_eligible"] == (1 if policy == "first" else 0)


@pytest.mark.parametrize(
    "fault", ["choice", "score", "missing_trial", "missing_candidate", "missing_protected"]
)
def test_reject_mismatched_evidence_even_for_an_unselected_take(run, fault):
    clips, report = run
    recorded = report["items"][0]["cues"][0]
    if fault == "choice":
        recorded["chosen"] = "a"
    elif fault == "score":
        recorded["trials"][0]["score"] -= 0.01
    elif fault == "missing_trial":
        recorded["trials"].pop(0)
    elif fault == "missing_protected":
        report["items"][0]["cues"].pop()
    else:
        clips[0]["cues"][0]["candidates"].pop(0)
    with pytest.raises(ValueError):
        replay(clips, report)
