"""Span-locked proofs: catalogs, printed numbers, scope and excuses."""
import math
import sys
import unittest
from fractions import Fraction as F
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'local'))
from hosted_runtime.numeric_proof import (CONDITIONAL, PROVEN, build_proof_catalog, evaluate_span_locked_proof,
                                          lex_numeric_tokens, parse_token_preimage, token_preimages)
from stat_exact_core import CONSISTENT, NOT_EVALUABLE, NotEvaluableError, QInterval


def raws(text):
    return [raw for _, _, raw in lex_numeric_tokens(text)]


class Paper:
    """One segment; numbers are named by their text, or (text, k) for the k-th copy."""

    def __init__(self, text, delivered=None):
        self.segments = [dict(id='s', label='l', text=text)]
        self.delivered = delivered
        self.catalog = build_proof_catalog(self.segments, delivered)

    def number(self, name):
        text, k = name if isinstance(name, tuple) else (name, 0)
        return [e['refId'] for e in self.catalog['numericCatalog'] if e['raw'] == text][k]

    def clause(self, text):
        return next(e['refId'] for e in self.catalog['clauseCatalog'] if e['text'] == text)

    def prove(self, template, scope=(), excuse=(), **slots):
        bindings = {k: [self.number(x) for x in v] if isinstance(v, list) else self.number(v) for k, v in slots.items()}
        return self.evaluate(dict(templateId=template, bindings=bindings, scopeRefIds=list(map(self.clause, scope)),
                                  excuseRefIds=list(map(self.clause, excuse))))

    def evaluate(self, spec):
        return evaluate_span_locked_proof(spec, self.catalog, self.segments, self.delivered)


class CatalogTests(unittest.TestCase):
    def test_whole_tokens(self):
        for text, expected in (
                ('−1.20e−3% <0.001', ['−1.20e−3%', '<0.001']), ('1–3 and 1-3', ['1', '3', '1', '3']),
                ('x = -0.5 (−4)', ['-0.5', '−4']), ('1,234 1,234,567.8 0,05', ['1,234', '1,234,567.8', '0,05']),
                ('F(2,45) = 3.1', ['2', '45', '3.1']), ('1.2 × 10−3, 5×10⁻³', ['1.2 × 10−3', '5×10⁻³']),
                ('χ2(1) = 3.84, COVID-19, v1.2.3', ['1', '3.84', '19']), ('ends 12.5. Next', ['12.5'])):
            with self.subTest(text):
                self.assertEqual(raws(text), expected)

    def test_only_delivered_spans_get_ids(self):
        text = 'A 0.23 B 0.23. Unadjusted.'
        whole = Paper(text).catalog
        self.assertEqual([e['start'] for e in whole['numericCatalog']], [2, 9])
        self.assertEqual(len({e['refId'] for e in whole['numericCatalog']}), 2)
        part = Paper(text, {'s': [(0, 6)]}).catalog
        self.assertEqual([e['start'] for e in part['numericCatalog']], [2])
        self.assertEqual(part['clauseCatalog'], [])
        self.assertEqual(Paper(text, {'s': [(0, 4)]}).catalog['numericCatalog'], [])   # cuts through 0.23
        self.assertEqual(Paper(text, {}).catalog, dict(numericCatalog=[], clauseCatalog=[]))

    def test_clauses_without_numbers_and_ambiguous_comma(self):
        catalog = Paper('Rates were unadjusted; Bonferroni was used, except mortality.\nN = 1,234 vs. Group B').catalog
        texts = [e['text'] for e in catalog['clauseCatalog']]
        for text in ('Rates were unadjusted', 'Bonferroni was used', 'N = 1,234 vs. Group B'):
            self.assertIn(text, texts)
        self.assertEqual(catalog['numericCatalog'][0]['readings'], ['1234', '1.234'])

    def test_line_wrap_is_not_a_row(self):
        texts = [e['text'] for e in Paper('we saw t(28) =\n2.10 here\nRow A 1 2\nRow B 3 4').catalog['clauseCatalog']]
        self.assertEqual(texts, ['we saw t(28) =\n2.10 here', 'Row A 1 2', 'Row B 3 4'])


class PreimageTests(unittest.TestCase):
    def test_domains_and_relations(self):
        for raw, domain, expected in (
                ('<0.001', 'p_value', QInterval(0, F(1, 1000), True, False)), ('< 2', 'z', QInterval(-math.inf, 2, True, False)),
                ('≤ 2', 'chi2', QInterval(0, 2)), ('>0.05', 'p_value', QInterval(F(1, 20), 1, False, True)),
                ('20', 'count', QInterval(20, 20)), ('15%', 'share', QInterval(F(145, 1000), F(155, 1000))),
                ('−1.20e−3', 'diff', QInterval(F(-1205, 10 ** 6), F(-1195, 10 ** 6))),
                ('0.000', 'p_value', QInterval(0, F(1, 2000)))):
            with self.subTest(raw):
                self.assertEqual(parse_token_preimage(raw, domain), expected)
        self.assertEqual(parse_token_preimage('2.5', 't', 'exact'), QInterval(F(5, 2), F(5, 2)))

    def test_readings(self):
        self.assertEqual([float(iv.lo + iv.hi) / 2 for iv in token_preimages('1,234', 'mean')], [1234, 1.234])
        self.assertEqual(token_preimages('1,234', 'count'), [QInterval(1234, 1234)])
        self.assertEqual(len(token_preimages('0.5', 'share')), 2)
        for raw, domain in (('~5', 'mean'), ('2.5', 'count'), ('−1', 'sd'), ('1.2', 'p_value'), ('5%', 'z'), ('1 2', 'z')):
            self.assertRaises(NotEvaluableError, token_preimages, raw, domain)


