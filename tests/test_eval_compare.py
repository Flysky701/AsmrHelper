"""Regression tests for a masked, clustered comparison with missing labels."""

import pytest

from src.asmr_eval.compare import (
    chinese_scope, collapse_pcm, grouped, stats, tags_distance, take,
)


def obs(label, score, case=1, window="a", clip="same"):
    return dict(
        group=case, window=window, electric=label, tone=-1, pcm_sha256=clip,
        official_phase_vocoder=score,
    )


def test_pooled_predictions_do_not_supply_missing_ratings_or_fake_pairs():
    rows = [
        obs(3, .5), obs(0, .5), obs(2, .1), obs(-1, .8),
        obs(2, None), obs(0, float("nan")), obs(3, .2, 2), obs(0, .8, 2, "b"),
    ]
    result, groups = grouped(rows, "electric", "official_phase_vocoder", [1, 2])
    assert result["n_total"] == 8 and result["n_scored"] == 5
    assert result["n_unrated"] == 1 and result["n_positive"] == 3
    assert (result["hits"], result["false_alerts"]) == (1, 2)
    assert result["pairs"] == 3 and result["model_tie"] == 1
    assert result["agree"] == result["opposite"] == 1
    assert result["concordance"] == result["group_macro"] == .5
    assert groups[1]["concordance"] is None and result["groups_with_comparisons"] == 1
    assert stats([obs(0, .2)], "electric", "official_phase_vocoder")["auroc"] is None


def test_paired_repeats_are_not_independent_votes():
    data = [obs(3, .5), obs(1, .5), obs(-1, .5), obs(0, .5, window="b")]
    unique = collapse_pcm(data)
    assert [row["electric"] for row in unique] == [2, 0]
    assert all(row["tone"] == -1 for row in unique)
    assert data[0]["electric"] == 3
    with pytest.raises(ValueError, match="Repeated observation"):
        take([{"id": "dup"}, {"id": "dup"}])


def test_language_selection_and_unusable_tags():
    assert all(chinese_scope({"group": n}) for n in (1, 2, 3, 6))
    assert not chinese_scope({"group": 4})
    assert [chinese_scope({"group": 5, "track": i}) for i in range(4)] == [True, True, False, False]
    assert tags_distance([], ["absent"]) is None
    assert tags_distance(["Whisper ", "whisper"], [" whisper", "soft"]) == .5
