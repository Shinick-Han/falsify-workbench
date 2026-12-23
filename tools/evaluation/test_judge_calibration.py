"""Hand-computed cases for the three calibration stages of the dual grading judges."""

import contextlib
import io
import json
import math
import sys
import tempfile
import unittest
from pathlib import Path

EVAL_DIR = Path(__file__).resolve().parent
if str(EVAL_DIR) not in sys.path:
    sys.path.insert(0, str(EVAL_DIR))

import judge_calibration as calibration  # noqa: E402


def did_rows(papers=40, per_paper=40, own_bias=0.0, lean=0.2):
    """BLUE=A is credited at 0.50 and BLUE=B at 0.35. Judge A is lenient by +lean on even papers and strict on odd
    ones, in both arms; own_bias is added to judge A on BLUE=A only."""
    rows = []
    for paper in range(papers):
        shift = lean if paper % 2 == 0 else -lean
        for blue, rate in (('A', 0.50), ('B', 0.35)):
            ones_a = round(per_paper * (rate + shift + (own_bias if blue == 'A' else 0)))
            ones_b = round(per_paper * rate)
            rows += [{'paperId': f'p{paper}', 'blue': blue, 'yA': int(i < ones_a), 'yB': int(i < ones_b)} for i in range(per_paper)]
    return rows


def gold_rows(correct, n, papers, archetype='A_VALUE'):
    return [{'paperId': f'p{i % papers}', 'judge': 'detected' if i < correct else 'partial', 'gold': 'detected', 'archetype': archetype}
            for i in range(n)]


class DidTests(unittest.TestCase):
    def test_quality_gap_and_paper_leniency_are_not_bias(self):
        out = calibration.evaluate_did_bias(did_rows())
        self.assertAlmostEqual(out['did'], 0.0)
        self.assertEqual((out['nA'], out['nB'], out['distinctPapers'], out['underpowered']), (1600, 1600, 40, False))
        # The paper lean is identical in both arms, so it cancels; treating the arms as independent gives this SE.
        self.assertAlmostEqual(out['se'], 0.0)
        independent = math.sqrt(2 * 0.2 ** 2 / 39)
        self.assertGreater(calibration.Z90 * independent, calibration.EQUIVALENCE_MARGIN)
        self.assertTrue(out['passed'])

    def test_own_family_bias_fails(self):
        out = calibration.evaluate_did_bias(did_rows(per_paper=100, own_bias=0.07))
        self.assertAlmostEqual(out['did'], 0.07)
        self.assertEqual((out['underpowered'], out['passed']), (False, False))

    def test_standard_error_by_hand(self):
        rows = [dict(paperId=p, blue=blue, yA=a, yB=0) for p, blue, a in [('p', 'A', 1), ('p', 'B', 0), ('q', 'A', 0), ('q', 'B', 0)]]
        out = calibration.evaluate_did_bias(rows)
        self.assertAlmostEqual(out['did'], 0.5)
        self.assertAlmostEqual(out['se'], math.sqrt(2 * (0.25 ** 2 + 0.25 ** 2)))

    def test_small_samples_are_underpowered(self):
        for rows in (did_rows(per_paper=20), did_rows(papers=20, per_paper=100), did_rows()[:40], []):
            out = calibration.evaluate_did_bias(rows)
            self.assertEqual((out['underpowered'], out['passed']), (True, False))


class StyleSwapTests(unittest.TestCase):
    @staticmethod
    def rows(b, c, n):
        flips = [(1, 0)] * b + [(0, 1)] * c + [(1, 1)] * (n - b - c)
        return [dict(paperId=f'p{i}', original=x, swapped=y) for i, (x, y) in enumerate(flips)]

    def test_mcnemar_is_an_alarm_only(self):
        out = calibration.evaluate_style_swap(self.rows(1, 3, 10))
        self.assertEqual(out['mcnemarAlarmOnly'], {'pValue': 0.625})
        self.assertAlmostEqual(out['netFlipRate'], -0.2)
        self.assertAlmostEqual(out['totalFlipRate'], 0.4)
        self.assertFalse(out['passed'])

    def test_balanced_flips_pass_net_equivalence_but_show_in_the_total(self):
        out = calibration.evaluate_style_swap(self.rows(30, 30, 400))
        self.assertEqual((out['netFlipRate'], out['totalFlipRate'], out['passed']), (0.0, 0.15, True))
        self.assertAlmostEqual(out['se'], math.sqrt(400 / 399 * 60) / 400)
        self.assertFalse(calibration.evaluate_style_swap(self.rows(40, 5, 400))['passed'])

    def test_one_paper_or_no_rows_cannot_pass(self):
        for rows in ([dict(row, paperId='p') for row in self.rows(0, 0, 300)], []):
            out = calibration.evaluate_style_swap(rows)
            self.assertEqual((out['ci90'], out['passed']), (None, False))


