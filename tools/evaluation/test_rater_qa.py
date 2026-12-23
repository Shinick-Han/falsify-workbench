"""Rater qualification, sentinel test, double rating and refutation audit."""
from __future__ import annotations

from contextlib import redirect_stdout
import io
import json
from pathlib import Path
import sys
import tempfile
import unittest

EVAL_DIR = Path(__file__).resolve().parent
if str(EVAL_DIR) not in sys.path:
    sys.path.insert(0, str(EVAL_DIR))

import adjudication_loop as loop  # noqa: E402
import adjudication_swap as swap  # noqa: E402
import rater_qa as mod  # noqa: E402

REAL, SPIN, GOLD, FP = swap.CATEGORY_IDS


def _records(counts, papers=20):
    """Double ratings from {(first, second): count}, spread over papers."""
    pairs = [pair for pair, count in counts.items() for _ in range(count)]
    return [{'paperHash': f'p{i % papers}', 'ratings': list(pair)} for i, pair in enumerate(pairs)]


class QualificationTests(unittest.TestCase):
    def test_96_passes_and_95_fails(self):
        gold = {f'i{i}': {'answer': 'yes', 'questionKind': 'VALUE_PAIR' if i % 2 else 'METHOD_STATED'} for i in range(100)}
        for correct, passed in ((96, True), (95, False)):
            result = mod.evaluate_qualification({f'i{i}': 'yes' for i in range(correct)}, gold)
            self.assertEqual((result['passed'], result['errors']), (passed, 100 - correct))
            self.assertEqual(result['lcb95'] >= 0.91, passed)
        self.assertEqual(result['byKind']['VALUE_PAIR'], {'n': 50, 'correct': 47, 'accuracy': 0.94})
        self.assertAlmostEqual(mod.evaluate_qualification({f'i{i}': 'yes' for i in range(96)}, gold)['lcb95'], 0.910804, places=6)
        with self.assertRaisesRegex(swap.AdjudicationError, 'qualification_needs_100_items'):
            mod.evaluate_qualification({}, {'i0': gold['i0']})


class SentinelTests(unittest.TestCase):
    def test_decisions(self):
        right, wrong = {'correct': True}, {'correct': False}
        self.assertEqual(mod.sentinel_sprt([right] * 10)['decision'], 'pass')
        self.assertEqual(mod.sentinel_sprt([right] * 9)['decision'], 'continue')
        self.assertEqual(mod.sentinel_sprt([wrong] * 2)['decision'], 'continue')
        alert = mod.sentinel_sprt([wrong] * 3 + [right] * 50)
        self.assertEqual((alert['decision'], alert['used']), ('alert_degraded', 3))

    def test_recycled_sentinels_of_a_mixed_batch_are_skipped(self):
        pool = [{'clusterId': f'{i:016x}', 'paperHash': 'a', 'pageIndex': i, 'locationLabel': '', 'canonicalQuote': f'q {i}',
                 'claim': f'c {i}', 'defectType': 'D1', 'agreementRatio': 1.0, 'codeVerifyConflict': False,
                 'championPresent': False, 'challengerPresent': False} for i in range(30)]
        known = [{'paperHash': 'a', 'pageIndex': 1, 'canonicalQuote': f'known {i}', 'claim': 'c', 'defectType': 'D1',
                  'sentinelExpected': FP} for i in range(4)]
        first = loop.sample_weekly_batch(pool, sentinels=known, seed='w1')['samplingMeta']
        meta = loop.sample_weekly_batch(pool, sentinels=known, seed='w2', prior_meta=[first])['samplingMeta']
        verdicts = [{'itemId': key, 'verdict': REAL if row['recycled'] else FP} for key, row in meta['items'].items()]
        result = mod.sentinel_sprt(mod.sentinel_outcomes(verdicts, meta))
        self.assertEqual((result['used'], result['recycledSkipped']), (1, 2))
        self.assertLess(result['llr'], 0)


