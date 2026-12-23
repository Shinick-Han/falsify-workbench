"""Certified enclosures and exact solvers against closed forms and brute force."""
import itertools
import math
import sys
import unittest
from collections import Counter
from fractions import Fraction as F
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'local'))
import paper_stat_math as sm
import stat_exact_core as core
from stat_exact_core import CONSISTENT, INCONSISTENT, NOT_EVALUABLE, QInterval

HALF, NARROW = F(1, 2), F(1, 10 ** 32)


def box(text, decimals=None):
    """Rounding interval of a printed decimal."""
    places = len(text.partition('.')[2]) if decimals is None else decimals
    return QInterval(F(text) - F(1, 2 * 10 ** places), F(text) + F(1, 2 * 10 ** places))


class ElementaryTests(unittest.TestCase):
    def test_enclosures_hold_known_digits(self):
        for name, iv, digits in (
                ('pi', core.pi_iv(), '3.14159265358979323846264338327950288419716939937510'),
                ('e', core.exp_iv(1), '2.71828182845904523536028747135266249775724709369995'),
                ('1/e', core.exp_iv(-1), '0.36787944117144232159552377016146086744581113103176'),
                ('ln2', core.ln_iv(2), '0.69314718055994530941723212145817656807550013436025')):
            with self.subTest(name):
                last = F(1, 10 ** 50)
                self.assertTrue(iv.lo <= F(digits) + last and F(digits) <= iv.hi)
                self.assertLess(iv.width, NARROW)

    def test_sqrt_is_exact_for_squares_and_ln_inverts_exp(self):
        self.assertEqual(core.sqrt_iv(F(9, 4)), QInterval(F(3, 2), F(3, 2)))
        root = core.sqrt_iv(2)
        self.assertTrue(root.lo ** 2 < 2 < root.hi ** 2)
        for x in (F(-73, 10), F(1, 1000), F(40)):
            self.assertTrue(core.ln_iv(core.exp_iv(x)).contains(x))
        for call in (lambda: core.sqrt_iv(-1), lambda: core.ln_iv(0)):
            self.assertRaises(core.NotEvaluableError, call)

    def test_open_ends(self):
        self.assertFalse(QInterval(0, 1, True, False).meets(QInterval(1, 2)))
        self.assertTrue(QInterval(0, 1).meets(QInterval(1, 2)))
        self.assertTrue(QInterval(-math.inf, 2, True, False).contains(F(1)))


class IncompleteFunctionTests(unittest.TestCase):
    def test_dlmf_closed_forms(self):
        e1 = core.exp_iv(-1, 256)
        cases = [
            ('I(1/2,1/2;1/4)=1/3', core.betainc_iv(HALF, HALF, F(1, 4)), QInterval(F(1, 3), F(1, 3))),
            ('I(1/2,1/2;3/4)=2/3', core.betainc_iv(HALF, HALF, F(3, 4)), QInterval(F(2, 3), F(2, 3))),
            ('I(1,10;1/2)', core.betainc_iv(1, 10, HALF), QInterval(F(1023, 1024), F(1023, 1024))),
            ('Q(1,1)=1/e', core.gammaincc_iv(1, 1), e1),
            ('Q(3,1)=5/(2e)', core.gammaincc_iv(3, 1), e1 * F(5, 2))]
        for name, iv, exact in cases:
            with self.subTest(name):
                self.assertTrue(iv.lo <= exact.lo and exact.hi <= iv.hi)
                self.assertLess(iv.width, NARROW)

    def test_ratio_below_its_limit_and_ratio_above_one(self):
        iv = core.betainc_iv(1, HALF, HALF)   # 1 - 1/sqrt(2); the term ratio rises from 3/8 to 1/2
        self.assertTrue((1 - iv.hi) ** 2 <= HALF <= (1 - iv.lo) ** 2)
        self.assertLess(iv.width, NARROW)
        self.assertTrue(core.betainc_iv(1, 10, HALF).contains(F(1023, 1024)))   # the first ratio is 2.75

    def test_erfc_one(self):
        iv = core.gammaincc_iv(HALF, 1)
        self.assertAlmostEqual(float(iv.lo), 0.15729920705028513, delta=1e-16)
        self.assertLess(iv.width, NARROW)

    def test_agrees_with_float_code(self):
        halves = [F(k, 2) for k in (1, 2, 3, 7, 20, 101)]
        for a, b, x in itertools.product(halves, halves, (F(1, 50), F(2, 5), F(9, 10))):
            self.assertAlmostEqual(float(core.betainc_iv(a, b, x).lo), sm.betainc(float(a), float(b), float(x)), delta=1e-10)
        for a, x in itertools.product(halves, (F(1, 50), F(3), F(60))):
            self.assertAlmostEqual(float(core.gammaincc_iv(a, x).lo), sm.gammaincc(float(a), float(x)), delta=1e-10)

    def test_far_tail_is_bounded_and_short_budget_raises(self):
        far = core.gammaincc_iv(HALF, 11250)
        self.assertTrue(far.lo == 0 and far.hi < NARROW)
        self.assertRaises(core.BudgetExceeded, core.betainc_iv, 5, 5, HALF, 128, 20)
        self.assertRaises(core.NotEvaluableError, core.betainc_iv, F(1, 3), 1, HALF)