class BindingTests(unittest.TestCase):
    def test_bad_references_are_not_evaluable(self):
        paper = Paper('Overall 3/20 (25%) responded.')
        good = dict(count=paper.number('3'), total=paper.number('20'), share=paper.number('25%'))
        for bindings, scope in ((dict(good, count='nt0000000000'), []), (dict(good, total=good['count']), []),
                                (dict(good, extra=good['count']), []), (dict(count=good['count']), []),
                                (dict(good, share=[good['share']]), []), ([], []), (good, ['cl0000000000'])):
            result = paper.evaluate(dict(templateId='count_share', bindings=bindings, scopeRefIds=scope))
            self.assertEqual(result['decision'], NOT_EVALUABLE)
            self.assertTrue(result['reason'].startswith('INVALID_BINDING'), result['reason'])
        spec = dict(templateId='count_share', bindings=good)
        self.assertEqual(paper.evaluate(spec)['decision'], PROVEN)
        paper.segments[0]['text'] = 'Overall 4/20 (25%) responded.'
        self.assertTrue(paper.evaluate(spec)['reason'].startswith('INVALID_BINDING'))
        self.assertNotIn('proofDigest', paper.evaluate(spec))


class ScopeTests(unittest.TestCase):
    def test_cross_arm_share_is_never_proven(self):
        paper = Paper('Group A 3/20 (15%), Group B 4/20 (20%)')
        for scope in ((), ('Group A 3/20 (15%)',), ('Group A 3/20 (15%), Group B 4/20 (20%)',)):
            result = paper.prove('count_share', scope, count='3', total='20', share='20%')
            self.assertEqual((result['decision'], result['excuseHint']['kind']), (CONDITIONAL, 'scope'))
        self.assertEqual(paper.prove('count_share', count='3', total='20', share='15%')['decision'], CONSISTENT)

    def test_one_arm_is_proven_only_with_its_clause(self):
        paper = Paper('Group A 3/20 (25%), Group B 4/20 (20%)')
        slots = dict(count='3', total='20', share='25%')
        self.assertEqual(paper.prove('count_share', **slots)['decision'], CONDITIONAL)
        self.assertEqual(paper.prove('count_share', ['Group A 3/20 (25%)'], **slots)['decision'], PROVEN)

    def test_other_endpoints_and_omitted_parts(self):
        for text in ('In all, 3/20 died and 25% had stroke.', 'In all, 3/20 died, 25% had stroke.',
                     'In all, 3/20 died; 25% had stroke.', 'In all, 3/20 died. Stroke was seen in 25%.'):
            with self.subTest(text):
                self.assertEqual(Paper(text).prove('count_share', count='3', total='20', share='25%')['decision'], CONDITIONAL)
        self.assertEqual(Paper('Arms had 15 + 20 = 36 events.').prove(
            'table_subtotal', parts=['15', '20'], total='36')['decision'], PROVEN)
        self.assertEqual(Paper('Arms had 15 + 1 + 20 = 36 events.').prove(
            'table_subtotal', parts=['15', '20'], total='36')['decision'], CONDITIONAL)

    def test_rows_need_a_shared_marker(self):
        slots = dict(count='3', total='20', share='25%')
        same = Paper('Group A enrolled 20 patients.\nGroup A had 3 events or 25%.')
        rows = ['Group A enrolled 20 patients.', 'Group A had 3 events or 25%.']
        self.assertEqual(same.prove('count_share', rows, **slots)['decision'], PROVEN)
        self.assertEqual(same.prove('count_share', **slots)['decision'], CONDITIONAL)
        mixed = Paper('Group A enrolled 20 patients.\nGroup B had 3 events or 25%.')
        rows[1] = 'Group B had 3 events or 25%.'
        self.assertEqual(mixed.prove('count_share', rows, **slots)['decision'], CONDITIONAL)