class DoubleRatingTests(unittest.TestCase):
    def test_hand_computed_kappa_and_category_agreement(self):
        result = mod.evaluate_double_rating(_records({('a', 'a'): 60, ('b', 'b'): 30, ('a', 'b'): 6, ('b', 'a'): 4}))
        # Chance agreement 0.66 * 0.64 + 0.34 * 0.36 = 0.5448.
        self.assertAlmostEqual(result['kappa'], (0.9 - 0.5448) / (1 - 0.5448))
        self.assertAlmostEqual(result['alpha'], 0.7815, places=3)
        self.assertEqual((result['rawAgreement'], result['status'], result['passed']), (0.9, 'ok', True))
        self.assertAlmostEqual(result['byCategory']['a']['positive'], 120 / 130)
        self.assertAlmostEqual(result['byCategory']['a']['negative'], 60 / 70)
        self.assertTrue(0.6 <= result['kappaLcb95'] < result['kappa'])

    def test_too_few_or_too_different_ratings_fail(self):
        few = mod.evaluate_double_rating(_records({('a', 'a'): 50, ('b', 'b'): 49}))
        self.assertEqual((few['status'], few['passed']), ('insufficient_n', False))
        self.assertFalse(mod.evaluate_double_rating(_records({('a', 'a'): 50, ('b', 'b'): 30, ('a', 'b'): 20}))['passed'])

    def test_degenerate_kappa_is_not_a_pass(self):
        one_paper = _records({('a', 'a'): 60, ('b', 'b'): 60}, papers=1)
        for records in (_records({('a', 'a'): 200}), one_paper, []):
            result = mod.evaluate_double_rating(records)
            self.assertEqual((result['kappa'], result['status'], result['passed']), (None, 'unidentifiable', False))


class AuditTests(unittest.TestCase):
    def test_smallest_audits_that_pass(self):
        for wrong, n in ((0, 59), (1, 93), (2, 124)):
            for size, passed in ((n, True), (n - 1, False)):
                flags = [False] * (size - wrong) + [True] * wrong
                result = mod.evaluate_refutation_audit({'DENOMINATOR': flags})
                self.assertEqual(result['passed'], passed, (wrong, size))
        mixed = mod.evaluate_refutation_audit({'DENOMINATOR': [False] * 59, 'VALUE_SUPPORT': [True, True]})
        self.assertEqual({kind: (row['passed'], row['sprt']['decision']) for kind, row in mixed['byKind'].items()},
                         {'DENOMINATOR': (True, 'pass'), 'VALUE_SUPPORT': (False, 'alert_degraded')})
        self.assertFalse(mixed['passed'] or mod.evaluate_refutation_audit({})['passed'])

    def test_audit_reads_the_probability_queue_by_kind(self):
        base = {'isSentinel': False, 'autoRefuted': True, 'refuteKind': 'DENOMINATOR', 'queue': 'probability'}
        items = {'a': base, 'b': base, 'c': {**base, 'queue': 'purposive'}, 'd': {**base, 'autoRefuted': False},
                 'e': {**base, 'refuteKind': 'VALUE_SUPPORT'}}
        verdicts = [{'itemId': key, 'verdict': verdict} for key, verdict in zip('abcde', (FP, SPIN, REAL, REAL, FP))]
        self.assertEqual(mod.audited_refutations(verdicts, {'items': items}),
                         {'DENOMINATOR': [False, True], 'VALUE_SUPPORT': [False]})

    def test_rogan_gladen_band(self):
        band = mod.rogan_gladen_sensitivity(0.8)
        self.assertAlmostEqual(band['low'], 0.7 / 0.88)
        self.assertAlmostEqual(band['high'], 0.79 / 0.84)
        with self.assertRaisesRegex(swap.AdjudicationError, 'rater_no_better_than_chance'):
            mod.rogan_gladen_sensitivity(0.8, sens_range=(0.1, 0.9))


class CliTests(unittest.TestCase):
    def test_commands(self):
        gold = {f'i{i}': {'answer': 'yes', 'questionKind': 'VALUE_PAIR'} for i in range(100)}
        meta = {'items': {'s': {'isSentinel': True, 'sentinelExpected': FP}}}
        files = {'gold': gold, 'responses': dict.fromkeys(gold, 'yes'), 'records': _records({('a', 'a'): 60, ('b', 'b'): 60}),
                 'verdicts': [{'itemId': 's', 'verdict': FP}], 'meta': meta}
        with tempfile.TemporaryDirectory() as tmp:
            for name, payload in files.items():
                (Path(tmp) / name).write_text(json.dumps(payload), encoding='utf-8')
            for command, names, key, expected in [
                    ('qualification', ('responses', 'gold'), 'passed', True), ('sentinel-sprt', ('verdicts', 'meta'), 'used', 1),
                    ('double-rating', ('records',), 'passed', True), ('refutation-audit', ('verdicts', 'meta'), 'passed', False)]:
                argv = [part for name in names for part in (f'--{name}', str(Path(tmp) / name))]
                self.assertEqual(self.run_cli(command, *argv)[key], expected)
        self.assertEqual(self.run_cli('rogan-gladen', '--observed', '0.8')['kind'], 'sensitivity_band')

    def run_cli(self, *argv):
        out = io.StringIO()
        with redirect_stdout(out):
            self.assertEqual(mod.main(list(argv)), 0, out.getvalue())
        return json.loads(out.getvalue())


if __name__ == '__main__':
    unittest.main()