class PValueTests(unittest.TestCase):
    def test_matches_float_p_values(self):
        for kind, stat, df1, df2 in (('z', '1.96', None, None), ('t', '2.10', 28, None), ('chi2', '3.84', 1, None),
                                     ('F', '1.20', 2, 45)):
            iv = core.nhst_p_iv(kind, F(stat), df1, df2)
            self.assertAlmostEqual(float(iv.lo), sm.stat_pvalue(kind, float(stat), df1, df2), delta=1e-12)
            self.assertLess(iv.width, NARROW)
        r = core.nhst_p_iv('r', F(3, 10), 38)   # same p as t = r*sqrt(df/(1-r^2))
        self.assertAlmostEqual(float(r.lo), sm.stat_pvalue('t', 0.3 * math.sqrt(38 / 0.91), 38), delta=1e-12)

    def test_tails_keep_the_sign(self):
        two = core.nhst_p_iv('z', F(2))
        self.assertTrue(core.nhst_p_iv('z', F(2), tail='right').meets(two * HALF))
        self.assertTrue(core.nhst_p_iv('z', F(-2), tail='right').meets(1 - two * HALF))
        self.assertTrue(core.nhst_p_iv('z', F(2), tail='left').meets(1 - two * HALF))
        self.assertTrue(core.nhst_p_iv('z', F(-2), tail='left').meets(two * HALF))
        crossing = core.nhst_p_iv('t', QInterval(-1, F(1, 2)), 10)
        self.assertEqual(crossing.hi, 1)
        self.assertAlmostEqual(float(crossing.lo), sm.stat_pvalue('t', 1.0, 10), delta=1e-12)

    def test_right_tail_statistics_are_never_halved(self):
        self.assertEqual(core.nhst_p_iv('chi2', F(384, 100), 1, tail='right'), core.nhst_p_iv('chi2', F(384, 100), 1))
        self.assertRaises(core.NotEvaluableError, core.nhst_p_iv, 'chi2', F(4), 1, tail='left')
        self.assertRaises(core.NotEvaluableError, core.nhst_p_iv, 't', F(2), F(173, 10))

    def test_unbounded_statistic_and_undecidable_equality(self):
        p = core.nhst_p_iv('z', QInterval(3, math.inf))
        self.assertTrue(p.lo == 0 and float(p.hi) < 0.003)
        # 1/3 is the exact p; no finite precision separates it from an open bound at 1/3.
        self.assertRaises(core.BudgetExceeded, core.decide_p,
                          lambda bits: (core.betainc_iv(HALF, HALF, F(1, 4), bits),) * 2, QInterval(0, F(1, 3), True, False))

    def test_adjusted_p(self):
        p = QInterval(F(1, 50), F(1, 50))
        self.assertEqual(core.bonferroni_iv(p, 3), QInterval(F(3, 50), F(3, 50)))
        self.assertEqual(core.bonferroni_iv(p, 80).hi, 1)
        self.assertTrue(core.sidak_iv(p, 3).contains(1 - F(49, 50) ** 3))


