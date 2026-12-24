"""Offline checks for the diagnostic calibration gap."""
from __future__ import annotations

from collections import Counter
import contextlib
import io
import json
from pathlib import Path
import sys
import tempfile
import unittest

EVAL_DIR = Path(__file__).resolve().parent
if str(EVAL_DIR) not in sys.path:
    sys.path.insert(0, str(EVAL_DIR))

import calibration_gap as cg  # noqa: E402

FOUR = (('prose', 'L1'), ('table', 'L1'), ('prose', 'L3'), ('table', 'L3'))


def rows(arm, surface, level, total, hits, family='D1', papers=10):
    return [{'findingType': family, 'surface': surface, 'difficulty': level, 'paperId': f'{arm}{index % papers}',
             'detected': int(index < hits)} for index in range(total)]


def strata_rows(arm, totals, hits):
    return [row for (surface, level), total, hit in zip(FOUR, totals, hits) for row in rows(arm, surface, level, total, hit)]


def estimate(natural, synthetic, **options):
    return cg.estimate_calibration_gap(natural, synthetic, **{'resamples': 20, **options})


def cell(surface, level='L1', family='numeric_math'):
    return family, surface, level


class CodebookTests(unittest.TestCase):
    def test_natural_key_fields_map_to_the_eighty_cells(self):
        cases = [('D1', 'prose', 'numeric_math'), ('MATH', 'prose', 'numeric_math'), ('ALGO', 'prose', 'numeric_math'),
                 ('D3', 'prose', 'method_logic'), ('TERM', 'prose', 'method_logic'), ('OMISSION', 'prose', 'method_logic'),
                 ('D2', 'citation', 'reference_citation'), ('D4', 'figure', 'visual_other'), ('D4-2', 'supplement', 'visual_other'),
                 ('D4-9', 'table', 'visual_other'), ('OTHER', 'prose', 'visual_other')]
        for code, surface, family in cases:
            self.assertEqual(cg.cell_of({'findingType': code, 'surface': surface, 'difficulty': 'L1'}), (family, surface, 'L1'))
        self.assertEqual((len(cg.CELLS), len(set(cg.CELLS))), (80, 80))
        self.assertEqual({column for columns in map(cg._columns, cg.CELLS) for column in columns}, set(range(11)))

    def test_surfaces_match_the_natural_key_builder(self):
        source = (EVAL_DIR / 'natural_key_builder.py').read_text(encoding='utf-8')
        block = source[source.index('SURFACE_KIND = {'):source.index('_SURFACE_RULES')]
        self.assertEqual({name for name in cg.SURFACES if f"'{name}':" in block}, set(cg.SURFACES))
        self.assertEqual(block.count("': '"), len(cg.SURFACES))

    def test_aliases(self):
        for name, surface in (('Methods', 'prose'), ('caption', 'figure'), ('uri', 'citation'), ('appendix', 'supplement')):
            row = cg.normalize_observation({'family': 'd1', 'surface': name, 'level': 'l2', 'paperHash': 'x', 'detected': True})
            self.assertEqual(row, {'paper': 'x', 'cell': cell(surface, 'L2'), 'detected': 1})

    def test_unknown_values_leave_every_denominator(self):
        natural = [*rows('n', 'prose', 'L1', 12, 6), *rows('n', 'prose', 'L1', 4, 4, family='D9')]
        synthetic = [*rows('s', 'prose', 'L1', 20, 10), *rows('s', 'margin', 'L1', 5, 5)]
        report = estimate(natural, synthetic)
        self.assertEqual((report['nNat'], report['nSyn'], report['rHatNat']), (12, 20, 0.5))
        self.assertEqual(report['unknownCount'], {'natural': 4, 'synthetic': 5})
        self.assertEqual(report['excludedUnknownMass'], {'natural': 0.25, 'synthetic': 0.2})

    def test_unusable_observations_are_errors(self):
        for change, message in (({'detected': 0.5}, 'detected'), ({'detected': None}, 'detected'), ({'paperId': ''}, 'paperId')):
            with self.assertRaisesRegex(ValueError, message):
                estimate([{**rows('n', 'prose', 'L1', 1, 1)[0], **change}], [])


