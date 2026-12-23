"""Gates G1 to G5 on typed refutations, one short synthetic paper per case."""
import json
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'local'))

from hosted_runtime.refutation_gates import evaluate_refutation

AUTO, CONTESTED = 'auto_refuted_candidate', 'contested_human_packet'
SIX = 'Mortality p-values were Bonferroni-adjusted across six comparisons (raw p = 0.004).'
HOLM = 'Holm correction covered three tests of mortality, with raw p = 0.010, 0.020 and 0.040.'
BH = 'Benjamini-Hochberg correction covered three tests of mortality, with raw p = 0.010, 0.020 and 0.040.'
VECTOR = ['0.010', '0.020', '0.040']
BONFERRONI = dict(method='bonferroni', m='6', rawP='0.004')


def judge(kind, binds, sentence, claim='Mortality at day 30 was lower (p = 0.024).', *, quote=None, rationale='Looks wrong.',
          full=True, **options):
    ref = dict(id='f1', refuteKind=kind, refuteQuote=quote or sentence, reason='stated',
               bindsJson=None if binds is None else json.dumps(binds))
    orig = dict(id='f1', segmentId='p1', quote=claim, rationale=rationale, evidence=[])
    delivered = {'p1': [f'{claim} Other text.'], 'p2': [f'Earlier text. {sentence} Later text.']}
    return evaluate_refutation(ref, orig, delivered, full_document_delivered=full, **options)


class MethodTests(unittest.TestCase):
    def check(self, status, *args, **kwargs):
        found = judge('METHOD_ADJUSTMENT', *args, **kwargs)
        self.assertEqual(found['status'], status, found)
        return found.get('gateReason')

    def test_recomputed_adjustments_pass(self):
        t_test = dict(method='one_sided', statKind='t', statValue='1.80', df1='28', tail='right')
        for binds, sentence, p in [
                (BONFERRONI, SIX, '0.024'), (BONFERRONI, SIX.replace('six', '6'), '0.024'),
                (dict(BONFERRONI, method='sidak'), SIX.replace('Bonferroni', 'Šidák'), '0.0238'),
                (dict(method='holm', m='3', rawPList=VECTOR, targetIndex=1), HOLM, '0.04'),
                (dict(method='bh', m='3', rawPList=VECTOR, targetIndex=0), BH, '0.03'),
                (t_test, 'Mortality was compared with a one-sided test, t(28) = 1.80.', '0.041'),
                (dict(method='one_sided', rawP='0.082', direction='matching'),
                 'The one-tailed test of mortality halves the two-tailed p = 0.082.', '0.041')]:
            with self.subTest(sentence=sentence):
                self.check(AUTO, binds, sentence, f'Mortality at day 30 was lower (p = {p}).')
                self.assertEqual(self.check(CONTESTED, binds, sentence, 'Mortality at day 30 was lower (p = 0.7).'),
                                 'recomputation_differs')
        self.check(AUTO, t_test, 'All mortality tests were one-sided in the predicted direction.',
                   'Mortality fell, t(28) = 1.80, p = 0.041.')

    def test_missing_inputs_go_to_a_person(self):
        one_sided = 'Mortality was compared with a one-sided test, t(28) = 1.80.'
        claim = 'Mortality at day 30 was lower (p = 0.041).'
        for binds, sentence in [
                (dict(method='bh', m='3', rawPList=VECTOR), BH), (dict(method='bh', m='3', targetIndex=0), BH),
                (dict(method='holm', m='3', rawPList=VECTOR[:2], targetIndex=0), HOLM),
                (dict(method='holm', m='3', rawPList=VECTOR[::-1], targetIndex=1), HOLM),
                (dict(method='one_sided', statValue='1.80', tail='right'), one_sided),
                (dict(method='one_sided', statKind='t', statValue='1.80', tail='right'), one_sided),
                (dict(method='one_sided', statKind='z', statValue='1.80', tail='right'), one_sided),
                (dict(method='one_sided', rawP='0.082', direction='matching'), 'The one-sided test of mortality used p = 0.082.'),
                (dict(BONFERRONI, m='5'), SIX), (dict(BONFERRONI, rawP='0.04'), SIX), (None, SIX)]:
            with self.subTest(binds=binds):
                self.check(CONTESTED, binds, sentence, claim)

    def test_wording_that_does_not_settle_it(self):
        for sentence, reason in [
                (SIX.replace('(raw', 'except mortality (raw'), 'exception_stated'),
                (SIX.replace('(raw', 'for secondary outcomes only (raw'), 'exception_stated'),
                ('Bonferroni correction was not applied', 'method_negated'),
                ('Mortality was analysed without Bonferroni correction for six comparisons (raw p = 0.004).', 'method_negated'),
                (SIX.replace('Mortality', 'Unadjusted'), 'method_negated'),
                (SIX.replace('Mortality', 'Weight'), 'other_comparison'),
                (SIX.replace('Bonferroni', 'Tukey'), 'method_not_stated'),
                (SIX.replace('across', 'or Holm-adjusted across'), 'method_not_stated')]:
            with self.subTest(sentence=sentence):
                self.assertEqual(self.check(CONTESTED, BONFERRONI, sentence), reason)
        for method in ('tukey', 'dunnett', 'FDR', None):
            self.assertEqual(self.check(CONTESTED, dict(BONFERRONI, method=method), SIX), 'method_not_recomputable')
        fdr = BH.replace('Benjamini-Hochberg', 'FDR')
        self.assertEqual(self.check(CONTESTED, dict(method='bh', m='3', rawPList=VECTOR, targetIndex=0), fdr), 'method_not_stated')

    def test_a_quote_cannot_leave_out_the_negation(self):
        sentence = 'We made no ' + SIX[len('Mortality p-values were '):].replace('adjusted', 'type correction for mortality')
        quote = sentence[len('We made no '):]
        self.assertEqual(self.check(CONTESTED, BONFERRONI, sentence, quote=quote), 'method_negated')