class ContingencyTests(unittest.TestCase):
    def test_fisher_fractions(self):
        self.assertEqual(core.fisher_exact_2x2_exact(0, 100, 100, 100)[0], F(2, math.comb(200, 100)))
        self.assertEqual(core.fisher_exact_2x2_exact(8, 10, 2, 10)[0], F(1063, 46189))
        for n1, n2 in ((4, 5), (6, 3)):
            for a, c in itertools.product(range(n1 + 1), range(n2 + 1)):
                m = a + c
                weight = {x: math.comb(n1, x) * math.comb(n2, m - x) for x in range(max(0, m - n2), min(n1, m) + 1)}
                total = sum(weight.values())
                expected = tuple(F(sum(w for x, w in weight.items() if keep(x, w)), total) for keep in (
                    lambda x, w: w <= weight[a], lambda x, w: x <= a, lambda x, w: x >= a))
                self.assertEqual(core.fisher_exact_2x2_exact(a, n1, c, n2), expected)

    def test_only_the_state_count_is_bounded(self):
        self.assertAlmostEqual(float(core.fisher_exact_2x2_exact(1, 10 ** 6, 3, 10 ** 6)[0]), 0.625, delta=1e-5)
        self.assertRaises(core.BudgetExceeded, core.fisher_exact_2x2_exact, 30000, 60000, 30000, 60000)

    def test_fixed_reference_arm_and_named_test(self):
        table = (24, 100, 10, 100)
        self.assertEqual(core.ratio_2x2(*table, 'OR'), F(24 * 90, 76 * 10))
        for text, status in (('2.84', CONSISTENT), ('0.35', INCONSISTENT)):
            self.assertEqual(core.verify_contingency_2x2(*table, measure='OR', estimate=box(text))['status'], status)
        # Fisher 0.0136, Pearson 0.0083, Yates 0.0140
        for p, method, status in (('0.008', None, CONSISTENT), ('0.008', 'fisher', INCONSISTENT), ('0.014', 'yates', CONSISTENT),
                                  ('0.004', 'pearson', INCONSISTENT)):
            for tail in ('two', 'right') if method != 'fisher' else ('two',):
                with self.subTest(p=p, method=method, tail=tail):
                    self.assertEqual(core.verify_contingency_2x2(*table, p=box(p), p_method=method, tail=tail)['p'], status)
        _, left, right = core.fisher_exact_2x2_exact(*table)
        for tail, value in (('left', left), ('right', right)):
            found = core.verify_contingency_2x2(*table, p=QInterval(value, value), p_method='fisher', tail=tail)
            self.assertEqual(found['status'], CONSISTENT)

    def test_haldane_is_opt_in_and_budget_blocks_a_mismatch(self):
        zero = (0, 20, 8, 20)
        self.assertEqual(core.ratio_2x2(*zero, 'OR'), 0)
        self.assertEqual(core.ratio_2x2(*zero, 'OR', haldane=True), F(25, 41 * 17))
        self.assertEqual(core.ratio_2x2(3, 10, 0, 10, 'RR'), math.inf)
        big = (30000, 60000, 30000, 60000)
        self.assertEqual(core.verify_contingency_2x2(*big, p=box('0.010'))['p'], NOT_EVALUABLE)
        self.assertEqual(core.verify_contingency_2x2(*big, p=box('0.010'), p_method='pearson')['p'], INCONSISTENT)


def _multisets(n, a, b):
    return list(itertools.combinations_with_replacement(range(a, b + 1), n))


def _variance(values):
    n = len(values)
    return F(n * sum(v * v for v in values) - sum(values) ** 2, n * (n - 1))