class ModelTests(unittest.TestCase):
    def test_ridge_solves_its_score_equations(self):
        counts = Counter({cell('prose'): 40, cell('table'): 30, cell('figure', 'L4', 'visual_other'): 25, cell('citation', 'L2', 'method_logic'): 9})
        hits = Counter({cell('prose'): 31, cell('table'): 9, cell('figure', 'L4', 'visual_other'): 25, cell('citation', 'L2', 'method_logic'): 0})
        beta = cg.fit_ridge(counts, hits)
        for column in range(cg.PARAMETERS):
            score = sum(hits[key] - counts[key] * cg._probability(beta, key) for key in counts if column in cg._columns(key))
            self.assertAlmostEqual(score, cg.RIDGE * beta[column] if column else 0.0, places=6)

    def test_the_intercept_is_not_clamped(self):
        counts = Counter({cell('prose'): 10 ** 7})
        self.assertLess(cg.fit_ridge(counts, Counter({cell('prose'): 1}))[0], -16)

    def test_large_separated_cells_converge(self):
        counts = Counter({key: 20000 for key in cg.CELLS[::7]})
        hits = Counter({key: 20000 * (index % 2) for index, key in enumerate(cg.CELLS[::7])})
        beta = cg.fit_ridge(counts, hits)
        fitted = sum(counts[key] * cg._probability(beta, key) for key in counts)
        self.assertAlmostEqual(fitted, sum(hits.values()), places=3)

    def test_overdispersion_uses_only_cells_that_can_show_it(self):
        p_hat = {cell('prose'): 0.5, cell('table'): 0.2, cell('figure'): 1.0}
        single = Counter({cell('prose'): 1, cell('figure'): 9})
        self.assertEqual(cg._overdispersion(single, Counter({cell('prose'): 1, cell('figure'): 9}), p_hat), 0.05)
        counts, hits = Counter({cell('prose'): 10, cell('table'): 1}), Counter({cell('prose'): 9, cell('table'): 1})
        self.assertAlmostEqual(cg._overdispersion(counts, hits, p_hat), (16 / 2.5 - 1) / 9)
        self.assertEqual(cg._overdispersion(counts, Counter({cell('prose'): 5}), p_hat), 0.01)

    def test_shrinkage_and_support(self):
        counts, hits = Counter({cell('prose'): 10, cell('table'): 10}), Counter({cell('prose'): 9, cell('table'): 2})
        model = cg.fit_synthetic(counts, hits)
        kappa = (1 - model['rhoHat']) / model['rhoHat']
        self.assertAlmostEqual(model['rTilde'][cell('prose')], (9 + kappa * model['pHat'][cell('prose')]) / (10 + kappa))
        self.assertEqual(model['rTilde'][cell('figure')], model['pHat'][cell('figure')])
        table = estimate(rows('n', 'prose', 'L1', 12, 6), [*rows('s', 'prose', 'L1', 10, 9), *rows('s', 'table', 'L1', 10, 2)])['cells']
        self.assertEqual([row['surface'] for row in table if row['supported']], ['prose', 'table'])


