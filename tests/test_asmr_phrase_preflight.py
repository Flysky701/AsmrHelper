import unittest
from scripts.asmr_phrase_preflight import preflight, protection_envelope, summarize


def item():
    return dict(frames=1000, rights=True, context=True, positions=[130, 180, 650],
                protected=[(0, 100)], events=[(400, 600)], units=[
                    dict(slot=[100, 400], speech=[140, 340], meaning=True, natural=[301, 280, 230]),
                    dict(slot=[600, 950], speech=[650, 900], meaning=True, natural=[340])])


class PhraseTests(unittest.TestCase):
    def test_half_open_guards_and_native_placement(self):
        self.assertEqual(preflight(item()), ('developable', [], [(140, 370), (610, 950)]))

    def test_conflict_has_priority(self):
        row = item()
        row.update(context=False, events=[(399, 600)])
        row['units'][0]['natural'] = []
        status, reasons, plan = preflight(row)
        self.assertEqual(status, 'protection_conflict')
        self.assertEqual(reasons, ['context', 'no_native_evidence', 'protected_overlap'])
        self.assertFalse(plan)

    def test_no_partial_plan_or_rate_correction(self):
        for durations in ([], [351], [124]):
            row = item()
            row['units'][1]['natural'] = durations
            status, _, plan = preflight(row)
            self.assertEqual((status, plan), ('unresolved', []))

    def test_separate_duration_limit(self):
        row = item()
        row['units'][0].update(speech=[140, 240], natural=[201])
        self.assertIn('no_native_fit', preflight(row)[1])
        row['units'][0]['natural'] = [200]
        self.assertEqual(preflight(row)[0], 'developable')

    def test_unknown_not_approval(self):
        for missing in ('context', 'rights', 'events'):
            row = item()
            del row[missing]
            self.assertEqual(preflight(row)[0], 'unresolved')
        row = item()
        row['units'][0]['meaning'] = None
        self.assertEqual(preflight(row)[1], ['meaning'])

    def test_no_speech_denominator_and_missing_anchors(self):
        row = item()
        row['positions'] = [400, 650]
        self.assertEqual(preflight(row)[1], ['coverage'])
        counts = summarize([item(), row, dict(frames=100, units=[], control=True),
                            dict(frames=100, units=[])])
        self.assertEqual(counts['total'], 4)
        self.assertEqual(counts['categories'], dict(developable=1, unresolved=2,
                                                   protection_conflict=0, control=1))

    def test_margin_only_repair_keeps_the_original_conflict(self):
        row = item()
        row['events'] = [(398, 600), (101, 105)]
        u = row['units'][0]
        new = protection_envelope(1000, u['slot'], u['speech'], row['events'],
                                  placement=(120, 380), positions=row['positions'])
        self.assertEqual(new, (105, 398))
        self.assertEqual(preflight(row)[0], 'protection_conflict')
        u['slot'] = new
        row['context'] = None
        self.assertEqual(preflight(row)[2], [])

    def test_never_cut_existing_content(self):
        for guards, placement, points in [
                (None, None, []), ([(200, 205)], None, []),
                ([(355, 360)], (150, 356), []), ([(390, 410)], None, [390])]:
            result = protection_envelope(500, (100, 400), (140, 340), guards,
                                         placement=placement, positions=points)
            self.assertIsNone(result)