class ExcuseTests(unittest.TestCase):
    def reported(self, note):
        text = 'The test gave z = 2.51, p = 0.07.'   # raw p = 0.012
        paper = Paper(f'{text} {note}' if note else text)
        return paper.prove('nhst_p', excuse=[note] if note else [], statistic='2.51', p='0.07')

    def test_text_removes_only_what_it_names(self):
        for note, decision, kind in (
                ('No Bonferroni correction was applied.', CONDITIONAL, 'sidak'),
                ('Tests were run without Bonferroni.', CONDITIONAL, 'sidak'),
                ('P values are unadjusted.', PROVEN, None),
                ('There was no multiple-testing correction.', PROVEN, None),
                ('Results are given without multiplicity adjustment.', PROVEN, None),
                ('Bonferroni for 6 comparisons was used.', CONSISTENT, None),
                ('Bonferroni for six comparisons was used.', CONSISTENT, None),
                ('Bonferroni was used.', CONDITIONAL, 'bonferroni'),
                ('Holm correction was used.', CONDITIONAL, 'stepwise'),
                ('', CONDITIONAL, 'bonferroni')):
            with self.subTest(note):
                result = self.reported(note)
                self.assertEqual((result['decision'], (result['excuseHint'] or {}).get('kind')), (decision, kind))
        hint = self.reported('No Bonferroni correction was applied.')['excuseHint']
        self.assertEqual(hint, dict(kind='sidak', params={'m': 6}, humanQuestionKind='confirm_multiplicity_adjustment'))

    def test_exception_neither_proves_nor_excuses(self):
        for note in ('P values are unadjusted except mortality.', 'Bonferroni for 6 comparisons was used except mortality.',
                     'P values are unadjusted for secondary endpoints only.'):
            result = self.reported(note)
            self.assertEqual((result['decision'], result['excuseHint']['kind']), (CONDITIONAL, 'exception'))

    def test_joint_excuses(self):
        note = 'One-sided tests with Bonferroni for 3 comparisons.'
        paper = Paper('The raw p = 0.020 became p = 0.03. ' + note)
        slots = dict(rawP='0.020', p='0.03')
        self.assertEqual(paper.prove('nhst_p', excuse=[note], **slots)['decision'], CONSISTENT)
        hint = paper.prove('nhst_p', **slots)['excuseHint']
        self.assertEqual(hint['humanQuestionKind'], 'confirm_multiplicity_adjustment')

    def test_one_sided_is_a_question_unless_stated(self):
        result = Paper('We found t(28) = 1.80, p = 0.041.').prove('nhst_p', statistic='1.80', df1='28', p='0.041')
        self.assertEqual((result['decision'], result['excuseHint']['kind']), (CONDITIONAL, 'one_sided'))
        stated = Paper('One-sided t(28) = 1.80, p = 0.041.').prove('nhst_p', statistic='1.80', df1='28', p='0.041')
        self.assertEqual(stated['decision'], CONSISTENT)
        chi2 = Paper('Unadjusted χ2(1) = 3.84, p = 0.025.').prove('nhst_p', statistic='3.84', df1='1', p='0.025')
        self.assertEqual(chi2['decision'], PROVEN)

    def test_statistic_without_a_name_or_whole_df(self):
        for text, slots in (('Value 2.10, p = 0.002.', dict(statistic='2.10', p='0.002')),
                            ('Welch t(17.3) = 2.10, p = 0.002.', dict(statistic='2.10', df1='17.3', p='0.002'))):
            self.assertEqual(Paper(text).prove('nhst_p', **slots)['decision'], NOT_EVALUABLE)


class TableTemplateTests(unittest.TestCase):
    def test_grimmer(self):
        slots = dict(mean='4.00', sd='3.50', n='10', scaleMin='1', scaleMax='7')
        paper = Paper('On the 1-7 scale (n = 10), the score was 4.00 ± 3.50.')
        self.assertEqual(paper.prove('grim_grimmer', **slots)['decision'], PROVEN)   # impossible for any scores in 1..7
        del slots['sd']
        for text, decision in (('On the 1-7 scale (n = 10), M = 3.45.', CONDITIONAL),
                               ('On the single-item 1-7 scale (n = 10), M = 3.45.', PROVEN)):
            result = Paper(text).prove('grim_grimmer', **dict(slots, mean='3.45'))
            self.assertEqual(result['decision'], decision)

    def test_contingency(self):
        slots = dict(events1='24', total1='100', events2='10', total2=('100', 1))
        head = 'Response was 24/100 (24.0%) vs 10/100 (10.0%), '
        self.assertEqual(Paper(head).prove('contingency_2x2', **slots)['decision'], NOT_EVALUABLE)
        for tail, claim, decision, kind in (
                ('OR = 5.80.', dict(estimate='5.80'), PROVEN, None), ('OR = 2.84.', dict(estimate='2.84'), CONSISTENT, None),
                ('OR = 0.35.', dict(estimate='0.35'), CONDITIONAL, 'reference_arm'),
                ('unadjusted two-sided Fisher p = 0.0001.', dict(p='0.0001'), PROVEN, None),
                ('unadjusted two-sided p = 0.0001.', dict(p='0.0001'), CONDITIONAL, 'p_method'),
                ('p = 0.008.', dict(p='0.008'), CONSISTENT, None),
                ('unadjusted one-sided Pearson chi-square p = 0.004.', dict(p='0.004'), CONDITIONAL, 'one_sided'),
                ('logistic regression p = 0.0001.', dict(p='0.0001'), NOT_EVALUABLE, None)):
            with self.subTest(tail):
                result = Paper(head + tail).prove('contingency_2x2', **slots, **claim)
                self.assertEqual((result['decision'], (result['excuseHint'] or {}).get('kind')), (decision, kind))


if __name__ == '__main__':
    unittest.main()