class TargetTests(unittest.TestCase):
    NATURAL = Counter({cell(*key): 25 for key in FOUR})
    HITS = Counter({cell(*key): 12 for key in FOUR})

    def test_d4_counterexample_keeps_each_estimate_in_its_own_bounds(self):
        synthetic = Counter(dict(zip((cell(*key) for key in FOUR), (40, 40, 160, 160))))
        recall = {**dict.fromkeys(cg.CELLS, 0.5), **dict(zip((cell(*key) for key in FOUR), (0.8, 0.8, 0.2, 0.2)))}
        model = {'pHat': recall, 'rTilde': recall}
        cellwise = cg.unshrunk_target(self.NATURAL, self.HITS, synthetic, model)
        self.assertAlmostEqual(cellwise['rCalUnshrunk'], 0.50)
        self.assertEqual(cellwise['worstCaseRecallBounds'], [cellwise['rCalUnshrunk']] * 2)
        shrunk = cg.shrunk_target(self.NATURAL, self.HITS, synthetic, model, cg.choose_scheme(self.NATURAL))
        self.assertAlmostEqual(shrunk['rCalShrunk'], 0.47)
        self.assertEqual(shrunk['shrunkRecallBounds'], [shrunk['rCalShrunk']] * 2)

    def test_d4_counterexample_end_to_end(self):
        report = estimate(strata_rows('n', (25,) * 4, (12, 13, 12, 13)), strata_rows('s', (40, 40, 160, 160), (32, 32, 32, 32)))
        cellwise, shrunk = report['unshrunkNaturalTarget'], report['shrunkStratumTarget']
        # The ridge penalty pulls the fitted recalls of 0.8 and 0.2 slightly together.
        self.assertAlmostEqual(cellwise['rCalUnshrunk'], 0.50, delta=0.011)
        self.assertAlmostEqual(shrunk['rCalShrunk'], 0.47, delta=0.011)
        self.assertEqual(cellwise['worstCaseRecallBounds'], [cellwise['rCalUnshrunk']] * 2)
        self.assertEqual(shrunk['shrunkRecallBounds'], [shrunk['rCalShrunk']] * 2)
        self.assertAlmostEqual(shrunk['deltaHatShrunk'], shrunk['rCalShrunk'] - 0.5)

    def test_balanced_four_hundred_have_full_effective_size(self):
        report = estimate(strata_rows('n', (25,) * 4, (12,) * 4), strata_rows('s', (100,) * 4, (80, 60, 40, 20)))
        self.assertEqual(report['shrunkStratumTarget']['nEff'], 400.0)
        self.assertEqual(report['unshrunkNaturalTarget']['nEffCell'], 400.0)
        self.assertIsNone(report['suppressedReason'])

    def test_low_effective_size_suppresses_only_the_shrunk_estimate(self):
        report = estimate(strata_rows('n', (70, 10, 10, 10), (30, 5, 5, 5)), strata_rows('s', (4, 132, 132, 132), (2, 60, 60, 60)))
        shrunk = report['shrunkStratumTarget']
        self.assertLess(shrunk['nEff'], 200)
        self.assertEqual((shrunk['rCalShrunk'], shrunk['deltaHatShrunk'], report['deltaHatShrunkCi95']), (None, None, None))
        self.assertIsNone(shrunk['shrunkRecallBounds'])
        self.assertEqual((report['suppressedReason'], report['rHatNat']), ('low_effective_sample_size', 0.45))
        self.assertIsNotNone(report['unshrunkNaturalTarget']['rCalUnshrunk'])
        self.assertIsNotNone(report['deltaHatUnshrunkCi95'])

    def test_unsupported_mass_survives_stratum_merging(self):
        natural = [*rows('n', 'prose', 'L1', 70, 35), *rows('n', 'supplement', 'L1', 30, 10)]
        synthetic = [*rows('s', 'prose', 'L1', 60, 45), *rows('s', 'table', 'L1', 60, 20)]
        report = estimate(natural, synthetic, paired_diffs=[{'family': 'D1', 'surface': 'prose', 'level': 'L1', 'diff': 0.4}])
        self.assertEqual(report['shrunkStratumTarget']['stratification'], 'overall')
        target, base = report['unshrunkNaturalTarget'], 0.7 * next(row['rTilde'] for row in report['cells'] if row['nNat'] == 70)
        self.assertAlmostEqual(target['unsupportedMass'], 0.3)
        for name, expected in (('worstCaseRecallBounds', (base, base + 0.3)), ('worstCaseGapBounds', (base - 0.45, base - 0.15))):
            for value, bound in zip(target[name], expected):
                self.assertAlmostEqual(value, bound)
        for value, bound in zip(report['worstCasePairedDiffBounds'], (0.28 - 0.3, 0.28 + 0.3)):
            self.assertAlmostEqual(value, bound)
        self.assertTrue(base <= target['rCalUnshrunk'] <= base + 0.3)

    def test_wholly_unsupported_natural_mix(self):
        report = estimate(rows('n', 'figure', 'L4', 12, 3, family='D4-1'), rows('s', 'prose', 'L1', 20, 10))
        target = report['unshrunkNaturalTarget']
        self.assertEqual((target['unsupportedMass'], target['nEffCell'], target['worstCaseRecallBounds']), (1.0, None, [0.0, 1.0]))
        self.assertEqual(target['worstCaseGapBounds'], [-0.25, 0.75])
        self.assertTrue(0 < target['rCalUnshrunk'] < 1)

    def test_empty_synthetic_stratum_uses_the_ridge_prediction(self):
        model = cg.fit_synthetic(Counter({cell('prose'): 20}), Counter({cell('prose'): 15}))
        model = {**model, 'pHat': {key: 0.1 * (1 + cg.LEVELS.index(key[2])) for key in cg.CELLS}}
        natural = Counter({cell('prose'): 10, cell('table', 'L1'): 6, cell('table', 'L3'): 4})
        target = cg.shrunk_target(natural, Counter(), Counter({cell('prose'): 20}), model, 'surface')
        empty = next(row for row in target['strata'] if row['stratum'] == 'table_figure')
        self.assertAlmostEqual(empty['rTilde'], 0.6 * 0.1 + 0.4 * 0.3)
        low, high = target['shrunkRecallBounds']
        self.assertAlmostEqual(high - low, empty['weight'])
        self.assertTrue(low <= target['rCalShrunk'] <= high)
        target = cg.shrunk_target(Counter({cell('prose'): 10}), Counter(), Counter({cell('prose'): 20}), model, 'surface')
        self.assertAlmostEqual(next(row for row in target['strata'] if row['stratum'] == 'table_figure')['rTilde'], 0.25)

    def test_strata_merge_level_before_surface(self):
        for counts, scheme in (((10, 10, 10, 10), 'level_surface'), ((10, 10, 9, 10), 'surface'), ((30, 9, 30, 0), 'overall')):
            natural = Counter(dict(zip((cell(*key) for key in FOUR), counts)))
            self.assertEqual(cg.choose_scheme(natural), scheme, counts)

    def test_family_marginals_need_twenty_defects(self):
        natural = [*rows('n', 'prose', 'L1', 20, 10), *rows('n', 'prose', 'L1', 19, 10, family='D3')]
        report = estimate(natural, rows('s', 'prose', 'L1', 20, 12))
        self.assertEqual(list(report['marginalByFamily']), ['numeric_math'])
        self.assertEqual(report['marginalByFamily']['numeric_math']['rHatNat'], 0.5)


