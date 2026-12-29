import io
import json
import unittest

from scripts.asmr_trial_coverage import summarize


HEADER = "cue,start_s,end_s,audio,placed_start_s,placed_end_s,review\n"
ROWS = (
    ",0,0.2,original_gap,,,\n"
    "x,0.2,0.7,zh_trial,0.25,0.65,local_note\n"
    "y,0.7,0.9,original_unclear,,,\n"
    ",0.9,1,original_gap,,,\n"
)


def audit(body=ROWS, *, frames=100, rate=100, header=HEADER):
    return summarize(io.StringIO(header + body), frames=frames, sample_rate=rate)


class TrialCoverageTests(unittest.TestCase):
    def test_placements_are_distinct_from_windows_and_cues(self):
        counts = audit()
        self.assertEqual(counts, dict(sample_rate=100, frames=100, cues=2, inserted=1,
                                      retained=1, cue_frames=70, gap_frames=30,
                                      edit_frames=50, retained_cue_frames=20, placed_frames=40))
        self.assertNotIn("local_note", json.dumps(counts))

    def test_round_each_boundary_once_at_source_rate(self):
        rows = ("a,0,0.000021,zh_trial,0,0.000021,\n"
                "b,0.000021,0.000063,zh_trial,0.000021,0.000063,\n")
        counts = audit(rows, frames=3, rate=48000)
        self.assertEqual((counts["placed_frames"], counts["gap_frames"]), (3, 0))

    def test_original_only_and_no_dialogue(self):
        kept = audit("a,0,1,original_acoustic_check,,,\n")
        self.assertEqual((kept["retained"], kept["edit_frames"]), (1, 0))
        gaps = audit(",0,1,original_gap,,,\n")
        self.assertEqual((gaps["cues"], gaps["placed_frames"]), (0, 0))

    def test_reject_incomplete_or_overlapping_timeline(self):
        for rows in ("", ROWS.replace("x,0.2", "x,0.19"), ROWS.replace("x,0.2", "x,0.21"),
                     ROWS.replace("0.9,1,", "0.9,0.99,"), ROWS.replace("y,0.7", "x,0.7")):
            with self.subTest(rows=rows), self.assertRaises(ValueError):
                audit(rows)

    def test_reject_impossible_or_missing_placement(self):
        for pair in ("0.19,0.65", "0.25,0.71", "0.25,0.25", "0.65,0.25", ",", "nan,0.6"):
            with self.subTest(pair=pair), self.assertRaises(ValueError):
                audit(ROWS.replace("0.25,0.65", pair))

    def test_reject_ambiguous_status_or_invalid_fields(self):
        for rows in (ROWS.replace("zh_trial", "pending"), ROWS.replace("x,0.2", ",0.2"),
                     ROWS.replace("unclear,,,", "unclear,0.7,0.8,"),
                     ROWS.replace(",0,0.2", "z,0,0.2"), "x,0,1,zh_trial\n"):
            with self.subTest(rows=rows), self.assertRaises(ValueError):
                audit(rows)
        with self.assertRaises(ValueError):
            audit(header=HEADER.replace("review", "cue"))
        with self.assertRaises(ValueError):
            audit(rate=0)