class NumberTests(unittest.TestCase):
    def test_value_support(self):
        sentence, total = 'The arms enrolled 12 men and 30 women at baseline.', 'A total of 42 patients took part.'
        binds = dict(op='sum', operands=['12', '30'])
        self.assertEqual(judge('VALUE_SUPPORT', binds, sentence, total)['status'], AUTO)
        self.assertEqual(judge('VALUE_SUPPORT', dict(op='ratio', operands=['12', '30']), sentence, 'Men made up 40% of it.')['status'], AUTO)
        for changed, text, claim in [
                (binds, sentence, 'A total of 43 patients took part.'),
                (binds, sentence.replace('12', '112'), total),
                (dict(binds, reported='43', reportedDecimals=0), sentence, total),
                (dict(binds, operands=['12', '30', '0']), sentence, total),
                (dict(binds, op='product'), sentence, total), (dict(binds, operands='12'), sentence, total),
                (binds, sentence, 'A total of 42 patients took part at 3 sites.')]:
            with self.subTest(binds=changed, text=text, claim=claim):
                self.assertEqual(judge('VALUE_SUPPORT', changed, text, claim)['status'], CONTESTED)

    def test_a_quote_cannot_cut_a_number(self):
        sentence = 'The arms enrolled 112 men and 30 women at baseline.'
        found = judge('VALUE_SUPPORT', dict(op='sum', operands=['12', '30']), sentence, 'A total of 42 patients took part.',
                      quote=sentence[sentence.index('12 men'):])
        self.assertEqual((found['status'], found['gateReason']), (CONTESTED, 'operand_not_printed'))

    def test_denominator(self):
        sentence, claim = 'The analysis included 112 patients with follow-up.', 'Relapse occurred in 12 patients (10.7%).'
        binds = dict(analyzedN='112', numerator='12')
        self.assertEqual(judge('DENOMINATOR', binds, sentence, claim)['status'], AUTO)
        for changed, text in [(dict(binds, analyzedN='12'), sentence), (binds, sentence.replace('112', '120')),
                              (dict(binds, analyzedN='120'), sentence.replace('112', '120')), ({}, sentence)]:
            self.assertEqual(judge('DENOMINATOR', changed, text, claim)['status'], CONTESTED)


class OtherKindTests(unittest.TestCase):
    def test_citation_needs_a_verified_record(self):
        entry = 'Smith J. Effects of aspirin on cardio-\nvascular mortality. 2021.'
        record = dict(title='Effects of aspirin on cardiovascular mortality', authors='Smith J', year=2021)
        sentence = 'The reference list follows the order of appearance.'
        for records, rationale, status in [
                ([record], 'No such work exists.', AUTO), (None, 'No such work exists.', CONTESTED),
                ([dict(record, year=2020)], 'No such work exists.', CONTESTED),
                ([dict(record, authors='Jones K')], 'No such work exists.', CONTESTED),
                ([dict(record, title='Another title')], 'No such work exists.', CONTESTED),
                ([record], 'This work was retracted.', CONTESTED)]:
            with self.subTest(records=records, rationale=rationale):
                found = judge('CITATION_RESOLVES', None, sentence, entry, rationale=rationale, verified_citations=records)
                self.assertEqual(found['status'], status)

    def test_judgement_kinds_always_go_to_a_person(self):
        for kind in ('DEFINITION', 'SCOPE_CONDITION'):
            self.assertEqual(judge(kind, BONFERRONI, SIX)['status'], CONTESTED)


class GateTests(unittest.TestCase):
    def test_an_ungrounded_quote_leaves_no_metadata(self):
        for quote in ('Bonferroni correction was applied to everything.', 'comparisons (raw p', 'text', ' '):
            self.assertIsNone(judge('METHOD_ADJUSTMENT', BONFERRONI, SIX, quote=quote))
        self.assertIsNone(judge('METHOD_ADJUSTMENT', BONFERRONI, f'{SIX} {SIX}', quote=SIX))
        self.assertIsNone(judge('DEFINITION', None, SIX, 'Mortality p-values were Bonferroni-adjusted across six comparisons.'))

    def test_a_short_table_cell_counts_as_a_quote(self):
        found = judge('VALUE_SUPPORT', dict(op='ratio', operands=['12', '112']), 'Relapse 12/112; 5/98 deaths',
                      'Relapse occurred in 10.7% of patients.', quote='12/112; 5/98')
        self.assertEqual(found['status'], AUTO)

    def test_a_partial_document_is_not_evaluable(self):
        found = judge('METHOD_ADJUSTMENT', BONFERRONI, SIX, full=False)
        self.assertEqual((found['status'], found['rebuttalStatus']), ('not_evaluable', 'not_run'))

    def test_rebuttal(self):
        for answer, status, rebuttal in [(None, AUTO, 'no_rebuttal'),
                                         (dict(rebuttalQuote='A sentence that is not in the paper.'), AUTO, 'no_rebuttal'),
                                         (dict(rebuttalQuote=SIX), CONTESTED, 'rebutted')]:
            found = judge('METHOD_ADJUSTMENT', BONFERRONI, SIX, rebuttal_fn=lambda orig, refutation: answer)
            self.assertEqual((found['status'], found['rebuttalStatus']), (status, rebuttal))
        self.assertEqual(judge('METHOD_ADJUSTMENT', BONFERRONI, SIX)['rebuttalStatus'], 'not_run')


if __name__ == '__main__':
    unittest.main()