class DegenerateTests(unittest.TestCase):
    NATURAL = rows('n', 'prose', 'L1', 12, 6)
    SYNTHETIC = rows('s', 'prose', 'L1', 20, 10)

    def test_uniform_synthetic_outcomes_skip_the_fit(self):
        for hits, name in ((0, 'all_zero'), (20, 'all_one')):
            report = estimate(self.NATURAL, rows('s', 'prose', 'L1', 20, hits))
            self.assertEqual((report['degenerateSynthetic'], report['rhoHat']), (name, 0.01))
            self.assertEqual({row['rTilde'] for row in report['cells']}, {hits / 20})
            self.assertEqual(report['unshrunkNaturalTarget']['rCalUnshrunk'], hits / 20)

    def test_no_synthetic_data(self):
        report = estimate(self.NATURAL, [], external_weights=[{'family': 'D1', 'surface': 'prose', 'level': 'L1', 'weight': 1}])
        self.assertEqual((report['suppressedReason'], report['rHatNat']), ('no_synthetic_data', 0.5))
        self.assertIsNone(report['unshrunkNaturalTarget']['rCalUnshrunk'])
        self.assertIsNone(report['shrunkStratumTarget']['rCalShrunk'])
        self.assertIsNone(report['deltaHatUnshrunkCi95'])
        self.assertIsNone(report['externalWeightTarget']['thetaHatDiff'])
        self.assertEqual({row['rTilde'] for row in report['cells']}, {None})

    def test_no_natural_data_keeps_the_synthetic_table(self):
        weights = [{'family': 'D1', 'surface': 'prose', 'level': 'L1', 'weight': 1}]
        report = estimate([], self.SYNTHETIC, external_weights=weights, paired_diffs=[])
        self.assertEqual((report['suppressedReason'], report['rHatNat'], report['rHatNatCi95']), ('no_natural_data', None, None))
        self.assertEqual(set(report['unshrunkNaturalTarget'].values()), {None})
        self.assertIsNone(report['shrunkStratumTarget']['rCalShrunk'])
        self.assertIsNone(report['externalWeightTarget']['thetaHatDiff'])
        self.assertIsNone(report['worstCasePairedDiffBounds'])
        self.assertIsNotNone(report['cells'][0]['rTilde'])

    def test_every_report_is_diagnostic_only(self):
        for natural, synthetic in ((self.NATURAL, self.SYNTHETIC), ([], self.SYNTHETIC), (self.NATURAL, []), ([], [])):
            report = estimate(natural, synthetic)
            self.assertEqual((report['schema'], report['diagnosticOnly'], report['promotionGateEligible']),
                             ('falsify.calibration-gap.v1', True, False))