class GrimmerTests(unittest.TestCase):
    def test_variance_bounds_match_brute_force(self):
        for n, a, b in ((2, 0, 3), (3, -1, 3), (4, 1, 4), (5, 0, 3)):
            by_sum = {}
            for values in _multisets(n, a, b):
                by_sum.setdefault(sum(values), []).append(_variance(values))
            for lo, hi in itertools.combinations_with_replacement(range(n * a, n * b + 1), 2):
                seen = [v for s in range(lo, hi + 1) for v in by_sum[s]]
                self.assertEqual(core.sprite_exact_sd_bounds(n, a, b, lo, hi), (min(seen), max(seen)), (n, a, b, lo, hi))

    def test_reachable_state_counts(self):
        self.assertEqual([core._SquareSums(3, 3 * n, 9 * n).states(n) for n in range(2, 8)], [10, 20, 34, 52, 74, 100])

    def test_every_reported_pair_matches_brute_force(self):
        n, a, b = 4, 1, 4
        samples = [(F(sum(v), n), _variance(v)) for v in _multisets(n, a, b)]
        verdicts = Counter()
        for m, s in itertools.product(range(100, 401, 25), range(0, 180, 3)):
            mean, sd = box(f'{m / 100:.2f}'), box(f'{s / 100:.2f}')
            low, high = max(sd.lo, F(0)) ** 2, sd.hi ** 2
            possible = any(mean.contains(mu) and low <= var <= high for mu, var in samples)
            found = core.verify_grim_grimmer(mean, sd, n, a, b)
            self.assertEqual(found['status'], CONSISTENT if possible else INCONSISTENT, (m, s))
            verdicts[found['status']] += 1
            if possible:
                self._check_witness(found['witness'], mean, low, high, (n, a, b))
        self.assertGreater(min(verdicts.values()), 10)

    def _check_witness(self, values, mean, low, high, scale):
        n, a, b = scale
        self.assertTrue(len(values) == n and a <= min(values) and max(values) <= b)
        self.assertTrue(mean.contains(F(sum(values), n)) and low <= _variance(values) <= high)

    def test_long_search_keeps_a_valid_witness(self):
        mean, sd = box('3.45'), box('1.23')
        found = core.verify_grim_grimmer(mean, sd, 120, 1, 7)
        self._check_witness(found['witness'], mean, sd.lo ** 2, sd.hi ** 2, (120, 1, 7))

    def test_items_and_scale_mode(self):
        def check(mean, sd, mode):
            return core.verify_grim_grimmer(box(mean), box(sd), 3, 0, 2, items=2, scale_mode=mode)['status']
        # Item sums 0, 1, 4: mean 5/3 and SD 2.082 as sums, 0.833 and 1.041 as item means.
        self.assertEqual([check('1.67', '2.08', 'sum'), check('0.83', '1.04', 'item_mean')], [CONSISTENT] * 2)
        self.assertEqual([check('1.67', '1.04', 'sum'), check('0.83', '2.08', 'item_mean')], [INCONSISTENT] * 2)

    def test_budget_is_not_a_mismatch(self):
        found = core.verify_grim_grimmer(box('4.00'), box('2.00'), 10, 1, 7, max_bit_ops=1)
        self.assertEqual((found['status'], found['reason']), (NOT_EVALUABLE, 'dp_budget'))
        self.assertEqual(core.verify_grim_grimmer(box('4.00'), box('3.50'), 10, 1, 7, max_bit_ops=1)['status'], INCONSISTENT)


