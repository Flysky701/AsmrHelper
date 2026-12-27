import unittest

import numpy as np

from scripts.asmr_listen_context import pause_budget, review_excerpt


class ContextTest(unittest.TestCase):
    def test_contiguous_only_and_partial_protection(self):
        quiet = np.ones(14, dtype=bool)
        quiet[10] = False
        result = pause_budget((0, 140), (50, 90), 10, quiet, [(31, 32)], 30, 63)
        self.assertEqual(result, dict(pre=10, post=10, span=60,
                                      over_fit=False, duration_mismatch=True))
        self.assertTrue(quiet[3])

    def test_two_limits_and_unaligned_neighbors(self):
        quiet = np.ones(20, dtype=bool)
        result = pause_budget((1, 199), (20, 120), 10, quiet, [], 96, 192)
        self.assertEqual(result['span'], 180)
        self.assertTrue(result['over_fit'])
        self.assertFalse(result['duration_mismatch'])
        with self.assertRaises(ValueError):
            pause_budget((0, 200), (19, 120), 10, quiet, [], 96, 192)

    def setUp(self):
        self.x = np.zeros((200, 2), np.float32)
        self.y = self.x.copy()
        self.y[79, 0] = 0.25

    def check(self, waves, **kwargs):
        opts = dict(context_confirmed=True, comfort_confirmed=True, meaning_confirmed=True)
        return review_excerpt(self.x, waves, [(60, 120)], [(130, 150)],
                              [75], **(opts | kwargs))

    def test_common_truncation_vs_unverified_source_context(self):
        self.assertEqual(self.check([self.y[:-1], self.y[:-1]]), ['media_alignment'])
        self.assertEqual(self.check([self.y], context_confirmed=None), ['context_unconfirmed'])
        self.assertEqual(self.check([self.y], excluded=True), ['excluded'])
        self.assertEqual(self.check([self.y]), [])

    def test_shared_changes_in_one_ear_and_passthrough(self):
        self.y[149, 1] = .01
        self.assertEqual(self.check([self.y, self.y]), ['outside_changed', 'protected_changed'])
        self.assertEqual(self.check([self.x]), ['unchanged_replacement'])

    def test_anchor_and_guard_edges(self):
        self.assertEqual(review_excerpt(self.x, [self.y], [(60, 120)], [(119, 125)], [120],
                         context_confirmed=True, comfort_confirmed=False, meaning_confirmed=None),
                         ['comfort_unconfirmed', 'meaning_unconfirmed', 'protected_overlap',
                          'speech_coverage'])