class IntervalTests(unittest.TestCase):
    NATURAL = strata_rows('n', (25,) * 4, (12, 13, 12, 13))
    SYNTHETIC = strata_rows('s', (40, 40, 160, 160), (32, 32, 32, 32))

    def test_intervals_are_repeatable_and_ordered(self):
        first, second = (estimate(self.NATURAL, self.SYNTHETIC, resamples=200) for _ in range(2))
        self.assertEqual(first, second)
        for name in ('rHatNatCi95', 'deltaHatShrunkCi95', 'deltaHatUnshrunkCi95'):
            low, high = first[name]
            self.assertLess(low, high)
        self.assertEqual(cg.RESAMPLES, 2000)

    def test_one_paper_gives_no_interval(self):
        report = estimate(rows('n', 'prose', 'L1', 12, 6, papers=1), self.SYNTHETIC)
        self.assertEqual({report[name] for name in ('rHatNatCi95', 'deltaHatShrunkCi95', 'deltaHatUnshrunkCi95')}, {None})
        report = estimate(self.NATURAL, rows('s', 'prose', 'L1', 12, 6, papers=1))
        self.assertIsNotNone(report['rHatNatCi95'])
        self.assertIsNone(report['deltaHatUnshrunkCi95'])

    def test_a_paper_in_both_arms_is_drawn_once_for_both(self):
        shared = {name: [{'paper': name}] for name in 'abcd'}
        for seed in range(20):
            natural, synthetic = cg._redraw(shared, {**shared, 'z': [{'paper': 'z'}]}, cg.random.Random(seed))
            self.assertEqual(Counter(row['paper'] for row in synthetic if row['paper'] != 'z'), Counter(row['paper'] for row in natural))


class ExternalWeightTests(unittest.TestCase):
    NATURAL = rows('n', 'prose', 'L1', 12, 6)
    SYNTHETIC = rows('s', 'prose', 'L1', 20, 14)

    @staticmethod
    def weights(*pairs):
        return [{'family': 'D1', 'surface': surface, 'level': 'L1', 'weight': weight} for surface, weight in pairs]

    def test_difference_estimator(self):
        report = estimate(self.NATURAL, self.SYNTHETIC, external_weights=self.weights(('prose', 0.6), ('table', 0.4)))
        recall = {row['surface']: row['rTilde'] for row in report['cells'] if row['family'] == 'numeric_math' and row['level'] == 'L1'}
        target = report['externalWeightTarget']
        self.assertAlmostEqual(target['thetaHatDiff'], 0.5 - recall['prose'] + 0.6 * recall['prose'] + 0.4 * recall['table'])
        self.assertAlmostEqual(target['externalUnsupportedMass'], 0.4)
        self.assertEqual(target['ciCondition'], 'conditional_on_fixed_external_weights')
        self.assertEqual(len(target['thetaHatDiffCi95']), 2)

    def test_invalid_weights_and_diffs(self):
        for pairs in ([('prose', 0.9)], [('prose', 1.5), ('table', -0.5)], [('prose', float('nan'))]):
            with self.assertRaisesRegex(ValueError, 'sum to 1'):
                estimate(self.NATURAL, self.SYNTHETIC, external_weights=self.weights(*pairs))
        with self.assertRaisesRegex(ValueError, 'one known cell'):
            estimate(self.NATURAL, self.SYNTHETIC, external_weights=self.weights(('prose', 0.5), ('text', 0.5)))
        for diffs in ([], [{'family': 'D1', 'surface': 'prose', 'level': 'L1', 'diff': 1.2}]):
            with self.assertRaisesRegex(ValueError, 'paired diffs'):
                estimate(self.NATURAL, self.SYNTHETIC, paired_diffs=diffs)


class CommandLineTests(unittest.TestCase):
    def test_report_is_written_and_bad_input_is_reported(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            (root / 'n.json').write_text(json.dumps(rows('n', 'prose', 'L1', 4, 2, papers=1)), encoding='utf-8')
            (root / 's.jsonl').write_text('\n'.join(map(json.dumps, rows('s', 'prose', 'L1', 4, 2))), encoding='utf-8')
            (root / 'w.json').write_text('[]', encoding='utf-8')
            argv = ['--natural', str(root / 'n.json'), '--synthetic', str(root / 's.jsonl')]
            out, err = io.StringIO(), io.StringIO()
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                codes = cg.main([*argv, '--out', str(root / 'r.json')]), cg.main([*argv, '--external-weights', str(root / 'w.json')])
            self.assertEqual(codes, (0, 2))
            self.assertEqual(json.loads(out.getvalue()), json.loads((root / 'r.json').read_text(encoding='utf-8')))
            self.assertIn('sum to 1', err.getvalue())


if __name__ == '__main__':
    unittest.main()