class RationalSolverTests(unittest.TestCase):
    def test_ratio_uses_each_variable_once(self):
        self.assertEqual(core.bound_ratio_interval(QInterval(1, 2), QInterval(1, 2)), QInterval(F(1, 3), F(2, 3)))
        self.assertRaises(core.NotEvaluableError, core.bound_ratio_interval, QInterval(0, 0), QInterval(0, 0))

    def test_count_share(self):
        three, twenty = core.as_interval(3), core.as_interval(20)
        self.assertEqual(core.verify_count_share(three, box('0.15'), total=twenty)['status'], CONSISTENT)
        self.assertEqual(core.verify_count_share(three, box('0.20'), total=twenty)['status'], INCONSISTENT)
        self.assertEqual(core.verify_count_share(three, box('0.15'), rest=core.as_interval(17))['witness'], (3, 17))
        # The path reaches 1/2 at 1.5 and 1.5, which are not counts.
        found = core.verify_count_share(QInterval(1, 2), core.as_interval(HALF), rest=QInterval(1, 2))
        self.assertEqual((found['status'], found['witness']), (NOT_EVALUABLE, (F(3, 2), F(3, 2))))

    def test_unbounded_operands_are_not_evaluable(self):
        more = QInterval(3, math.inf, False)
        for call in (lambda: core.verify_count_share(more, box('0.5'), total=core.as_interval(9)),
                     lambda: core.verify_count_share(core.as_interval(1), box('0.5'), rest=more),
                     lambda: core.verify_table_subtotal([more, more], box('9')),
                     lambda: core.verify_grim_grimmer(QInterval(-math.inf, 4), None, 10, 1, 7)):
            self.assertRaises(core.NotEvaluableError, call)
        self.assertEqual(core.verify_table_subtotal([core.as_interval(1)] * 2, more)['status'], INCONSISTENT)

    def test_table_subtotal(self):
        parts = [box('1.2'), box('2.3')]
        for total, status in (('3.5', CONSISTENT), ('3.6', CONSISTENT), ('3.7', INCONSISTENT)):
            found = core.verify_table_subtotal(parts, box(total))
            self.assertEqual(found['status'], status)
            if status == CONSISTENT:
                self.assertTrue(box(total).contains(sum(found['witness'])))

    def test_non_monotone_expression(self):
        def f(x):
            return x * (1 - x)
        unit = [QInterval(0, 1)]
        found = core.verify_expression(f, unit, core.as_interval(F(1, 4)))
        self.assertEqual((found['status'], found['witness']), (CONSISTENT, (HALF,)))
        self.assertEqual(core.verify_expression(f, unit, QInterval(F(3, 10), 1))['status'], INCONSISTENT)
        # The enclosure still overlaps just above the maximum: neither a witness nor a disproof.
        self.assertEqual(core.verify_expression(f, unit, core.as_interval(F(1, 4) + F(1, 10 ** 9)))['status'], NOT_EVALUABLE)
        crossing = core.verify_expression(lambda x: x * x, [QInterval(0, 2)], core.as_interval(2))
        self.assertEqual(crossing['status'], CONSISTENT)
        self.assertTrue(f(F(1, 2)) == F(1, 4) and crossing['witness'][0][0] ** 2 < 2 < crossing['witness'][1][0] ** 2)

    def test_pole_is_not_a_crossing(self):
        found = core.verify_expression(lambda x: 1 / x, [QInterval(-1, 1)], core.as_interval(0), max_splits=8)
        self.assertEqual(found['status'], NOT_EVALUABLE)


class ClopperPearsonTests(unittest.TestCase):
    def test_exact_boundaries(self):
        limit = core.clopper_pearson_one_sided
        for k, n, bound, inside in ((0, 59, .05, True), (0, 58, .05, False), (0, 149, .02, True), (0, 148, .02, False),
                                    (1, 93, .05, True), (1, 92, .05, False), (2, 124, .05, True), (2, 123, .05, False)):
            self.assertEqual(limit(k, n, side='upper') <= bound, inside, (k, n))
        for k, n, inside in ((96, 100, True), (95, 100, False), (142, 150, True), (141, 150, False)):
            self.assertEqual(limit(k, n) >= .90, inside, (k, n))
        self.assertAlmostEqual(limit(0, 59, side='upper'), 1 - .05 ** (1 / 59), delta=1e-11)
        self.assertEqual((limit(0, 9), limit(9, 9, side='upper')), (0.0, 1.0))

    def test_large_n_and_symmetry(self):
        limit = core.clopper_pearson_one_sided
        self.assertAlmostEqual(limit(0, 5000, side='upper'), -math.expm1(math.log(.05) / 5000), delta=1e-11)
        self.assertAlmostEqual(limit(5, 1000, side='upper'), 1 - limit(995, 1000), delta=1e-10)
        self.assertAlmostEqual(limit(5, 1001, side='upper'), limit(5, 1000, side='upper'), delta=2e-5)
        self.assertRaises(ValueError, limit, 5, 4)


if __name__ == '__main__':
    unittest.main()