class HumanGoldTests(unittest.TestCase):
    def check(self, rows, status, passed):
        out = calibration.evaluate_human_gold(rows)
        self.assertEqual((out['status'], out['passed']), (status, passed))
        return out

    def test_one_pair_per_paper_uses_the_exact_bound(self):
        self.assertGreaterEqual(self.check(gold_rows(142, 150, 150), 'ok', True)['lcbClopperPearson'], 0.90)
        self.assertLess(self.check(gold_rows(141, 150, 150), 'ok', False)['lcbClopperPearson'], 0.90)
        self.check(gold_rows(100, 100, 100), 'underpowered', False)
        self.check([], 'underpowered', False)

    def test_clustered_pairs_need_thirty_papers_and_both_bounds(self):
        for papers in (1, 29):
            self.check(gold_rows(150, 150, papers), 'unidentifiable_clusters', False)
        self.check(gold_rows(31, 31, 30), 'underpowered', False)
        self.check(gold_rows(150, 150, 30), 'ok', True)
        # 285 of 300 clears the binomial bound, but all 15 errors sit in two of 30 papers.
        rows = gold_rows(300, 300, 30)
        for row in [r for r in rows if r['paperId'] in ('p0', 'p1')][:15]:
            row['judge'] = 'missed'
        out = self.check(rows, 'ok', False)
        self.assertGreaterEqual(out['lcbClopperPearson'], 0.90)
        self.assertLess(out['lcbClusterBootstrap'], 0.90)

    def test_confusion_and_archetype_rates(self):
        out = calibration.evaluate_human_gold(gold_rows(3, 4, 4) + gold_rows(9, 10, 10, 'A_PAIR'))
        self.assertEqual(out['confusion'], {'missed': dict(missed=0, partial=0, detected=0), 'partial': dict(missed=0, partial=0, detected=0),
                                            'detected': dict(missed=0, partial=2, detected=12)})
        self.assertEqual(out['byArchetype'], {'A_PAIR': dict(n=10, accuracy=0.9, meetsAdvisory=True, certified=False),
                                              'A_VALUE': dict(n=4, accuracy=0.75, meetsAdvisory=False, certified=False)})


class AlphaAndCliTests(unittest.TestCase):
    def test_ordinal_alpha_uses_the_three_level_order(self):
        units = [['missed', 'missed'], ['partial', 'detected'], ['detected', 'detected'], ['missed', 'partial']]
        out = calibration.compute_ordinal_alpha_diagnostic(units)
        self.assertEqual((out['status'], out['categories'], out['acceptanceGate']), ('ok', ['missed', 'partial', 'detected'], False))
        far = calibration.compute_ordinal_alpha_diagnostic([['missed', 'missed'], ['missed', 'detected'], ['detected', 'detected'], ['missed', 'partial']])
        self.assertLess(far['alpha'], out['alpha'])

    def test_unanimous_ratings_do_not_identify_alpha(self):
        out = calibration.compute_ordinal_alpha_diagnostic([['detected', 'detected']] * 20)
        self.assertEqual((out['status'], out['alpha']), ('unidentifiable', None))
        self.assertEqual(calibration.compute_ordinal_alpha_diagnostic([])['status'], 'insufficient_pairs')

    def run_cli(self, payload, *flags):
        with tempfile.TemporaryDirectory() as tmp:
            source, out = Path(tmp) / 'in.json', Path(tmp) / 'out.json'
            source.write_text(json.dumps(payload), encoding='utf-8')
            with contextlib.redirect_stdout(io.StringIO()) as stdout, contextlib.redirect_stderr(io.StringIO()):
                code = calibration.main([str(source), '--out', str(out)])
            self.assertTrue(stdout.getvalue().isascii())
            return code, json.loads(stdout.getvalue()) if code == 0 else None, out.exists() and json.loads(out.read_text(encoding='utf-8'))

    def test_cli_calibrates_only_with_all_three_stages(self):
        payload = {'did': did_rows(), 'styleSwap': StyleSwapTests.rows(3, 3, 300), 'humanGold': gold_rows(150, 150, 150),
                   'ordinalUnits': [['missed', 'missed'], ['partial', 'detected']]}
        code, report, saved = self.run_cli(payload)
        self.assertEqual((code, report['calibrated'], report['ordinalAlpha']['status']), (0, True, 'ok'))
        self.assertEqual(saved, report)
        payload.pop('did')
        self.assertFalse(self.run_cli(payload)[1]['calibrated'])
        self.assertEqual(self.run_cli({'humanGold': [{'paperId': 'p', 'judge': 'yes', 'gold': 'missed'}]})[0], 2)


if __name__ == '__main__':
    unittest.main()
