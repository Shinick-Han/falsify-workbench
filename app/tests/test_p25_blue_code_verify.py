"""Offline BLUE numeric schema, prompt selection and zero-drop annotations."""
import json
import sys
import unittest
from copy import deepcopy
from pathlib import Path
from threading import Event
from unittest.mock import Mock

from jsonschema import Draft202012Validator, ValidationError

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'local'))
sys.path.insert(0, str(Path(__file__).resolve().parent))
import agy_backend
import chart_claim_bounds
import schema_wire
from harness_adapter import AdapterFailure
from red_service import ReviewCancelled
from hosted_runtime import blue_code_verify as code
from hosted_runtime.blue_code_verify import CHART_NUMERIC_CHECK_SCHEMA, NUMERIC_CHECK_SCHEMA, verify_findings_with_code
from hosted_runtime.grade_service import project_hosted_findings
from hosted_runtime.numeric_proof import build_proof_catalog
from test_chart_claim_bounds import AREA, BLUE, LINEAR, RED, Chart


def finding(fid, **changes):
    base = dict(id=fid, segmentId='p1', findingType='D1', quote='sample', rationale='claim',
                verdictLabel='아님', evidence=[dict(segmentId='p2', quote='reference')])
    return dict(base, **changes)


def check(fid, **changes):
    base = dict(findingId=fid, op='expr', expr='1+2', reported=4, reportedDecimals=None,
                inputDecimals=None, absTol=None, varsJson=None, values=None, dims=None, templateId=None,
                bindingsJson=None, scopeRefIds=None, excuseRefIds=None)
    return dict(base, **changes)


class SchemaTests(unittest.TestCase):
    def test_wire_and_agy(self):
        original = deepcopy(NUMERIC_CHECK_SCHEMA)
        Draft202012Validator.check_schema(original)
        self.assertEqual(schema_wire.wire_schema(NUMERIC_CHECK_SCHEMA), original)
        encoded, validator, error = agy_backend._prepare_schema(NUMERIC_CHECK_SCHEMA)
        self.assertIsNone(error)
        self.assertEqual(json.loads(encoded), original)
        self.assertIs(validator, Draft202012Validator)
        self.assertEqual(NUMERIC_CHECK_SCHEMA, original)
        self.assertNotIn('maxItems', encoded)
        self.assertEqual(list(original['properties']), ['checks'])
        self.assertEqual(original['required'], ['checks'])
        item = original['properties']['checks']['items']
        self.assertCountEqual(item['required'], check('one'))
        self.assertFalse(original['additionalProperties'])
        self.assertFalse(item['additionalProperties'])

    def test_checks_validate(self):
        validator = Draft202012Validator(NUMERIC_CHECK_SCHEMA)
        validator.validate(dict(checks=[check('a'), check('b', op='sum', expr=None, values=[1, 2.1]),
                                        check('c', op='matrix_dim', expr=None, reported=None, dims=[[1, 2], [2, 3]]),
                                        check('d', op='proof', expr=None, reported=None, templateId='nhst_p',
                                              bindingsJson='{}', scopeRefIds=['cl1'], excuseRefIds=[])]))
        missing = check('a')
        del missing['absTol']
        for item in (missing, check('a', op='unknown'), check('a', extra=1), check('a', dims=[[1.5]]),
                     check('a', templateId='other'), check('a', scopeRefIds='cl1')):
            with self.assertRaises(ValidationError):
                validator.validate(dict(checks=[item]))


class VerificationTests(unittest.TestCase):
    def test_no_candidates(self):
        findings = [finding('a', findingType='OTHER', quote='1 2'), finding('b', findingType='', quote='2.5%')]
        invoke = Mock()
        result, stats = verify_findings_with_code(findings, [], invoke)
        invoke.assert_not_called()
        self.assertIs(result, findings)
        self.assertEqual(stats, dict(attempted=False, applied=False, skippedReason='no_numeric_candidates',
                                     candidates=0, executed=0, confirmed=0, consistent=0, conditional=0,
                                     not_evaluable=0, skipped=0, errors=0))

    def test_prompt_scope_and_instructions(self):
        fallback = finding('fallback', quote='2.5%', rationale='3%')
        del fallback['findingType']
        findings = [fallback, finding('algo', findingType='ALGO'), finding('math', findingType='MATH'),
                    finding('empty', findingType='', quote='1 2'), finding('excluded', findingType='OTHER')]
        segments = [dict(id='p1', text='primary text'), dict(id='p2', text='source text'),
                    dict(id='p3', text='unrelated')]
        invoke = Mock(return_value={'checks': []})
        _, stats = verify_findings_with_code(findings, segments, invoke)
        self.assertEqual(stats['candidates'], 4)
        prompt, schema, phase = invoke.call_args.args
        self.assertIs(schema, NUMERIC_CHECK_SCHEMA)
        self.assertEqual(phase, 'code_verifying')
        for token in ('fallback', 'algo', 'math', 'empty', 'primary text', 'source text',
                      'max(abs((point - z*se) - ciLo), abs((point + z*se) - ciHi))', 'reported: 0.0',
                      '0.5*erfc(z/sqrt(2))', '0.5*erfc(-z/sqrt(2))'):
            self.assertIn(token, prompt)
        for token in ('absTol', 'excluded', 'unrelated', 'verdictLabel', 'findingType', '아님'):
            self.assertNotIn(token, prompt)

    def test_prompt_limit_and_empty_fit(self):
        invoke = Mock(return_value={'checks': []})
        findings = [finding('one'), finding('two')]
        verify_findings_with_code(findings[:1], [], invoke)
        limit = len(invoke.call_args.args[0])
        _, stats = verify_findings_with_code(findings, [], invoke, max_prompt=limit)
        self.assertEqual(stats['candidates'], 1)
        self.assertEqual(len(invoke.call_args.args[0]), limit)
        self.assertNotIn('"two"', invoke.call_args.args[0])
        invoke.reset_mock()
        _, stats = verify_findings_with_code(findings, [], invoke, max_prompt=limit-1)
        invoke.assert_not_called()
        self.assertFalse(stats['attempted'])
        self.assertEqual(stats['skippedReason'], 'prompt_limit')

    def test_oversized_segment_does_not_block_later_candidate(self):
        findings = [finding('large', segmentId='big'), finding('small')]
        segments = [dict(id='big', text='x'*32000), dict(id='p1', text='small source')]
        invoke = Mock(return_value=dict(checks=[check('large'), check('small')]))
        result, stats = verify_findings_with_code(findings, segments, invoke)
        prompt = invoke.call_args.args[0]
        self.assertLessEqual(len(prompt), 32000)
        self.assertNotIn('large', prompt)
        self.assertIn('small source', prompt)
        self.assertEqual(stats['candidates'], 1)
        self.assertNotIn('codeVerification', result[0])
        self.assertEqual(result[1]['codeVerification']['status'], 'confirmed')

    def test_first_known_id_wins_and_missing_is_skipped(self):
        findings = [finding('a', rationale='가'*3000), finding('b'), finding('missing')]
        invoke = Mock(return_value=dict(checks=[check('unknown'), check('a'), check('a', reported=3),
                                                check('b', reported=3)]))
        result, stats = verify_findings_with_code(findings, [], invoke)
        self.assertEqual(stats, dict(attempted=True, applied=True, candidates=3, executed=2,
                                     confirmed=1, consistent=1, conditional=0, not_evaluable=0, skipped=1, errors=0))
        a, b, missing = result
        self.assertEqual(missing, finding('missing'))
        for item, status, reported in ((a, 'confirmed', 4), (b, 'consistent', 3)):
            annotation = item['codeVerification']
            self.assertEqual(annotation, dict(status=status, computed=3, reported=reported, note=annotation['note'],
                                              grounding='unanchored_legacy'))
            self.assertEqual(item['verdictLabel'], '아님')
        self.assertEqual((a['rationale'], b['rationale']), ('가'*3000, 'claim'))

    def test_local_caps_on_candidates_and_checks(self):
        findings = [finding(str(i)) for i in range(9)]
        invoke = Mock(return_value=dict(checks=[check('8')]*8 + [check('0')]))
        result, stats = verify_findings_with_code(findings, [], invoke)
        self.assertEqual(stats['skipped'], 8)
        self.assertEqual(stats['candidates'], 8)
        self.assertFalse(stats['applied'])
        self.assertTrue(all('codeVerification' not in item for item in result))

    def test_bad_expression_preserves_text(self):
        invoke = Mock(return_value=dict(checks=[check('a', expr='1/0')]))
        result, stats = verify_findings_with_code([finding('a')], [], invoke)
        annotation = result[0]['codeVerification']
        self.assertEqual(annotation['status'], 'error')
        self.assertTrue(annotation['reason'])
        self.assertEqual(result, [finding('a', codeVerification=annotation)])
        self.assertEqual(stats, dict(attempted=True, applied=False, candidates=1, executed=0,
                                     confirmed=0, consistent=0, conditional=0, not_evaluable=0, skipped=0, errors=1))

    def test_absolute_tolerance_is_validated_but_never_widens(self):
        invoke = Mock(return_value=dict(checks=[check('a', absTol=-1), check('b', expr='30.8', reported=54, absTol=30)]))
        (a, b), _ = verify_findings_with_code([finding('a'), finding('b')], [], invoke)
        self.assertEqual((a['codeVerification']['status'], b['codeVerification']['status']), ('error', 'confirmed'))

    def test_adapter_failure(self):
        findings = [finding('a'), finding('b')]
        invoke = Mock(side_effect=AdapterFailure('timeout'))
        result, stats = verify_findings_with_code(findings, [], invoke)
        self.assertIs(result, findings)
        self.assertEqual(stats, dict(attempted=True, applied=False, candidates=2, executed=0,
                                     confirmed=0, consistent=0, conditional=0, not_evaluable=0, skipped=2, errors=1))

    def test_catalogs_are_sent_and_proofs_are_annotated(self):
        text = ('Overall 3/20 (25%) responded. Another 4/20 (20%) did not. The test gave z = 2.51, p = 0.07. '
                'No Bonferroni correction was applied.')
        segments = [dict(id='p1', text=text)]
        catalog = build_proof_catalog(segments)
        numbers = {e['raw']: e['refId'] for e in reversed(catalog['numericCatalog'])}
        clause = next(e['refId'] for e in catalog['clauseCatalog'] if e['text'].startswith('No Bonferroni'))

        def proof(fid, template, slots, **more):
            return check(fid, op='proof', expr=None, reported=None, templateId=template,
                         bindingsJson=json.dumps({k: numbers.get(v, v) for k, v in slots.items()}), **more)
        invoke = Mock(return_value=dict(checks=[
            proof('a', 'count_share', dict(count='3', total='20', share='25%')),
            proof('b', 'nhst_p', dict(statistic='2.51', p='0.07'), excuseRefIds=[clause]),
            proof('c', 'count_share', dict(count='4', total='20', share='25%', rest='nt0')),
            proof('d', 'count_share', dict(count='3', total='20', share='20%'))]))
        findings = [finding(f, quote='Overall 3/20 (25%) responded.') for f in 'abcd']
        result, stats = verify_findings_with_code(findings, segments, invoke)
        prompt = invoke.call_args.args[0]
        sent = json.loads(prompt[prompt.index('{"candidates"'):])
        self.assertEqual([e['refId'] for e in sorted(sent['numericCatalog'], key=lambda e: e['start'])],
                         [e['refId'] for e in catalog['numericCatalog']])
        self.assertIn(clause, [e['refId'] for e in sent['clauseCatalog']])
        self.assertEqual([f['codeVerification']['status'] for f in result],
                         ['confirmed', 'conditional', 'not_evaluable', 'conditional'])
        self.assertEqual(stats, dict(attempted=True, applied=True, candidates=4, executed=3, confirmed=1, consistent=0,
                                     conditional=2, not_evaluable=1, skipped=0, errors=0))
        hint = result[1]['codeVerification']
        self.assertEqual((hint['excuseHint']['kind'], hint['grounding']), ('sidak', 'span_locked'))
        self.assertIn('only if sidak {"m": 6}', hint['note'])
        self.assertTrue(all(f['rationale'] == 'claim' and f['verdictLabel'] == '아님' for f in result))

    def test_catalog_shrinks_to_the_prompt_limit_nearest_quote_first(self):
        text = ' '.join(f'Row {i} had {i}/900 cases.' for i in range(1, 300))
        findings = [finding('a', quote='Row 150 had 150/900 cases.')]
        invoke = Mock(return_value={'checks': []})
        verify_findings_with_code(findings, [dict(id='p1', text=text)], invoke, max_prompt=14000)
        prompt = invoke.call_args.args[0]
        self.assertTrue(13000 < len(prompt) <= 14000)
        sent = json.loads(prompt[prompt.index('{"candidates"'):])
        self.assertIn('Row 150 had 150/900 cases.', [e['text'] for e in sent['clauseCatalog']])
        self.assertNotIn('Row 1 had 1/900 cases.', [e['text'] for e in sent['clauseCatalog']])

    def test_cancellation_propagates(self):
        error = ReviewCancelled('cancelled', usage={'calls': 1})
        with self.assertRaises(ReviewCancelled) as raised:
            verify_findings_with_code([finding('a')], [], Mock(side_effect=error))
        self.assertIs(raised.exception, error)

    def test_cancellation_before_and_after_invoke(self):
        cancelled = Event()
        def invoke(*args):
            cancelled.set()
            return dict(checks=[check('a')])

        findings = [finding('a')]
        with self.assertRaises(ReviewCancelled):
            verify_findings_with_code(findings, [], invoke, cancelled=cancelled)
        self.assertEqual(findings, [finding('a')])
        with self.assertRaises(ReviewCancelled):
            verify_findings_with_code(findings, [], self.fail, cancelled=cancelled)


def measured(chart, caption, pid='fig'):
    item = dict(id=pid, pageIndex=0, caption=caption, bbox=list(AREA))
    return chart_claim_bounds.extract_vector_chart_bounds(chart.doc.tobytes(), [item])


def bar_panels(caption='Figure 1. Mean ± SD.', pid='fig'):
    """A is 50 +- 5 and B is 70."""
    return measured(Chart().y_axis(LINEAR).bar(130, 200, 300, 'A').whisker(145, 190, 210).bar(210, 160, 300, 'B'), caption, pid)


def line_panels(end=200):
    """One curve: 10 at x = 0, 30 at x = 10, and 50 at x = 20 unless end says otherwise."""
    chart = Chart().y_axis(LINEAR).x_axis({100: '0', 200: '10', 300: '20'})
    return measured(chart.curve([(100, 280), (200, 240), (300, end)], BLUE), 'Figure 1. Growth')


def numbered_bars():
    """Bars named 10, 20 and 30 of 50 +- 5, 70 and 80."""
    chart = Chart().y_axis(LINEAR).bar(120, 200, 300, '10').whisker(135, 190, 210)
    return measured(chart.bar(180, 160, 300, '20').bar(240, 140, 300, '30'), 'Figure 1. Mean ± SD.')


BARS, LINE = bar_panels(), line_panels()


def sent_data(invoke):
    prompt = invoke.call_args.args[0]
    return json.loads(prompt[prompt.index('{"candidates"'):])


class ChartClaimTests(unittest.TestCase):
    def run_claim(self, text, claim, panels=BARS, quote=None, kind='D4', **options):
        """Annotation of one finding; refs in the claim are printed numbers, or (number, n-th occurrence)."""
        segments = [dict(id='p1', text=text)]
        entries = build_proof_catalog(segments)['numericCatalog']

        def ref(wanted):
            raw, nth = wanted if isinstance(wanted, tuple) else (wanted, 0)
            return [e['refId'] for e in entries if e['raw'] == raw][nth]
        body = {k: ref(v) if k.endswith('RefId') and not str(v).startswith('nt') else v for k, v in claim.items()}
        spec = check('a', op='chart_claim', expr=None, reported=None, chartClaimJson=json.dumps(dict(dict(panelId='fig'), **body)))
        found = finding('a', findingType=kind, quote=quote or text, rationale='The figure shows another value.', evidence=[])
        invoke = Mock(return_value=dict(checks=[spec]))
        (out,), self.stats = verify_findings_with_code([found], segments, invoke, chart_panels=panels, **options)
        Draft202012Validator(invoke.call_args.args[1]).validate(dict(checks=[spec]))
        self.assertEqual(invoke.call_count, 1)
        return out['codeVerification']

    def expect(self, status, reason, text, claim, **options):
        with self.subTest(text, claim=claim):
            result = self.run_claim(text, claim, **options)
            self.assertEqual((result['status'], result['reason']), (status, reason), result)

    def test_chart_schema_extends_a_copy(self):
        Draft202012Validator.check_schema(CHART_NUMERIC_CHECK_SCHEMA)
        self.assertEqual(schema_wire.wire_schema(CHART_NUMERIC_CHECK_SCHEMA), CHART_NUMERIC_CHECK_SCHEMA)
        encoded, _, error = agy_backend._prepare_schema(CHART_NUMERIC_CHECK_SCHEMA)
        self.assertIsNone(error)
        self.assertNotIn('maxItems', encoded)
        plain, chart = (x['properties']['checks']['items'] for x in (NUMERIC_CHECK_SCHEMA, CHART_NUMERIC_CHECK_SCHEMA))
        self.assertEqual(set(chart['properties']) - set(plain['properties']), {'chartClaimJson'})
        self.assertCountEqual(chart['required'], chart['properties'])
        self.assertNotIn('chart_claim', plain['properties']['op']['enum'])

    def test_result_is_grounded_scalar_and_json_safe(self):
        text = 'Fig. 1 shows A at 60 ± 5 SD (n = 70).'
        result = self.run_claim(text, dict(valueRefId='60', errorMarginRefId='5', barLabel='A'))
        self.assertEqual((result['status'], result['grounding'], result['templateId'], result['decision'], result['reported']),
                         ('confirmed', 'vector_chart_bound', 'chart_claim', 'PROVEN_INCONSISTENT_AS_REPORTED', '60 ± 5'))
        self.assertEqual(self.stats, dict(attempted=True, applied=True, candidates=1, executed=1, confirmed=1, consistent=0,
                                          conditional=0, not_evaluable=0, skipped=0, errors=0))
        json.dumps(result, allow_nan=False)
        reading, = result['readings']
        self.assertTrue(49 < reading['low'] < 50 < reading['high'] < 51)
        projected, = project_hosted_findings([finding('a', codeVerification=result)], include_verify=True)
        self.assertEqual((projected['codeVerification']['status'], projected['codeVerification']['grounding']),
                         ('confirmed', 'vector_chart_bound'))
        for key in ('status', 'computed', 'reported', 'note'):   # what w8-blue.js keeps
            self.assertIsInstance(result[key], str)

    def test_x_coordinate_is_its_own_number(self):
        days, sized = 'Fig. 1 shows 50 at 20 days.', 'Fig. 1 shows 50 at x = 20 (n = 10).'
        for claim in (dict(valueRefId='50', xValue='20'), dict(valueRefId='50', xValueRefId='20')):
            for text in (days, sized, 'Fig. 1 shows 50 at t = 20.', 'On day 20 Fig. 1 shows 50.'):
                self.expect('consistent', None, text, claim, panels=LINE)
            self.expect('confirmed', None, 'Fig. 1 shows 80 at 20 days.', dict(claim, valueRefId='80'), panels=LINE)
        self.expect('error', 'invalid_value_ref', days, dict(valueRefId='20', xValue='20'), panels=LINE)
        self.expect('error', 'invalid_value_ref', 'In Fig. 1 day 20 gave 50.', dict(valueRefId='20'), panels=LINE)
        for claim in (dict(xValueRefId='10'), dict(xValue='10'), dict(xValueRefId='50'), dict(xValue='50')):
            self.expect('error', 'invalid_x_selector', sized, dict(claim, valueRefId='50'), panels=LINE)
        self.expect('error', 'conflicting_x_selector', days, dict(valueRefId='50', xValue='20', xValueRefId='20'), panels=LINE)
        self.expect('error', 'missing_x_selector', days, dict(valueRefId='50'), panels=LINE)
        self.expect('error', 'ambiguous_x_selector', 'Fig. 1 shows 50 at day 10 or day 20.',
                    dict(valueRefId='50', xValue='20'), panels=LINE)

    def test_value_and_x_share_one_printed_text(self):
        text, panels = 'Fig. 1 shows 20 at 20 days.', line_panels(260)
        for claim in (dict(xValue='20'), dict(xValueRefId=('20', 1))):
            self.expect('consistent', None, text, dict(claim, valueRefId='20'), panels=panels)
            self.expect('error', 'invalid_value_ref', text, dict(claim, valueRefId=('20', 1)), panels=panels)
        self.expect('error', 'invalid_x_selector', text, dict(valueRefId='20', xValueRefId='20'), panels=panels)

    def test_at_is_not_a_time_variable(self):
        self.expect('consistent', None, 'Fig. 1 shows A at 50.', dict(valueRefId='50', barLabel='A'))
        for text, spans in (('A at 50', []), ('A at day 5 and x = 7', ['5', '7']), ('50 at 20 days', ['20']), ('at t = 3', ['3']),
                            ('t = 2.5, p = 0.01', []), ('after 20 days 50% survived', []), ('3 mg at 9 weeks', ['9'])):
            self.assertEqual([text[a:b] for a, b in sorted(code._explicit_x_spans(text, 0, len(text)))], spans, text)

    def test_numbers_with_another_role_are_no_value(self):
        for text, raw in (('Fig. 1 shows A at 50% (95% CI).', '95%'), ('Fig. 1 shows A at 50 ± 5 SD (n = 70).', '70'),
                          ('Fig. 1 shows A at 50 ± 5 SD (n = 70).', '5'), ('Fig. 1 shows A at 50 (p < 0.05).', '< 0.05'),
                          ('Fig. 1 shows A at 50 (95% CI 45 to 55).', '45'), ('Fig. 1 shows A at 50 (95% CI 45 to 55).', '55'),
                          ('Fig. 1 shows A at 50.', '1'), ('Fig. 1 shows A at 50 [3, 7].', '7'),
                          ('Fig. 1 and Table 2 show A at 50.', '2'), ('Fig. 1 shows A below 90 and B at 70.', '90'),
                          ('Fig. 1 shows A at 90 thousand and B at 70.', '90'), ('In Fig. 1 A rose by 20 and B hit 70.', '20'),
                          ('Fig. 1 shows A at 50 (t = 3, df ≈ 70).', '≈ 70'), ('Fig. 1 shows A at 50 (n ≈ 70).', '≈ 70')):
            self.expect('error', 'invalid_value_ref', text, dict(valueRefId=raw, barLabel='A'),
                        quote=text)

    def test_degrees_of_freedom_are_no_value_and_no_coordinate(self):
        for test in ('t(15) = 3', 't(15) < 3', 'r(15) = 0.5', 'χ2(15) = 4.2', 'χ²(15) ≥ 4.2', 'chi2(15) = 5', 'U(15) = 3',
                     'F(2, 15) = 4.1', 'F(15,2) > 4.1', 't(df = 15) = 3', 'chi-square(15) = 5', 't(15) ≈ 3', 't(15) ≃ 3',
                     't(15) ∼ 3', 't(15) ~ 3'):
            self.expect('error', 'invalid_value_ref', f'Fig. 1 shows A at 50 ({test}).', dict(valueRefId='15', barLabel='A'))
        for test in ('U(15) = 3', 't(15) ≃ 3', 't ∼ 3'):
            self.expect('error', 'invalid_value_ref', f'Fig. 1 shows A at 50 ({test}).', dict(valueRefId='3', barLabel='A'))
        for claim in (dict(xValue='10'), dict(xValueRefId='10')):
            for relation in '=≈':
                self.expect('error', 'invalid_x_selector', f'Fig. 1 shows 50 (t(10) {relation} 3).', dict(claim, valueRefId='50'),
                            panels=LINE)
        self.expect('error', 'label_outside_clause', 'Fig. 1 shows 70 (t(10) = 3).', dict(valueRefId='70', barLabel='10'),
                    panels=numbered_bars())
        self.expect('consistent', None, 'Fig. 1 shows A (50) and B (70).', dict(valueRefId='50', barLabel='A'))

    def test_time_units_in_any_case(self):
        for unit in ('Days', 'days', 'WEEKS', 'Months', 'Years', 'Epochs', 'Steps', 'Hours', 'Min'):
            text = f'Fig. 1 shows A at 50 at 20 {unit}.'
            self.expect('error', 'invalid_value_ref', text, dict(valueRefId='20', barLabel='A'))
            for claim in (dict(xValue='20'), dict(xValueRefId='20')):
                self.expect('consistent', None, f'Fig. 1 shows 50 at 20 {unit}.', dict(claim, valueRefId='50'), panels=LINE)

    def test_numeric_label_is_no_other_number(self):
        panels = numbered_bars()
        for text in ('Fig. 1 shows 70 (n = 10).', 'Fig. 1 shows 70 ± 10 SD.', 'Fig. 1 shows 70 (p = 10).', 'Fig. 1 shows 70 (10% CI).',
                     'Fig. 1 shows 70 (95% CI 10 to 90).', 'Fig. 1 shows 70, over 10.', 'Fig. 1 shows 70 with 10.5 g.',
                     'Fig. 1 shows 70 with 10,000 cells.'):
            self.expect('error', 'label_outside_clause', text, dict(valueRefId='70', barLabel='10'), panels=panels)
        for text in ('Fig. 1 shows 50 for 10.', 'Fig. 1 shows 50 for 10 (n = 20).'):
            self.expect('consistent', None, text, dict(valueRefId='50', barLabel='10'), panels=panels)
            self.expect('confirmed', None, text.replace('50', '90'), dict(valueRefId='90', barLabel='10'), panels=panels)
        clause = code._Clause('p1', 'Fig. 1 shows 50 at 10 days.', 0, 27, {(19, 21)}, (0, 27), {(19, 21)})
        self.assertEqual(code._named_labels(['10', '20'], clause, {(13, 15)}), {'10'})   # a category at a stated coordinate
        self.expect('consistent', None, clause.text, dict(valueRefId='50', xValue='10'), panels=panels)

    def test_sign_of_a_numeric_label(self):
        panels = measured(Chart().y_axis(LINEAR).bar(130, 160, 300, '-10').bar(210, 200, 300, '10'), 'Figure 1. Mean ± SD.')
        for minus in '-−–':
            text = f'Fig. 1 shows 70 for {minus}10.'
            self.expect('error', 'label_outside_clause', text, dict(valueRefId='70', barLabel='10'), panels=panels)
            self.expect('consistent', None, text, dict(valueRefId='70', barLabel='-10'), panels=panels)
            self.expect('confirmed', None, text.replace('70', '50'), dict(valueRefId='50', barLabel='-10'), panels=panels)
            for space in (' ', '\u2009', '\u00a0'):
                spaced = f'Fig. 1 shows 70 for {minus}{space}10.'
                self.expect('error', 'label_outside_clause', spaced, dict(valueRefId='70', barLabel='10'), panels=panels)
                self.expect('error', 'label_outside_clause', spaced, dict(valueRefId='70', barLabel='-10'), panels=panels)
                self.expect('error', 'invalid_x_selector', spaced, dict(valueRefId='70', xValue='10'), panels=panels)
                self.expect('error', 'invalid_x_selector', spaced, dict(valueRefId='70', xValueRefId='10'), panels=panels)
        neg_a = measured(Chart().y_axis({100: '20', 200: '0', 300: '-20'}).bar(130, 200, 250, 'A'), 'Figure 1. Mean ± SD.')
        self.expect('consistent', None, 'Fig. 1 shows −10 for A.', dict(valueRefId='−10', barLabel='A'), panels=neg_a)
        for text in ('Fig. 1 shows − 10 for A.', 'Fig. 1 shows 70 reached − 10.', 'Fig. 1 shows 70 for − 10 for A.',
                     'Fig. 1 shows 70 at 20 s − 10.'):
            self.expect('error', 'invalid_value_ref', 'Fig. 1 shows A at −10. ' + text,
                        dict(valueRefId=('10', 0), barLabel='A'), panels=neg_a)
        self.expect('consistent', None, 'Fig. 1 shows 50 for 10.', dict(valueRefId='50', barLabel='10'), panels=panels)
        for text, names in (('Dose -10.', {'−10'}), ('Doses 20-10, x-10, +10 and 5–10.', set())):
            clause = code._Clause('p1', text, 0, len(text), set(), (0, len(text)), set())
            self.assertEqual(code._named_labels(['−10', '10'], clause, set()), names)

    def test_error_follows_its_value_and_names_the_same_statistic(self):
        text = 'Fig. 1 shows A at 50 ± 5 SD (n = 70).'
        claim = dict(valueRefId='50', barLabel='A')
        self.expect('consistent', None, text, dict(claim, errorMarginRefId='5'))
        self.expect('consistent', None, 'Fig. 1 shows A at 50 +/-5 SD.', dict(claim, errorMarginRefId='-5'))
        self.expect('consistent', None, 'Fig. 1 shows A at 50 (SD 5).', dict(claim, errorMarginRefId='5', errorType='SD:1'))
        self.expect('confirmed', None, 'Fig. 1 shows A at 50 ± 9 SD.', dict(claim, errorMarginRefId='9'))
        for raw in ('70', '50'):
            self.expect('error', 'invalid_error_margin', text, dict(claim, errorMarginRefId=raw))
        self.expect('error', 'error_type_mismatch', text, dict(claim, errorMarginRefId='5', errorType='SE:1'))
        self.expect('not_evaluable', 'error_bar_type_mismatch', 'Fig. 1 shows A at 50 ± 5 SEM.', dict(claim, errorMarginRefId='5'))
        self.expect('not_evaluable', 'error_bar_type_unclear', 'Fig. 1 shows A at 50 ± 5.', dict(claim, errorMarginRefId='5'))

    def test_value_belongs_to_the_quoted_clause_and_its_figure(self):
        both = 'Fig. 1 shows A at 50 and B at 70.'
        self.expect('error', 'value_outside_quote', both, dict(valueRefId='70', barLabel='B'), quote='A at 50')
        self.expect('consistent', None, both, dict(valueRefId='70', barLabel='B'))
        self.expect('error', 'label_outside_clause', both, dict(valueRefId='70', barLabel='A'))
        crossed = 'In Fig. 1, A was 50 and B was 70.'
        self.expect('error', 'label_outside_clause', crossed, dict(valueRefId='70', barLabel='A'))
        self.expect('consistent', None, crossed, dict(valueRefId='70', barLabel='B'))
        two = BARS + bar_panels('Figure 2. Mean ± SD.', 'second')
        figures = 'Fig. 1 shows A at 50 and Fig. 2 shows B at 70.'
        self.expect('error', 'figure_mismatch', figures, dict(valueRefId='70', barLabel='B'), panels=two)
        self.expect('consistent', None, figures, dict(valueRefId='70', barLabel='B', panelId='second'), panels=two)

    def test_listed_values_are_held(self):
        for text in ('In Fig. 1 A and B were 50 and 70.', 'In Fig. 1 A and B were 50 ± 5 and 70 ± 3.',
                     'In Fig. 1 A and B were 50 mg and 70 mg.', 'In Fig. 1 A and B reached 50 (n = 5) and 70 (n = 6).',
                     'In Fig. 1 B rose from 50 to 70.', 'In Fig. 1 B and A were 50 at first, then 70, respectively.'):
            for raw in ('50', '70'):
                self.expect('error', 'ambiguous_selector_binding', text, dict(valueRefId=raw, barLabel='B'))
        for text, right in (('In Fig. 1, B was 50 kg – 80 kg.', '80'), ('In Fig. 1, B was 50 kg - 80 kg.', '80'),
                            ('In Fig. 1, B was 50 kg − 80 kg.', '80'), ('In Fig. 1, B was 50 m/s – 80 m/s.', '80'),
                            ('In Fig. 1, B was 50 ns – 100 ms.', '100'), ('In Fig. 1, B was 50 °C – 100 °F.', '100'),
                            ('In Fig. 1, B was 50 mm² – 80 mm².', '80'), ('In Fig. 1, B was 50 m·s⁻¹ – 80 m·s⁻¹.', '80'),
                            ('In Fig. 1, B was 50 kg m⁻² – 80 kg m⁻².', '80'), ('In Fig. 1, B was 50 kg\nm⁻² – 80 kg\nm⁻².', '80')):
            self.expect('error', 'ambiguous_selector_binding', text, dict(valueRefId='50', barLabel='B'))
            self.expect('error', 'invalid_value_ref', text, dict(valueRefId=right, barLabel='B'))
        self.expect('error', 'invalid_value_ref', 'In Fig. 1, A was 50 m^2.', dict(valueRefId='2', barLabel='A'))
        self.expect('error', 'invalid_value_ref', 'In Fig. 1, A was 50 m^ 2.', dict(valueRefId='2', barLabel='A'))
        self.expect('consistent', None, 'In Fig. 1, A was 50 m^2.', dict(valueRefId='50', barLabel='A'))
        for text in ('In Fig. 1, B ranged from 50 in to 80 in.', 'In Fig. 1, B was 50 in^2 – 80 in^2.',
                     'In Fig. 1, B ranged from 50 in ² to 80 in ².', 'In Fig. 1, B ranged from 50 in\u2009² to 80 in\u2009².',
                     'In Fig. 1, B was 50 in ^ 2 – 80 in ^ 2.', 'In Fig. 1, B was 50 m^2 – 80 m^2.',
                     'In Fig. 1, B was 50 m^ 2 – 80 m^ 2.', 'In Fig. 1, B was 50 m ^ 2 – 80 m ^ 2.',
                     'In Fig. 1, B was 50 s^-1 – 80 s^-1.', 'In Fig. 1, B was 50 kg m^-2 – 80 kg m^-2.',
                     'In Fig. 1, B was 50 kg m ^ -2 – 80 kg m ^ -2.', 'In Fig. 1, B was 50 kg m s^-2 – 80 kg m s^-2.',
                     'In Fig. 1, B was 50 kg m s ^ -2 – 80 kg m s ^ -2.',
                     'In Fig. 1, B was 50 kg m s^-2 and 80 kg m s^-2.', 'In Fig. 1, B was 50 kg m s^-2, 80 kg m s^-2.',
                     'In Fig. 1, B was 50 kg · m · s^-2 – 80 kg · m · s^-2.', 'In Fig. 1, B was 50 N m and 80 N m.',
                     'In Fig. 1, B was 50 kg m^2 s^-2 mol^-1 K^-1 – 80 kg m^2 s^-2 mol^-1 K^-1.',
                     'In Fig. 1, B was 50 m^-1/2 – 80 m^-1/2.', 'In Fig. 1, B was 50 m^-1 / 2 – 80 m^-1 / 2.',
                     'In Fig. 1, B was 50 m ^ - 1 / 2 – 80 m ^ - 1 / 2.', 'In Fig. 1, B was 50 m⁻¹ / 2 – 80 m⁻¹ / 2.',
                     'In Fig. 1, B was 50 (kg m s^-2) / m^2 – 80 (kg m s^-2) / m^2.',
                     'In Fig. 1, B was 50 (kg m s^(-2)) / m^2 – 80 (kg m s^(-2)) / m^2.',
                     'In Fig. 1, B was 50 J mol^-1 K^-1 – 80 J mol^-1 K^-1.'):
            for raw in ('50', '80'):
                self.expect('error', 'ambiguous_selector_binding', text, dict(valueRefId=raw, barLabel='B'))
        for text in ('In Fig. 1, B was 50 kg m s⁻² – 80 kg m s⁻².', 'In Fig. 1, B was 50 N m – 80 N m.',
                     'In Fig. 1, B was 50 ft · in – 80 ft · in.', 'In Fig. 1, B was 50 W/(m K) – 80 W/(m K).',
                     'In Fig. 1, B was 50 m s^(-2) – 80 m s^(-2).', 'In Fig. 1, B was 50 m^{-1 / 2} – 80 m^{-1 / 2}.',
                     'In Fig. 1, B was 50 m^(-1 / 2) – 80 m^(-1 / 2).', 'In Fig. 1, B was 50 m⁻¹⁄² – 80 m⁻¹⁄².',
                     'In Fig. 1, B was 50 m⁻¹ ⁄ ² – 80 m⁻¹ ⁄ ².', 'In Fig. 1, B was 50 kΩ – 80 kΩ.'):
            self.expect('error', 'ambiguous_selector_binding', text, dict(valueRefId='50', barLabel='B'))
            self.expect('error', 'invalid_value_ref', text, dict(valueRefId='80', barLabel='B'))
        for text in ('In Fig. 1, B ranged from 50 kg to ~80 kg.', 'In Fig. 1, B ranged from 50 kg to ≈80 kg.',
                     'In Fig. 1, B ranged from 50 kg to ∼80 kg.', 'In Fig. 1, B ranged from 50 kg to ≃80 kg.',
                     'In Fig. 1, B ranged from 50 kg to just over 80 kg.', 'In Fig. 1, B ranged from 50 kg to slightly under 80 kg.',
                     'In Fig. 1, B was between 50 kg and about 80 kg.', 'In Fig. 1, B was between 50 kg and approximately 80 kg.',
                     'In Fig. 1, B was between 50 kg and at most 80 kg.', 'In Fig. 1, B was between 50 kg and ∼80 kg.',
                     'In Fig. 1, B was between 50 kg and ≃80 kg.', 'In Fig. 1, B was between 50 kg and just over 80 kg.',
                     'In Fig. 1, B was 50 kg ~ 80 kg.', 'In Fig. 1, B ranged from 50 kg to about 80 kg.'):
            self.expect('error', 'ambiguous_selector_binding', text, dict(valueRefId='50', barLabel='B'))
        self.expect('error', 'invalid_value_ref', 'In Fig. 1, B ranged from 50 kg to ≃80 kg.', dict(valueRefId='80', barLabel='B'))
        self.expect('error', 'ambiguous_selector_binding', 'In Fig. 1, B ranged from about 50 kg to 80 kg.',
                    dict(valueRefId='80', barLabel='B'))
        self.expect('error', 'invalid_value_ref', 'In Fig. 1, A was 50 m^(-2).', dict(valueRefId='-2', barLabel='A'))
        self.expect('consistent', None, 'Fig. 1 shows 50 in A and 70 in B.', dict(valueRefId='50', barLabel='A'))
        self.expect('consistent', None, 'In Fig. 1, A reached 50 kg m/s^2 and B reached 70 kg m/s^2.',
                    dict(valueRefId='50', barLabel='A'))

    def test_bounds_and_confidence_levels_are_held(self):
        for text in ('Fig. 1 shows A at 50. In Fig. 1, B was ≃80 kg.', 'Fig. 1 shows A at 50. In Fig. 1, B was up to 80 kg.',
                     'Fig. 1 shows A at 50. In Fig. 1, B was close to 80 kg.',
                     'Fig. 1 shows A at 50. In Fig. 1, the upper bound for B was 80 kg.',
                     'Fig. 1 shows A at 50. The upper bound for B in Fig. 1 was 80 kg.'):
            self.expect('error', 'invalid_value_ref', text, dict(valueRefId='80', barLabel='B'))
        for text in ('In Fig. 1, B was 70%. In Fig. 1, the 95% CI width for B was 10%.',
                     'In Fig. 1, B was 70%. In Fig. 1, the 95% CI width was 10%.',
                     'In Fig. 1, B was 70%. In Fig. 1, the width of the 95% CI for B was 10%.',
                     'In Fig. 1, B was 70%. In Fig. 1, the width of the 95.0% CI for B was 10%.',
                     'In Fig. 1, B was 70%. In Fig. 1, the width of the 95.0%CI for B was 10%.',
                     'In Fig. 1, B was 70%. In Fig. 1, the width of the 95.0 %CI for B was 10%.',
                     'In Fig. 1, B was 70%. In Fig. 1, the width of the 95 % bias - corrected and accelerated bootstrap CI for B was 10%.',
                     'In Fig. 1, B was 70%. In Fig. 1, the width of the approx. 95% CI for B was 10%.',
                     'In Fig. 1, B was 70%. In Fig. 1, the width of the 95% conf. interval for B was 10%.',
                     'In Fig. 1, B was 70%. In Fig. 1, the width of the two-sided, bias-corrected 95% CI for B was 10%.',
                     'In Fig. 1, B was 70%. In Fig. 1, the width of the 95% bootstrap (BCa) CI (Fig. 1) for B was 10%.',
                     'In Fig. 1, B was 70%. In Fig. 1, the width of the 1,\n000-replicate bootstrap CI for B was 10%.',
                     'In Fig. 1, B was 70%. In Fig. 1, the width of the 1,000-replicate bootstrap CI for B was 10%.',
                     'In Fig. 1, B was 70%. In Fig. 1, the width of the 95% bias-corrected and accelerated bootstrap CI for B was 10%.',
                     'In Fig. 1, B was 70%. In Fig. 1, the width of the 97.5% CI for B was 10%.',
                     'In Fig. 1, B was 70%. In Fig. 1, the width of the 99.9%C.I. for B was 10%.',
                     "In Fig. 1, B was 70%. In Fig. 1, the width of B's 95% CI was 10%.",
                     'In Fig. 1, B was 70%. In Fig. 1, the margin of error for B was 10%.'):
            self.expect('error', 'invalid_value_ref', text, dict(valueRefId='10%', barLabel='B'),
                        panels=measured(Chart().y_axis({100: '100%', 200: '50%', 300: '0%'}).bar(210, 160, 300, 'B'),
                                        'Figure 1. Mean ± SD.'))
        for raw in ('95', '80'):
            self.expect('error', 'invalid_value_ref', 'Fig. 1 shows A at 50. In Fig. 1, B had a 95th percentile of 80 kg.',
                        dict(valueRefId=raw, barLabel='B'))
        pct_panels = measured(Chart().y_axis({100: '100%', 200: '50%', 300: '0%'}).bar(210, 160, 300, 'B'),
                              'Figure 1. Mean ± SD.')
        pct_text = 'In Fig. 1, B was 70% with a 95% upper confidence limit of 80%.'
        self.expect('consistent', None, pct_text, dict(valueRefId='70%', barLabel='B'), panels=pct_panels)
        for raw in ('95%', '80%'):
            self.expect('error', 'invalid_value_ref', pct_text, dict(valueRefId=raw, barLabel='B'), panels=pct_panels)
        for text, bad in (('In Fig. 1, B was 70% (95% conf. lim.: 60%).', ('95%', '60%')),
                          ('In Fig. 1, B was 70% (95% pred. lim.: 60%).', ('95%', '60%')),
                          ('In Fig. 1, B was 70% (95% tol. lim.: 60%).', ('95%', '60%')),
                          ('In Fig. 1, (width of bar is 5%) B was 70%.', ('5%',)),
                          ("In Fig. 1, B was 70% (bar's width: 5%).", ('5%',)),
                          ('In Fig. 1, B was 70% (size of the marker: 5%).', ('5%',)),
                          ('In Fig. 1, B was 70%. In Fig. 1, the width of the 95% bias-corrected & accelerated bootstrap CI for B was 10%.', ('95%', '10%')),
                          ('In Fig. 1, B was 70%. In Fig. 1, the width of the 95% α-adjusted bootstrap CI for B was 10%.', ('95%', '10%')),
                          ('In Fig. 1, B was 70%. In Fig. 1, the width of the 100-replicate bootstrap CI for B was 10%.', ('100', '10%')),
                          ("In Fig. 1, B was 70%. In Fig. 1, the width of the patients' 95% CI for B was 10%.", ('95%', '10%')),
                          ('In Fig. 1, B was 70%. In Fig. 1, the width of the participants’ 95% CI for B was 10%.', ('95%', '10%')),
                          ('In Fig. 1, B was 70% (bootstrap based on 100 replicates).', ('100',)),
                          ('In Fig. 1, B was 70% (100 independent bootstrap replicates).', ('100',)),
                          ('In Fig. 1, B was 70% (bootstrap based on 100 samples).', ('100',)),
                          ('In Fig. 1, B was 70% (bootstrap, 100 replicates).', ('100',)),
                          ('In Fig. 1, B was 70% based on bootstrapping (100 replicates).', ('100',)),
                          ('In Fig. 1, B was 70% based on 100 replicates, using bootstrap resampling.', ('100',)),
                          ('In Fig. 1, B was 70% based on 100 replicates, with bootstrap CIs shown.', ('100',)),
                          ('In Fig. 1, B was 70% with 100 replicates, using bootstrap to compute the CI.', ('100',)),
                          ('In Fig. 1, B was 70% with 100 samples, using bootstrap to compute the CI.', ('100',)),
                          ('In Fig. 1, B was 70% based on 100 samples.', ('100',)),
                          ('In Fig. 1, B was 70% based on 100 patients.', ('100',)),
                          ('In Fig. 1, B achieved a vaccination coverage level of 70% in 100 patients.', ('100',)),
                          ('In Fig. 1, B achieved a vaccination coverage level of 70% in 100 patients (95% CI: 60% to 80%).', ('100', '95%', '60%', '80%')),
                          ('In Fig. 1, within this age range B achieved a vaccination coverage level of 70% in 100 patients.', ('100',)),
                          ('In Fig. 1, the response rate for B at a sample size of 100 was 70% after 10 days.', ('100', '10')),
                          ('In Fig. 1, B reached 70%, as observed in 100 patients in group B.', ('100',)),
                          ('In Fig. 1, B reached 70%; the maximum sample size for B was 100.', ('100',)),
                          ('In Fig. 1, B was 70%. In Fig. 1, the nominal level of 95% was used to compute the CI for B.', ('95%',)),
                          ('In Fig. 1, B was 70% across 2 groups (40 samples, 80 controls).', ('2', '40', '80')),
                          ('In Fig. 1, B was 70%, with 100 subjects in group B.', ('100',)),
                          ('In Fig. 1, B was assessed in 100 patients from 10 sites; B reached 70%.', ('100', '10')),
                          ('In Fig. 1, B was screened in 100 patients; B reached 70%.', ('100',)),
                          ('In Fig. 1, B was assessed for 100 patients; B reached 70%.', ('100',)),
                          ('In Fig. 1, B reached 70%; the CI for B had a nominal level of 95%.', ('95%',)),
                          ('In Fig. 1, B was monitored for 10 days; B reached 70%.', ('10',)),
                          ('In Fig. 1, B was 70% based on 100 samples, 1,000 independent bootstrap replicates.', ('100', '1,000')),
                          ('In Fig. 1, B was 70% at a confidence level of 95%, CI: 50% to 80%.', ('95%', '50%', '80%')),
                          ('In Fig. 1, B was 70% (sample size: 100).', ('100',)),
                          ('In Fig. 1, B was 70% (sample size of 40, 80 screened).', ('40', '80')),
                          ('In Fig. 1, B was 70% in a cohort of 100 patients.', ('100',)),
                          ('In Fig. 1, B was 70% out of 100 tested.', ('100',)),
                          ('In Fig. 1, B was 70% with a sample size of 100.', ('100',)),
                          ('In Fig. 1, B reached 70% (40 participants; 100 replicates for the bootstrap CI).', ('40', '100')),
                          ('In Fig. 1, B was 70%, CI: 50% to 80%.', ('50%', '80%')),
                          ('In Fig. 1, B was 70%, 95% exact, two-sided CI: 50% to 80%.', ('95%', '50%', '80%')),
                          ('In Fig. 1, B was 70% based on 100 samples, with bootstrap CIs shown.', ('100',)),
                          ('In Fig. 1, B was 70% in 100 samples, using bootstrap resampling.', ('100',)),
                          ('In Fig. 1, B was 70% based on a total of 100 samples, using bootstrap resampling.', ('100',)),
                          ('In Fig. 1, B was 70% (100 replicates) using bootstrap resampling.', ('100',)),
                          ('In Fig. 1, B was 70% (100 replicates), using bootstrap resampling.', ('100',)),
                          ('In Fig. 1, B was 70% (day 10, 100 replicates), using bootstrap resampling.', ('100',)),
                          ('In Fig. 1, B was 70% (100 bootstraps).', ('100',)),
                          ('In Fig. 1, B was 70% (95% bootstrap CI was 50% to 80%).', ('95%', '50%', '80%')),
                          ('In Fig. 1, B was 70% (95% two-sided, exact CI: 50% to 80%).', ('95%', '50%', '80%')),
                          ('In Fig. 1, B was 70% (95%, CI 50% to 80%).', ('95%', '50%', '80%')),
                          ('In Fig. 1, B was 70% (95%, CI, 50% to 80%).', ('95%', '50%', '80%')),
                          ('In Fig. 1, B was 70% (95%, CI [.50, .80]).', ('95%', '.50', '.80')),
                          ('In Fig. 1, B was 70% with 95%, CI: 50% to 80%.', ('95%', '50%', '80%')),
                          ('In Fig. 1, B was 70% (95%, bootstrap CI: 50% to 80%).', ('95%', '50%', '80%')),
                          ('In Fig. 1, B was 70% (95%, bootstrap confidence interval: 50% to 80%).', ('95%', '50%', '80%')),
                          ('In Fig. 1, B was 70% (95%, bootstrap confidence interval (CI): 50% to 80%).', ('95%', '50%', '80%')),
                          ('In Fig. 1, B was 70% (100 replicates, 95%, CI: 50% to 80%).', ('100', '95%', '50%', '80%')),
                          ('In Fig. 1, B was 70% (100 samples, 95%, CI: 50% to 80%).', ('100', '95%', '50%', '80%')),
                          ('In Fig. 1, B was 70% (100 bootstrap replicates, 95%, CI: 50% to 80%).', ('100', '95%', '50%', '80%')),
                          ('In Fig. 1, B was 70% (n = 10, 95%, CI: 50% to 80%).', ('10', '95%', '50%', '80%')),
                          ('In Fig. 1, B was 70%, 95% two-sided, exact CI: 50% to 80%.', ('95%', '50%', '80%')),
                          ('In Fig. 1, B was 70%, 95% 2-sided, exact CI: 50% to 80%.', ('95%', '2', '50%', '80%')),
                          ('In Fig. 1, B (70%, 95% two-sided, exact CI: 50% to 80%) led.', ('95%', '50%', '80%')),
                          ('In Fig. 1, B was 70%. In Fig. 1, 95% two-sided, exact CI for B: 50% to 80%.', ('95%', '50%', '80%')),
                          ('In Fig. 1, B was 70% (95% bootstrap percentile, two-sided CI: 50% to 80%).', ('95%', '50%', '80%')),
                          ('In Fig. 1, B was 70% (95% bootstrap-t, two-sided CI: 50% to 80%).', ('95%', '50%', '80%')),
                          ('In Fig. 1, B was 70% (95% Bonferroni-corrected, two-sided CI: 50% to 80%).', ('95%', '50%', '80%')),
                          ('In Fig. 1, B was 70% (95% bootstrap with replacement CI: 50% to 80%).', ('95%', '50%', '80%')),
                          ('In Fig. 1, B was 70% with 95% adjusted, two-sided CI: 50% to 80%.', ('95%', '50%', '80%')),
                          ('In Fig. 1, B was 70% with 95% unadjusted, two-sided CI: 50% to 80%.', ('95%', '50%', '80%')),
                          ('In Fig. 1, B was 70% with 95% two-sided, exact CI shown in blue.', ('95%',)),
                          ('In Fig. 1, B was 70% (95% two-sided, exact CI shown in blue).', ('95%',)),
                          ('In Fig. 1, B was 70% (95% two-sided, exact CI is shown in blue).', ('95%',)),
                          ('In Fig. 1, B was 70% (95% bootstrap (BCa), two-sided CI: 50% to 80%).', ('95%', '50%', '80%')),
                          ('In Fig. 1, B was 70% (bar-width: 5%).', ('5%',)),
                          ('In Fig. 1, B was 70% (bar is 5% wide).', ('5%',)),
                          ('In Fig. 1, B was 70% (line is 5% wide).', ('5%',)),
                          ('In Fig. 1, B was 70% (points are 5% wide).', ('5%',)),
                          ('In Fig. 1, B was 70% (bars, each 5% wide).', ('5%',)),
                          ('In Fig. 1, B was 70% (bars 0.5 pt thick, 5% apart).', ('0.5', '5%')),
                          ('In Fig. 1, B was 70% (bars, e.g. 5% wide).', ('5%',)),
                          ('In Fig. 1, B was 70% using bars (5% wide).', ('5%',)),
                          ('In Fig. 1, B was 70% (bars of width 5%).', ('5%',)),
                          ('In Fig. 1, B was 70% (a line of thickness 5%).', ('5%',)),
                          ('In Fig. 1, B was 70% (bars have a fixed width of 5%).', ('5%',)),
                          ('In Fig. 1, B was 70% (each bar has a width of 5%).', ('5%',)),
                          ('In Fig. 1, B was 70% (5% bar width).', ('5%',)),
                          ('In Fig. 1, B was 70% (bars are 5% apart).', ('5%',)),
                          ('In Fig. 1, B was 70% using 5% wide bars.', ('5%',)),
                          ('In Fig. 1, B was 70%. In Fig. 1, all bars are blue, with B drawn 5% wide.', ('5%',)),
                          ('In Fig. 1, B was 70% (width of the dark blue bar: 5%).', ('5%',)),
                          ('In Fig. 1, B was 70% (spacing between bars: 5%).', ('5%',)),
                          ('In Fig. 1, B was 70% in Monte Carlo simulations.', ()),
                          ('In Fig. 1, B showed 70% survival, bootstrap CIs shown.', ()),
                          ('In Fig. 1, B (70% with confidence intervals shown) led.', ()),
                          ('In Fig. 1, B (70%, bootstrap CIs shown in blue) led.', ()),
                          ('In Fig. 1, B was 70%, and 95% confidence intervals are shown.', ('95%',)),
                          ('In Fig. 1, B was 70%, and 100 bootstrap replicates were used.', ('100',)),
                          ('In Fig. 1, the width of each bar was fixed, and in the final interval B was 70%.', ())):
            self.expect('consistent', None, text, dict(valueRefId='70%', barLabel='B'), panels=pct_panels)
            for raw in bad:
                self.expect('error', 'invalid_value_ref', text, dict(valueRefId=raw, barLabel='B'), panels=pct_panels)
        self.expect('error', 'ambiguous_selector_binding',
                    'In Fig. 1, B showed 50% and 80% survival, bootstrap CIs are shown.',
                    dict(valueRefId='50%', barLabel='B'), panels=pct_panels)
        self.expect('error', 'ambiguous_selector_binding',
                    'In Fig. 1, B was 50% & 80% unadjusted, bootstrap CIs are shown.',
                    dict(valueRefId='50%', barLabel='B'), panels=pct_panels)
        self.expect('error', 'ambiguous_selector_binding',
                    'In Fig. 1, B showed two rates (50%, 80%, both with confidence intervals).',
                    dict(valueRefId='50%', barLabel='B'), panels=pct_panels)
        self.expect('error', 'ambiguous_selector_binding',
                    'In Fig. 1, B showed two rates (50%, 80%, CIs shown in blue).',
                    dict(valueRefId='50%', barLabel='B'), panels=pct_panels)
        self.expect('error', 'ambiguous_selector_binding',
                    'In Fig. 1, B showed two rates (50%, 80% unadjusted, bootstrap CIs shown in blue).',
                    dict(valueRefId='50%', barLabel='B'), panels=pct_panels)
        self.expect('error', 'ambiguous_selector_binding',
                    'In Fig. 1, B showed two rates (50%, 80% unadjusted, bootstrap CIs: 40% to 60% and 70% to 90%).',
                    dict(valueRefId='50%', barLabel='B'), panels=pct_panels)
        self.expect('error', 'ambiguous_selector_binding',
                    'In Fig. 1, B showed two rates: 50%, 80% unadjusted, bootstrap CIs: 40% to 60% and 70% to 90%.',
                    dict(valueRefId='50%', barLabel='B'), panels=pct_panels)
        self.expect('error', 'ambiguous_selector_binding',
                    'In Fig. 1, B showed two rates: 50%, 80% unadjusted, bootstrap CI: 40% to 60%.',
                    dict(valueRefId='50%', barLabel='B'), panels=pct_panels)
        self.expect('error', 'ambiguous_selector_binding',
                    'In Fig. 1, B was 50%, or 80% unadjusted, bootstrap CIs shown.',
                    dict(valueRefId='50%', barLabel='B'), panels=pct_panels)
        self.expect('error', 'ambiguous_selector_binding',
                    'In Fig. 1, B was 50%, and 80% unadjusted, bootstrap CIs in gray.',
                    dict(valueRefId='50%', barLabel='B'), panels=pct_panels)
        self.expect('error', 'ambiguous_selector_binding',
                    'In Fig. 1, B was 50%, and 80% age-adjusted, bootstrap CI shown in blue.',
                    dict(valueRefId='50%', barLabel='B'), panels=pct_panels)
        self.expect('error', 'ambiguous_selector_binding',
                    'In Fig. 1, B had two convergence times (50, 80 iterations), with bootstrap CIs shown.',
                    dict(valueRefId='50', barLabel='B'))
        self.expect('error', 'ambiguous_selector_binding',
                    'In Fig. 1, B had two convergence times (50, 80 iterations), with uncertainty estimated by bootstrap resampling.',
                    dict(valueRefId='50', barLabel='B'))
        self.expect('error', 'ambiguous_selector_binding',
                    'In Fig. 1, B had two convergence times (50, 80 iterations, with bootstrap CIs shown).',
                    dict(valueRefId='50', barLabel='B'))
        self.expect('error', 'ambiguous_selector_binding',
                    'In Fig. 1, B showed two rates (50%, 80% bias-corrected, bootstrap CI: 70% to 90%).',
                    dict(valueRefId='50%', barLabel='B'), panels=pct_panels)
        self.expect('error', 'ambiguous_selector_binding',
                    'There were 60 cases. In Fig. 1, B reported two group sizes (40 observations, 80 samples, CIs shown).',
                    dict(valueRefId='40', barLabel='B'))
        self.expect('error', 'ambiguous_selector_binding',
                    'In Fig. 1, B reported two group sizes (40 observations, 80 samples, with bootstrap CIs shown).',
                    dict(valueRefId='40', barLabel='B'))
        self.expect('consistent', None, 'In Fig. 1, B reached 70 in 100 iterations.', dict(valueRefId='70', barLabel='B'))
        self.expect('error', 'invalid_value_ref', 'In Fig. 1, B reached 70 in 100 iterations.', dict(valueRefId='100', barLabel='B'))
        self.expect('consistent', None, 'In Fig. 1, B reached 70 after 100 iterations.', dict(valueRefId='70', barLabel='B'))
        self.expect('error', 'invalid_value_ref', 'In Fig. 1, B reached 70 after 100 iterations.', dict(valueRefId='100', barLabel='B'))
        self.expect('consistent', None, 'In Fig. 1, B was detected in 70 samples.', dict(valueRefId='70', barLabel='B'))
        self.expect('consistent', None, 'In Fig. 1, B was detected in 70 patients at day 5.', dict(valueRefId='70', barLabel='B'))
        self.expect('consistent', None, 'In Fig. 1, B was detected in 70 patients (95% CI: 60 to 80).', dict(valueRefId='70', barLabel='B'))
        self.expect('consistent', None, 'In Fig. 1, B was detected in 70 patients out of 100.', dict(valueRefId='70', barLabel='B'))
        self.expect('error', 'invalid_value_ref', 'In Fig. 1, B was detected in 70 patients out of 100.', dict(valueRefId='100', barLabel='B'))
        self.expect('consistent', None, 'In Fig. 1, B was detected in 70 patients (sample size 100).', dict(valueRefId='70', barLabel='B'))
        self.expect('error', 'invalid_value_ref', 'In Fig. 1, B was detected in 70 patients (sample size 100).', dict(valueRefId='100', barLabel='B'))
        self.expect('consistent', None, 'In Fig. 1, B was detected in 70 patients within 10 days.', dict(valueRefId='70', barLabel='B'))
        self.expect('error', 'invalid_value_ref', 'In Fig. 1, B was detected in 70 patients within 10 days.', dict(valueRefId='10', barLabel='B'))
        self.expect('consistent', None, 'In Fig. 1, B was assessed in 100 patients; B occurred in 70 cases.', dict(valueRefId='70', barLabel='B'))
        self.expect('error', 'invalid_value_ref', 'In Fig. 1, B was assessed in 100 patients; B occurred in 70 cases.', dict(valueRefId='100', barLabel='B'))
        self.expect('consistent', None, 'In Fig. 1, B occurred in 70 cases in 100 trials.', dict(valueRefId='70', barLabel='B'))
        self.expect('error', 'invalid_value_ref', 'In Fig. 1, B occurred in 70 cases in 100 trials.', dict(valueRefId='100', barLabel='B'))
        self.expect('error', 'ambiguous_selector_binding',
                    'In Fig. 1, B had 2 groups (40 samples, 80 controls).', dict(valueRefId='2', barLabel='B'))
        self.expect('error', 'ambiguous_selector_binding',
                    'In Fig. 1, B had 2 groups (40 samples, 80 controls).', dict(valueRefId='80', barLabel='B'))
        self.expect('error', 'ambiguous_selector_binding',
                    'In Fig. 1, B was detected (in 40 patients [treated], 80 screened).', dict(valueRefId='80', barLabel='B'))
        self.expect('error', 'ambiguous_selector_binding',
                    'In Fig. 1, B was detected (in 40 patients, 80, including controls).', dict(valueRefId='80', barLabel='B'))
        self.expect('error', 'ambiguous_selector_binding',
                    'In Fig. 1, B was detected (in 40 samples, 80 tested in total).', dict(valueRefId='80', barLabel='B'))
        single_b = Chart().y_axis({100: '100%', 200: '50%', 300: '0%'}).bar(200, 160, 300, 'B').panels()
        self.expect('error', 'ambiguous_selector_binding',
                    'In Fig. 1, B was 70%, with 100 widgets.', dict(valueRefId='100'), panels=single_b)
        self.expect('consistent', None,
                    'In Fig. 1, B was 70%, with 100 widgets.', dict(valueRefId='70%'), panels=single_b)
        self.expect('error', 'ambiguous_selector_binding',
                    'In Fig. 1, B was about 70%, with 100 widgets.', dict(valueRefId='100'), panels=single_b)
        self.expect('consistent', None,
                    'In Fig. 1, A was detected in 50 patients, and B was detected in 70 patients within 10 days.',
                    dict(valueRefId='70', barLabel='B'))
        self.expect('error', 'invalid_value_ref',
                    'In Fig. 1, A was detected in 50 patients, and B was detected in 70 patients within 10 days.',
                    dict(valueRefId='10', barLabel='B'))
        self.expect('error', 'ambiguous_selector_binding',
                    'In Fig. 1, B reached 70%; the maximum layer count for B was 5.',
                    dict(valueRefId='5', barLabel='B', metricKind='max'), panels=pct_panels)
        self.expect('error', 'ambiguous_selector_binding',
                    'In Fig. 1, B reached 70% compared with A; B used 5 layers.',
                    dict(valueRefId='5', barLabel='B'), panels=pct_panels)
        self.expect('error', 'ambiguous_selector_binding',
                    'B used 5 layers in Fig. 1; B reached 70% in Figs. 1 and 2.',
                    dict(valueRefId='5', barLabel='B'), panels=pct_panels)
        self.expect('error', 'ambiguous_selector_binding',
                    'Fig. 1 shows 30 at day 10 (day 20 follow-up); 5 layers were used at day 10.',
                    dict(valueRefId='5', xValue='10'), panels=LINE)
        self.expect('error', 'ambiguous_selector_binding',
                    'Fig. 1 shows 30 at day 10; the maximum number of layers was 5.',
                    dict(valueRefId='5', metricKind='max'), panels=LINE)
        self.expect('error', 'ambiguous_selector_binding',
                    'In Fig. 1, B reached 70% at day 10; B used 5 layers at day 20.',
                    dict(valueRefId='5', barLabel='B'), panels=pct_panels)
        self.expect('error', 'invalid_value_ref',
                    'In Fig. 1, A reached 50%, and B was prescribed for 100 patients.',
                    dict(valueRefId='100', barLabel='B'), panels=pct_panels)
        self.assertEqual(
            list(code._token_roles('In Fig. 1, the nominal level of 95% was used to compute the CI for B.').values()),
            ['label', 'confidence_level'])
        self.expect('error', 'ambiguous_selector_binding',
                    'In Fig. 1, the response rate was 70%, with 100 questionnaires completed by group B.',
                    dict(valueRefId='100', barLabel='B'), panels=single_b)
        self.expect('error', 'ambiguous_selector_binding',
                    'In Fig. 1, the response rate was 70%, with 100 questionnaires completed by group B.',
                    dict(valueRefId='100'), panels=single_b)
        self.expect('error', 'ambiguous_selector_binding',
                    'In Fig. 1, A averaged 50. Its maximum was 50.', dict(valueRefId=('50', 1), metricKind='max'))
        self.expect('error', 'ambiguous_selector_binding',
                    'In Fig. 1, A averaged 50. In Fig. 1, its maximum was 50.', dict(valueRefId=('50', 1), metricKind='max'))
        self.expect('error', 'ambiguous_selector_binding',
                    'In Fig. 1, A averaged 50. For this group, the maximum was 50 in Fig. 1.',
                    dict(valueRefId=('50', 1), metricKind='max'))
        self.expect('consistent', None, 'In Fig. 1, A averaged 50. The maximum across all groups was 70.',
                    dict(valueRefId='70', metricKind='max'))
        self.expect('consistent', None, 'Fig. 1 shows a minimum of 10 and a maximum of 50.',
                    dict(valueRefId='10', metricKind='min'), panels=LINE)
        self.expect('consistent', None, 'Fig. 1 shows a minimum of 10 and a maximum of 50.',
                    dict(valueRefId='50', metricKind='max'), panels=LINE)
        self.expect('consistent', None, 'In Fig. 1, B was observed in 70 patients within 10 days.',
                    dict(valueRefId='70', barLabel='B'))
        self.expect('error', 'invalid_value_ref', 'In Fig. 1, B was observed in 70 patients within 10 days.',
                    dict(valueRefId='10', barLabel='B'))
        self.expect('error', 'invalid_value_ref', 'In Fig. 1, A reached 50%, and B was prescribed to 100 patients.',
                    dict(valueRefId='100', barLabel='B'), panels=pct_panels)
        self.expect('error', 'ambiguous_selector_binding',
                    'In Fig. 1, the response rate averaged 70%, with 100 questionnaires completed by group B.',
                    dict(valueRefId='100'), panels=single_b)
        self.expect('error', 'ambiguous_selector_binding',
                    'Fig. 1 shows 30 at day 10; 5 layers were used at day 20.',
                    dict(valueRefId='5', xValue='20'), panels=LINE)
        self.expect('error', 'ambiguous_selector_binding',
                    'Fig. 1 shows 30 at day 10, and 5 layers were used at day 20.',
                    dict(valueRefId='5', xValue='20'), panels=LINE)
        self.assertEqual(
            list(code._token_roles('In Fig. 1, the sample size of group B was 100.').values()),
            ['label', 'sample_size'])
        self.assertEqual(
            list(code._token_roles('In Fig. 1, the bootstrap interval for B had a nominal level of 95%.').values()),
            ['label', 'confidence_level'])
        self.assertEqual(
            list(code._token_roles('In Fig. 1, the nominal coverage level of 95% was used to compute the CI for B.').values()),
            ['label', 'confidence_level'])
        self.expect('error', 'ambiguous_selector_binding',
                    'In Fig. 1, A averaged 50, and its maximum was 50.', dict(valueRefId=('50', 1), metricKind='max'))
        self.expect('error', 'ambiguous_selector_binding',
                    'In Fig. 1, A averaged 50; its maximum was 50.', dict(valueRefId=('50', 1), metricKind='max'))
        self.expect('error', 'ambiguous_selector_binding',
                    'In Fig. 1, A increased; its peak was 50.', dict(valueRefId='50', metricKind='max'))
        num_bars = (Chart().y_axis({100: '100', 200: '50', 300: '0'})
                    .bar(120, 200, 300, '10').bar(180, 160, 300, '20').bar(240, 140, 300, '30').panels())
        self.expect('error', 'ambiguous_selector_binding',
                    'In Fig. 1, group 10 averaged 50; its maximum was 50.', dict(valueRefId=('50', 1), metricKind='max'), panels=num_bars)
        self.expect('error', 'invalid_value_ref',
                    'Fig. 1 shows a mean of 10 (sample size 20).', dict(valueRefId='20', xValueRefId='10'), panels=LINE)
        self.expect('error', 'invalid_x_selector',
                    'Fig. 1 shows a mean of 10 (other value 20).', dict(valueRefId='20', xValueRefId='10'), panels=LINE)
        self.expect('error', 'invalid_x_selector',
                    'Fig. 1 shows a mean of 10 (other value 20).', dict(valueRefId='20', xValue='10'), panels=LINE)
        self.expect('error', 'ambiguous_selector_binding',
                    'In Fig. 1, B had two convergence times (50 (n = 10), 80 iterations, with bootstrap CIs shown).',
                    dict(valueRefId='50', barLabel='B'))
        self.expect('error', 'ambiguous_selector_binding',
                    'In Fig. 1, B rose from 50 runs to 80 runs, with bootstrap CIs shown.',
                    dict(valueRefId='50', barLabel='B'))
        self.expect('consistent', None,
                    'In Fig. 1, B yielded 70 samples, with uncertainty estimated by bootstrap resampling.',
                    dict(valueRefId='70', barLabel='B'))
        self.expect('consistent', None,
                    'In Fig. 1, B had a total of 70 samples, with uncertainty estimated by bootstrap resampling.',
                    dict(valueRefId='70', barLabel='B'))
        self.expect('error', 'ambiguous_selector_binding',
                    'In Fig. 1, B required 50, and 80 iterations, with bootstrap percentile CIs shown.',
                    dict(valueRefId='50', barLabel='B'))
        self.expect('error', 'ambiguous_selector_binding',
                    'In Fig. 1, B was 50% and 80% in Monte Carlo simulations.',
                    dict(valueRefId='50%', barLabel='B'), panels=pct_panels)
        self.expect('error', 'ambiguous_selector_binding',
                    'In Fig. 1, B was 50% and 80% for the wide bars.',
                    dict(valueRefId='50%', barLabel='B'), panels=pct_panels)
        self.expect('error', 'ambiguous_selector_binding',
                    'In Fig. 1, B was 50% and 80% disease-free, bootstrap CIs are displayed.',
                    dict(valueRefId='50%', barLabel='B'), panels=pct_panels)
        self.expect('error', 'ambiguous_selector_binding',
                    'In Fig. 1, B yielded 50 and 80 samples, with bootstrap CIs shown.',
                    dict(valueRefId='50', barLabel='B'))
        for text in ('In Fig. 1, B was 70% with confidence intervals shown.',
                     'In Fig. 1, B was 70% across prediction horizons.',
                     'In Fig. 1, B was 70% including confidence intervals.'):
            self.expect('consistent', None, text, dict(valueRefId='70%', barLabel='B'), panels=pct_panels)
        for text in ('In Fig. 1, B ranged from 50% to 80% with confidence intervals shown.',
                     'In Fig. 1, B ranged from 50% to 80% across prediction horizons.',
                     'In Fig. 1, B ranged from 50% to 80% including confidence intervals.'):
            for raw in ('50%', '80%'):
                self.expect('error', 'ambiguous_selector_binding', text, dict(valueRefId=raw, barLabel='B'), panels=pct_panels)
        for text in ('In Fig. 1, B ranged from 50% to 80% confidence intervals.',
                     'In Fig. 1, B was between 50% and 80% confidence intervals.',
                     'In Fig. 1, B was 50% – 80% CI.'):
            self.expect('error', 'ambiguous_selector_binding', text, dict(valueRefId='50%', barLabel='B'), panels=pct_panels)
            self.expect('error', 'invalid_value_ref', text, dict(valueRefId='80%', barLabel='B'), panels=pct_panels)
        for text, bad_refs in (
                ('In Fig. 1, B was 70% (95%confidence interval: 50% to 80%).', ('95%', '50%', '80%')),
                ('In Fig. 1, B was 70% (95%credible interval: 50% to 80%).', ('95%', '50%', '80%')),
                ('In Fig. 1, B was 70% (95% 2-sided CI: 50% to 80%).', ('95%', '2', '50%', '80%')),
                ('In Fig. 1, B was 70% (95% 2 sided CI: 50% to 80%).', ('95%', '2', '50%', '80%')),
                ('In Fig. 1, B was 70% (95% 2 - sided CI: 50% to 80%).', ('95%', '2', '50%', '80%')),
                ('In Fig. 1, B was 70% (2 sided 95% CI: 50% to 80%).', ('95%', '2', '50%', '80%')),
                ('In Fig. 1, B was 70% (95% bias-corrected and accelerated CI: 50% to 80%).', ('95%', '50%', '80%')),
                ('In Fig. 1, B was 70% (95% moving-block bootstrap CI: 50% to 80%).', ('95%', '50%', '80%')),
                ('In Fig. 1, B was 70% (95% in-sample prediction interval: 50% to 80%).', ('95%', '50%', '80%')),
                ('In Fig. 1, B was 70% (95% in - sample prediction interval: 50% to 80%).', ('95%', '50%', '80%')),
                ('In Fig. 1, B was 70% (95% in-\nsample prediction interval: 50% to 80%).', ('95%', '50%', '80%')),
                ('In Fig. 1, B was 70% (95% moving-\nblock bootstrap CI: 50% to 80%).', ('95%', '50%', '80%')),
                ('In Fig. 1, B was 70% (95% with - replacement bootstrap CI: 50% to 80%).', ('95%', '50%', '80%')),
                ('In Fig. 1, B was 70% (95% C.I.: 50% to 80%).', ('95%', '50%', '80%')),
                ('In Fig. 1, B was 70% (95% Cr.I.: 50% to 80%).', ('95%', '50%', '80%')),
                ('In Fig. 1, B was 70% (95% C.I. width: 10%).', ('95%', '10%')),
                ('In Fig. 1, B was 70% (95% Cr.I. width: 10%).', ('95%', '10%')),
                ('In Fig. 1, B was 70% (95% P.I. width: 10%).', ('95%', '10%')),
                ('In Fig. 1, B was 70%, 95% CI margin of error: 10%.', ('95%', '10%')),
                ('In Fig. 1, B was 70%, 95% CI half width: 10%.', ('95%', '10%')),
                ('In Fig. 1, B was 70%, 95% CI half\u2011width: 10%.', ('95%', '10%')),
                ('In Fig. 1, B was 70%, 95% CI half–width: 10%.', ('95%', '10%')),
                ('In Fig. 1, B was 70%, 95% CI half - width: 10%.', ('95%', '10%')),
                ('In Fig. 1, B was 70%, 95% CI half-\nwidth: 10%.', ('95%', '10%')),
                ('In Fig. 1, B was 70%, 95% C.I.: 50% to 80%.', ('95%', '50%', '80%')),
                ('In Fig. 1, B was 70% (95% one–sided confidence interval: 50% to 80%).', ('95%', '50%', '80%'))):
            self.expect('consistent', None, text, dict(valueRefId='70%', barLabel='B'), panels=pct_panels)
            for raw in bad_refs:
                self.expect('error', 'invalid_value_ref', text, dict(valueRefId=raw, barLabel='B'), panels=pct_panels)
        self.expect('consistent', None, 'In Fig. 1, B was 70 kg with an upper confidence limit of 80 kg.',
                    dict(valueRefId='70', barLabel='B'))
        self.expect('error', 'invalid_value_ref', 'In Fig. 1, B was 70 kg with an upper confidence limit of 80 kg.',
                    dict(valueRefId='80', barLabel='B'))
        for text in ('In Fig. 1, B was 70 kg (95% CI: 50 kg to 80 kg).',
                     'In Fig. 1, B was 70 kg (Range: 50 kg / 80 kg).',
                     'In Fig. 1, B was 70 kg with a range from min 50 kg to max 80 kg.',
                     'In Fig. 1, B was 70 kg, 95% CI: lower 50 kg to upper 80 kg.',
                     'In Fig. 1, B was 70 kg (min: 50 kg, max: 80 kg).',
                     'In Fig. 1, B was 70 kg (lower quartile: 50 kg, upper quartile: 80 kg).',
                     'In Fig. 1, B was 70 kg (95% CI: lower bound 50 kg, upper bound 80 kg).',
                     'In Fig. 1, B was 70 kg, lower bound 50 kg, upper bound 80 kg.',
                     'In Fig. 1, B was 70 kg (95% CI: 50 kg m s^-2 to 80 kg m s^-2).',
                     'In Fig. 1, B was 70 kg (95% CI: 50 (kg m s^(-2)) / m^2 to 80 (kg m s^(-2)) / m^2).',
                     'In Fig. 1, B was 70 kg (IQR: 50 kg – 80 kg).'):
            self.expect('consistent', None, text, dict(valueRefId='70', barLabel='B'))
            for raw in ('50', '80'):
                self.expect('error', 'invalid_value_ref', text, dict(valueRefId=raw, barLabel='B'))

    def test_r54_structural_invariants(self):
        pct_panels = measured(Chart().y_axis({100: '100%', 200: '50%', 300: '0%'}).bar(210, 160, 300, 'B'),
                              'Figure 1. Mean ± SD.')
        single_b = Chart().y_axis({100: '100%', 200: '50%', 300: '0%'}).bar(200, 160, 300, 'B').panels()
        self.assertEqual(
            list(code._token_roles('In Fig. 1, the sample size of group 2 was 100 for B.').values()),
            ['label', 'entity_label', 'sample_size'])
        self.assertEqual(
            list(code._token_roles('In Fig. 1, the sample size of 2 groups was 100 for B.').values()),
            ['label', 'ordinal', 'sample_size'])
        self.assertEqual(
            list(code._token_roles('In Fig. 1, the sample size of the 2 groups was 100 for B.').values()),
            ['label', 'sample_size', 'sample_size'])
        self.assertEqual(
            list(code._token_roles('In Fig. 1, the coverage level of 95% was used to compute the CI for B.').values()),
            ['label', 'confidence_level'])
        self.assertEqual(
            list(code._token_roles('In Fig. 1, the coverage level of 95% for B was used, with bootstrap CIs computed.').values()),
            ['label', 'confidence_level'])
        for text, raw, panels in (
                ('In Fig. 1, B maintained a nominal level of 70% for 10 days.', '70%', pct_panels),
                ('In Fig. 1, during the first interval B achieved a vaccination coverage level of 70% after 10 days.', '70%', pct_panels),
                ('In Fig. 1, B rose to 70 cases after 10 days.', '70', BARS)):
            self.expect('consistent', None, text, dict(valueRefId=raw, barLabel='B'), panels=panels)
            self.expect('error', 'invalid_value_ref', text, dict(valueRefId='10', barLabel='B'), panels=panels)
        for ws in ('\n', '  ', '\u00a0', '\u2009'):
            self.expect('error', 'invalid_value_ref',
                        f'In Fig. 1, B reached 70%. As{ws}observed in 100 patients in group B, the response persisted.',
                        dict(valueRefId='100', barLabel='B'), panels=pct_panels)
        self.expect('error', 'invalid_value_ref',
                    'In Fig. 1, A reached 50%, and B was prescribed to the first 100 patients.',
                    dict(valueRefId='100', barLabel='B'), panels=pct_panels)
        self.expect('error', 'ambiguous_selector_binding',
                    'In Fig. 1, after treatment the response rate was 70%, with 100 questionnaires completed by group B.',
                    dict(valueRefId='100', barLabel='B'), panels=single_b)
        self.expect('error', 'ambiguous_selector_binding',
                    'In Fig. 1, B used 5 layers, with 70% accuracy.', dict(valueRefId='5', barLabel='B'), panels=pct_panels)
        for text in ('Fig. 1 shows a minimum of 10; the maximum number of layers was 5.',
                     'Fig. 1 shows a minimum of 10 and the maximum number of layers was 5.',
                     'Fig. 1 shows a minimum of 10 and a maximum of 5 layers.'):
            self.expect('error', 'ambiguous_selector_binding', text, dict(valueRefId='5', metricKind='max'), panels=LINE)
        for text in ('Fig. 1 shows 30 at day 10, and the team used 5 layers at day 20.',
                     'Fig. 1 shows 30 at day 10, and 5 layers were also used at day 20.',
                     'Fig. 1 shows 30 at day 10; the depth was 5 at day 20.'):
            self.expect('error', 'ambiguous_selector_binding', text, dict(valueRefId='5', xValue='20'), panels=LINE)
        self.expect('consistent', None, 'Fig. 1 shows 30 at day 10; it shows 50 at day 20.',
                    dict(valueRefId='50', xValue='20'), panels=LINE)
        for text in ('In Fig. 1, A averaged 50. Across all visits, the same group peaked at 50.',
                     'In Fig. 1, A averaged 50. It peaked at 50 in Fig. 1.',
                     'In Fig. 1, A averaged 50. Overall, the group peaked at 50 in Fig. 1.'):
            self.expect('error', 'ambiguous_selector_binding', text, dict(valueRefId=('50', 1), metricKind='max'))
        self.expect('error', 'ambiguous_selector_binding',
                    'In Fig. 1, A averaged 50. Across all groups, the maximum number of layers was 5.',
                    dict(valueRefId='5', metricKind='max'))

    def test_r55_clause_subject_and_full_unit_invariants(self):
        pct_panels = measured(Chart().y_axis({100: '100%', 200: '50%', 300: '0%'}).bar(210, 160, 300, 'B'),
                              'Figure 1. Mean ± SD.')
        for text, expected in (
                ('In Fig. 1, the sample size of group #2 was 100 for B.', ['label', 'entity_label', 'sample_size']),
                ('In Fig. 1, the sample size for B was exactly 100.', ['label', 'sample_size']),
                ('In Fig. 1, the sample size for B increased to 100 patients.', ['label', 'sample_size']),
                ('In Fig. 1, the CI for B had a reported coverage level of 95%.', ['label', 'confidence_level']),
                ('In Fig. 1, the interval (CI) for B had a nominal level of 95%.', ['label', 'confidence_level']),
                ('In Fig. 1, the interval (95% CI) for B had a nominal level of 95%.', ['label', 'confidence_level', 'confidence_level']),
                ('In Fig. 1, a 95% coverage level was used to compute the CI for B.', ['label', 'confidence_level']),
                ('In Fig. 1, the sample size for B was 50% of the target.', ['label', 'sample_size'])):
            self.assertEqual(list(code._token_roles(text).values()), expected, text)
        self.expect('error', 'ambiguous_selector_binding',
                    'In Fig. 1, B achieved a coverage level of 70% using 5 sensors; the 95% CI was reported separately.',
                    dict(valueRefId='5', barLabel='B'), panels=pct_panels)
        self.expect('error', 'ambiguous_selector_binding',
                    'In Fig. 1, B achieved a coverage level of 70% using 5 sensors, with bootstrap CIs computed.',
                    dict(valueRefId='5', barLabel='B'), panels=pct_panels)
        self.expect('consistent', None, 'In Fig. 1, B was first detected in 70 patients at 5 sites.',
                    dict(valueRefId='70', barLabel='B'))
        self.expect('error', 'invalid_value_ref', 'In Fig. 1, B was first detected in 70 patients at 5 sites.',
                    dict(valueRefId='5', barLabel='B'))
        self.expect('error', 'invalid_value_ref',
                    'In Fig. 1, B was prescribed to the second 100 patients. In Fig. 1, B reached 70%.',
                    dict(valueRefId='100', barLabel='B'), panels=pct_panels)
        for text in ('Fig. 1 shows 30 m at day 10; it shows 5 ms at day 20.',
                     'Fig. 1 shows 30 mg at day 10; it shows 5 mg per kg at day 20.',
                     'Fig. 1 shows 30 mM at day 10; it shows 5 mm at day 20.',
                     'Fig. 1 shows 30% at day 10; it shows 5 at day 20.'):
            self.expect('error', 'ambiguous_selector_binding', text, dict(valueRefId='5', xValue='20'), panels=LINE)
        self.expect('consistent', None, 'Fig. 1 shows 30 at day 10 and the curve reached 50 at day 20.',
                    dict(valueRefId='50', xValue='20'), panels=LINE)
        self.expect('error', 'ambiguous_selector_binding',
                    'Fig. 1 shows a minimum of 10 and the number of layers reached a maximum of 15.',
                    dict(valueRefId='15', metricKind='max'), panels=LINE)
        self.expect('error', 'ambiguous_selector_binding',
                    'In Fig. 1, A averaged 50. Across all groups, the layer count had a maximum of 5.',
                    dict(valueRefId='5', metricKind='max'))
        self.expect('consistent', None, 'In Fig. 1, A averaged 50. The maximum response across all groups was 70.',
                    dict(valueRefId='70', metricKind='max'))

    def test_r56_regressions_and_guards(self):
        pct_panels = measured(Chart().y_axis({100: '100%', 200: '50%', 300: '0%'}).bar(210, 160, 300, 'B'),
                              'Figure 1. Mean ± SD.')
        for text, expected in (
                ('In Fig. 1, the response rate for B was calculated (sample size for B: 100).', ['label', 'sample_size']),
                ('In Fig. 1, the CI for B had a nominal level = 95%.', ['label', 'confidence_level']),
                ('In Fig. 1, B used a nominal level of 95% to compute the CI.', ['label', 'confidence_level']),
                ('In Fig. 1, B had a confidence interval (nominal level of 95%).', ['label', 'confidence_level']),
                ('In Fig. 1, the response rate for B was not observed in 100 patients.', ['label', 'ordinal'])):
            self.assertEqual(list(code._token_roles(text).values()), expected, text)
        self.expect('error', 'label_outside_clause', 'In Fig. 1, the mean was 70 (total sample 10 patients).',
                    dict(valueRefId='70', barLabel='10'), panels=numbered_bars())
        self.expect('error', 'ambiguous_selector_binding',
                    'In Fig. 1, the response rate for B at a fixed sample size of 100 was 70%; B used 5 sensors.',
                    dict(valueRefId='5', barLabel='B'), panels=pct_panels)
        self.expect('error', 'ambiguous_selector_binding',
                    'In Fig. 1, B achieved a vaccination coverage level of 70%, with confidence intervals shown; B used 5 sensors.',
                    dict(valueRefId='5', barLabel='B'), panels=pct_panels)
        self.expect('error', 'ambiguous_selector_binding',
                    'In Fig. 1, B in the study totaled 70 cases; B used 5 sensors.', dict(valueRefId='5', barLabel='B'))
        self.expect('error', 'ambiguous_selector_binding',
                    'Fig. 1 shows a minimum score of 10 and a maximum height of 15.',
                    dict(valueRefId='15', metricKind='max'), panels=LINE)
        self.expect('error', 'ambiguous_selector_binding',
                    'In Fig. 1, A averaged 50. The network used 3 layers. Across all groups, the maximum was 5 layers.',
                    dict(valueRefId='5', metricKind='max'))
        self.expect('consistent', None,
                    'In Fig. 1, B achieved a vaccination coverage level of 70%, with confidence intervals shown.',
                    dict(valueRefId='70%', barLabel='B'), panels=pct_panels)
        self.expect('consistent', None, 'In Fig. 1, B reached 70% (CI computed at a nominal level of 95%).',
                    dict(valueRefId='70%', barLabel='B'), panels=pct_panels)
        self.expect('error', 'invalid_value_ref', 'In Fig. 1, B reached 70% (CI computed at a nominal level of 95%).',
                    dict(valueRefId='95%', barLabel='B'), panels=pct_panels)

    def test_r57_positive_predicate_and_guards(self):
        pct_panels = measured(Chart().y_axis({100: '100%', 200: '50%', 300: '0%'}).bar(210, 160, 300, 'B'),
                              'Figure 1. Mean ± SD.')
        for text, expected in (
                ('In Fig. 1, adjusting for age reduced sample size for B from 150 to 100.', ['label', 'sample_size', 'sample_size']),
                ('In Fig. 1, the response rate for B was calculated (sample size for B, after exclusions, was 100).', ['label', 'sample_size']),
                ('In Fig. 1, B was prescribed to the original 100 patients.', ['label', 'ordinal']),
                ('In Fig. 1, B was not observed in any of the 100 patients.', ['label', 'ordinal']),
                ("In Fig. 1, B didn't occur in 100 patients.", ['label', 'ordinal']),
                ('In Fig. 1, B did not actually occur in 100 patients.', ['label', 'ordinal']),
                ('In Fig. 1, B used a nominal level of 95%, with the resulting CI shown in blue.', ['label', 'confidence_level']),
                ('In Fig. 1, B had a nominal level of 95% (CI: 50% to 80%).', ['label', 'confidence_level', 'interval_bound', 'interval_bound'])):
            self.assertEqual(list(code._token_roles(text).values()), expected, text)
        for text, raw, panels in (
                ('In Fig. 1, B used 5 sensors (sample size was 100 and response rate was 70%).', '5', pct_panels),
                ('In Fig. 1, B estimated vaccination coverage at 70% with confidence intervals shown; B used 5 surveys.', '5', pct_panels),
                ('In Fig. 1, the response rate for B was estimated using 5 sensors (CI computed at a nominal level of 95%).', '5', pct_panels),
                ('In Fig. 1, A averaged 50. In Fig. 1, A used 3 layers.', '3', BARS)):
            lbl = 'A' if raw == '3' else 'B'
            self.expect('error', 'ambiguous_selector_binding', text, dict(valueRefId=raw, barLabel=lbl), panels=panels)
        for text in ('In Fig. 1, A improved. The models used 3 layers. Across all groups, the maximum was 5.',
                     'In Fig. 1, A had a minimum score of 50. Across all groups, the maximum height was 5.',
                     'In Fig. 1, A improved; the network used 3 layers. Across all groups, the maximum was 5 layers.'):
            self.expect('error', 'ambiguous_selector_binding', text, dict(valueRefId='5', metricKind='max'))
        self.expect('consistent', None, 'In Fig. 1, B was first detected in 70 patients at the original 5 sites.',
                    dict(valueRefId='70', barLabel='B'))
        self.expect('consistent', None, 'In Fig. 1, B estimated vaccination coverage at 70% with confidence intervals shown.',
                    dict(valueRefId='70%', barLabel='B'), panels=pct_panels)
        self.expect('consistent', None, 'In Fig. 1, A reached 50. A remained at 50.',
                    dict(valueRefId=('50', 1), barLabel='A'))

    def test_r58_unified_evidence_and_non_blocking_restores(self):
        pct_panels = measured(Chart().y_axis({100: '100%', 200: '50%', 300: '0%'}).bar(210, 160, 300, 'B'),
                              'Figure 1. Mean ± SD.')
        for text, expected in (
                ('In Fig. 1, B was evaluated (sample size for men and women was 100).', ['label', 'sample_size']),
                ('In Fig. 1, B was evaluated (sample size for B, after 3 exclusions, fell to 100).', ['label', 'sample_size', 'sample_size']),
                ('In Fig. 1, B estimated a nominal coverage level of 95%, with the CI computed separately.', ['label', 'confidence_level'])):
            self.assertEqual(list(code._token_roles(text).values()), expected, text)
        for text, raw, lbl, panels in (
                ('In Fig. 1, the response rate for B at a reduced sample size of 100 was 70%; the significance threshold for B was 5%.', '5%', 'B', pct_panels),
                ('In Fig. 1, B achieved vaccination coverage of 70% (CI: 50% to 80%); the threshold for B was 5%.', '5%', 'B', pct_panels),
                ('In Fig. 1, A averaged 50. The number of layers for A was 3.', '3', 'A', BARS),
                ('In Fig. 1, B reached 70%. B was trained to achieve 50%.', '50%', 'B', pct_panels),
                ('In Fig. 1, B reached 70%. B was compared with a control whose response rate was 50%.', '50%', 'B', pct_panels),
                ('In Fig. 1, B had a response rate of 70%. B had a sampling rate of 5%.', '5%', 'B', pct_panels),
                ('In Fig. 1, A had a score of 50. In Fig. 1, A had a height of 50 cm. A had a score of 3 cm.', '3', 'A', BARS),
                ('In Fig. 1, B was trained using a total of 5 layers.', '5', 'B', BARS),
                ('In Fig. 1, model B (5 layers) was trained.', '5', 'B', BARS)):
            self.expect('error', 'ambiguous_selector_binding', text, dict(valueRefId=raw, barLabel=lbl), panels=panels)
        for text in ('In Fig. 1, the minimum score for A was 50. Across all groups, the maximum height was 5.',
                     'In Fig. 1, A shows growth. A used 3 layers. The maximum across all groups was 5 layers.'):
            self.expect('error', 'ambiguous_selector_binding', text, dict(valueRefId='5', metricKind='max'))
        for text in ('In Fig. 1, B was measured at 70%.', 'In Fig. 1, B = 70%.',
                     'In Fig. 1, B (not the control) reached 70%.',
                     'In Fig. 1, B achieved vaccination coverage of 70% (CI: 50% to 80%).',
                     'In Fig. 1, the response rate for B at a reduced sample size of 100 was 70%.'):
            self.expect('consistent', None, text, dict(valueRefId='70%', barLabel='B'), panels=pct_panels)
        self.expect('consistent', None,
                    'In Fig. 1, A averaged 50. In Fig. 2, B measured 5 kg. Across all groups, the maximum response in Fig. 1 was 70.',
                    dict(valueRefId='70', metricKind='max'))

    def test_r59_subject_unit_raising_and_cross_sent_guards(self):
        pct_panels = measured(Chart().y_axis({100: '100%', 200: '50%', 300: '0%'}).bar(210, 160, 300, 'B'),
                              'Figure 1. Mean ± SD.')
        for text, expected in (
                ('In Fig. 1, B was evaluated (sample size for B, in phase 2, was 100).', ['label', 'entity_label', 'sample_size']),
                ('In Fig. 1, B was evaluated (sample size for B, after 3 exclusions, with 2 replacements, was 100).',
                 ['label', 'sample_size', 'sample_size', 'sample_size']),
                ('In Fig. 1, for the study the sample size for B was 50% of the target.', ['label', 'sample_size']),
                ('In Fig. 1, B had a target coverage level of 95% (CI based on 100 bootstrap replicates).',
                 ['label', 'confidence_level', 'ordinal']),
                ('In Fig. 1, B had a nominal coverage level of 95%, which was used to compute the CI.',
                 ['label', 'confidence_level']),
                ('In Fig. 1, B was measured at 5 time points.', ['label', 'ordinal'])):
            self.assertEqual(list(code._token_roles(text).values()), expected, text)
        for text, raw, reason, panels in (
                ('In Fig. 1, B was shown to achieve 70%. The number of layers for B was 5.', '5', 'ambiguous_selector_binding', pct_panels),
                ('In Fig. 1, The control (not B) reached 50%.', '50%', 'label_outside_clause', pct_panels),
                ('In Fig. 1, B = 5% was used as the cutoff.', '5%', 'ambiguous_selector_binding', pct_panels),
                ('In Fig. 1, B reached 70%. The threshold for B was 5%.', '5%', 'ambiguous_selector_binding', pct_panels),
                ('In Fig. 1, B would have reached 50% without treatment.', '50%', 'ambiguous_selector_binding', pct_panels),
                ('In Fig. 1, B was matched to a control that also achieved 50%.', '50%', 'ambiguous_selector_binding', pct_panels),
                ('In Fig. 1, B (5 replicates) improved.', '5', 'ambiguous_selector_binding', BARS),
                ('In Fig. 1, B had a target response rate of 50%.', '50%', 'ambiguous_selector_binding', pct_panels)):
            self.expect('error', reason, text, dict(valueRefId=raw, barLabel='B'), panels=panels)
        self.expect('error', 'ambiguous_selector_binding',
                    'In Fig. 1, the score for A reached 50. Across all groups, the maximum height was 100.',
                    dict(valueRefId='100', metricKind='max'))
        for text, raw in (
                ('In Fig. 1, B was shown to achieve 70%.', '70%'),
                ('In Fig. 1, B was shown to reach 70%.', '70%'),
                ('In Fig. 1, B was found to have a response rate of 70%.', '70%'),
                ('In Fig. 1, B reached 70% (n = 10). B reached 70%.', ('70%', 0)),
                ('In Fig. 1, B reached 70% (n = 10). B reached 70%.', ('70%', 1)),
                ('In Fig. 1, B reached 70% at 5 time points.', '70%')):
            self.expect('consistent', None, text, dict(valueRefId=raw, barLabel='B'), panels=pct_panels)

    def test_r60_two_tier_veto_exclusions_and_nb_restores(self):
        pct_panels = measured(Chart().y_axis({100: '100%', 200: '50%', 300: '0%'}).bar(130, 200, 300, 'A').bar(210, 160, 300, 'B'),
                              'Figure 1. Mean ± SD.')
        single_b = measured(Chart().y_axis({100: '100%', 200: '50%', 300: '0%'}).bar(210, 160, 300, 'B'),
                            'Figure 1. Mean ± SD.')
        self.assertEqual(
            list(code._token_roles('In Fig. 1, B had a nominal coverage level of 95%, and the CI was reported separately.').values()),
            ['label', 'confidence_level'])
        for text, claim, panels in (
                ('In Fig. 1, The maximum (excluding B) was 50%.', dict(valueRefId='50%', metricKind='max'), pct_panels),
                ('In Fig. 1, Excluding B, the maximum was 50%.', dict(valueRefId='50%', metricKind='max'), pct_panels),
                ('In Fig. 1, The protocol was designed to show B at 50%.', dict(valueRefId='50%', barLabel='B'), pct_panels),
                ('In Fig. 1, The response rate for B was expected to eventually reach 50%.', dict(valueRefId='50%', barLabel='B'), pct_panels),
                ('In Fig. 1, GROUP B MAY SHOW 50%.', dict(valueRefId='50%', barLabel='B'), pct_panels),
                ('In Fig. 1, B also reached 70%. The protocol for B reports 5 exclusions.', dict(valueRefId='5', barLabel='B'), pct_panels),
                ('In Fig. 1, The score for B remained at 70 points. B reported 5 withdrawals.', dict(valueRefId='5', barLabel='B'), BARS),
                ('In Fig. 1, B achieved vaccination coverage of 70% (CI [50%, 80%]); B reported 5 withdrawals.', dict(valueRefId='5', barLabel='B'), pct_panels),
                ('In Fig. 1, The target population was eligible. B achieved vaccination coverage of 70% (CI: 50% to 80%). B reported 5 withdrawals.', dict(valueRefId='5', barLabel='B'), pct_panels),
                ('In Fig. 1, B achieved vaccination coverage of 70%, which was used to compute the CI. B reported 5 withdrawals.', dict(valueRefId='5', barLabel='B'), pct_panels),
                ('In Fig. 1, B was evaluated (sample size was 100 and response rate was 70%). B reported 5 exclusions.', dict(valueRefId='5', barLabel='B'), pct_panels),
                ('In Fig. 1, The response rate was 70%. The protocol for B reports 5 exclusions.', dict(valueRefId='5'), single_b),
                ('In Fig. 1, B = 5% (cutoff, n = 10).', dict(valueRefId='5%', barLabel='B'), pct_panels),
                ('Fig. 1 shows B at 5% oxygen.', dict(valueRefId='5%', barLabel='B'), pct_panels),
                ('In Fig. 1, The response rate for the control (not B) was 50%.', dict(valueRefId='50%'), single_b)):
            self.expect('error', 'ambiguous_selector_binding', text, claim, panels=panels)
        for text, expected in (
                ('In Fig. 1, B reached 50% of its target.', ['label', 'relative_change']),
                ('In Fig. 1, B was 40% higher than the control.', ['label', 'relative_change']),
                ('In Fig. 1, The response rate for B was 40% below the control.', ['label', 'relative_change'])):
            self.assertEqual(list(code._token_roles(text).values()), expected, text)
        for text, raw, panels in (
                ('In Fig. 1, B also reached 70%.', '70%', pct_panels),
                ('In Fig. 1, The B group reached 70%.', '70%', pct_panels),
                ('In Fig. 1, The bar for B reached 70%.', '70%', pct_panels),
                ('In Fig. 1, The number of events in group B was 70.', '70', BARS),
                ('In Fig. 1, B was measured at 70 bpm.', '70', BARS),
                ('In Fig. 1, B was evaluated (sample size was 100 and response rate was 70%).', '70%', pct_panels),
                ('In Fig. 1, B achieved vaccination coverage of 70% (CI [50%, 80%]).', '70%', pct_panels),
                ('In Fig. 1, The score for B remained at 70 points.', '70', BARS)):
            self.expect('consistent', None, text, dict(valueRefId=raw, barLabel='B'), panels=panels)

    def test_r61_service_compat_relative_roles_and_neg_figs(self):
        pct_panels = measured(Chart().y_axis({100: '100%', 200: '50%', 300: '0%'}).bar(130, 200, 300, 'A').bar(210, 160, 300, 'B'),
                              'Figure 1. Mean ± SD.')
        single_b = measured(Chart().y_axis({100: '100%', 200: '50%', 300: '0%'}).bar(210, 160, 300, 'B'),
                            'Figure 1. Mean ± SD.')
        for text, expected in (
                ('In Fig. 1, The bar for B was 40% taller than the other bar.', ['label', 'relative_change']),
                ('In Fig. 1, The B group was 20 percentage points higher than the other group.', ['label', 'relative_change']),
                ('In Fig. 1, The B group had a relative increase of 40% over the other group.', ['label', 'relative_change']),
                ('In Fig. 1, B had a coverage level of 95%, which was used to compute the CI.', ['label', 'confidence_level']),
                ('In Fig. 1, B was measured at 5 points.', ['label', 'ordinal']),
                ('In Fig. 1, B (5% SD) improved.', ['label', 'error']),
                ('In Fig. 1, B had a nominal coverage level of 95%, and the 90% CI was reported separately.',
                 ['label', 'confidence_level', 'confidence_level'])):
            self.assertEqual(list(code._token_roles(text).values()), expected, text)
        for text, claim, reason, panels in (
                ('In Fig. 1, B nearly reached 71%.', dict(valueRefId='71%', barLabel='B'), 'ambiguous_selector_binding', pct_panels),
                ('In Fig. 1, B was shown to have nearly reached 71%.', dict(valueRefId='71%', barLabel='B'), 'ambiguous_selector_binding', pct_panels),
                ('In Fig. 1, A was 50%. The B group (not shown in Fig. 1) reached 50%.', dict(valueRefId=('50%', 1), barLabel='B'), 'figure_mismatch', pct_panels),
                ('In Fig. 1, B was evaluated (sample size was 100 and the response rate for the other group was 50%).', dict(valueRefId='50%', barLabel='B'), 'ambiguous_selector_binding', pct_panels),
                ('In Fig. 1, The B group was 50% (cutoff, n = 10).', dict(valueRefId='50%', barLabel='B'), 'ambiguous_selector_binding', pct_panels),
                ('In Fig. 1, The B group had a predicted response rate of 50%.', dict(valueRefId='50%', barLabel='B'), 'ambiguous_selector_binding', pct_panels),
                ('In Fig. 1, The number of cases excluded from group B was 5.', dict(valueRefId='5', barLabel='B'), 'ambiguous_selector_binding', BARS),
                ('In Fig. 1, The B group had a total of 5 exclusions.', dict(valueRefId='5', barLabel='B'), 'ambiguous_selector_binding', BARS),
                ('In Fig. 1, The response rate for all groups but B was 50%.', dict(valueRefId='50%', barLabel='B'), 'label_outside_clause', pct_panels),
                ('In Fig. 1, The maximum after removing the taller bar was 50%.', dict(valueRefId='50%', metricKind='max'), 'ambiguous_selector_binding', pct_panels),
                ('In Fig. 1, B achieved vaccination coverage of 70% (CI computed using 100 bootstrap replicates). B had a total of 5 withdrawals.',
                 dict(valueRefId='5', barLabel='B'), 'ambiguous_selector_binding', pct_panels)):
            self.expect('error', reason, text, claim, panels=panels)
        for text, claim, panels in (
                ('Fig. 1 shows A at 50 in the final analysis.', dict(valueRefId='50', barLabel='A'), BARS),
                ('In Fig. 1, B = 70% (95% CI: 60%, 80%).', dict(valueRefId='70%', barLabel='B'), pct_panels),
                ('In Fig. 1, B = 70% (n = 1,000).', dict(valueRefId='70%', barLabel='B'), pct_panels),
                ('In Fig. 1, The response rate was 70% without adjustment.', dict(valueRefId='70%'), single_b),
                ('In Fig. 1, The B group was 40% higher than the control. B was 70%.', dict(valueRefId='70%', barLabel='B'), pct_panels),
                ('In Fig. 1, B achieved vaccination coverage of 70% (CI computed using 100 bootstrap replicates).', dict(valueRefId='70%', barLabel='B'), pct_panels)):
            self.expect('consistent', None, text, claim, panels=panels)

    def test_r62_context_exclusions_neg_fig_and_nb_restores(self):
        pct_panels = measured(Chart().y_axis({100: '100%', 200: '50%', 300: '0%'}).bar(130, 200, 300, 'A').bar(210, 160, 300, 'B'),
                              'Figure 1. Mean ± SD.')
        for text, expected in (
                ('Fig. 1 shows B at 40% over the other bar.', ['label', 'relative_change']),
                ('In Fig. 1, B achieved a coverage level of 95% for the confidence interval.', ['label', 'confidence_level']),
                ('In Fig. 1, B had an increase of 20 percentage points over the other group.', ['label', 'relative_change']),
                ('In Fig. 1, The bar for B was 40% (95% CI: 30% to 50%) taller than the other bar.',
                 ['label', 'relative_change', 'confidence_level', 'interval_bound', 'interval_bound']),
                ('In Fig. 1, B had a nominal level of 95%, and the 90% CI was reported separately.',
                 ['label', 'confidence_level', 'confidence_level']),
                ('In Fig. 1, B (5% sd) improved.', ['label', 'error'])):
            self.assertEqual(list(code._token_roles(text).values()), expected, text)
        for text, claim, reason, panels in (
                ('In Fig. 1, B = 5% for the power calculation.', dict(valueRefId='5%', barLabel='B'), 'ambiguous_selector_binding', pct_panels),
                ('Fig. 1 shows B at 100% after excluding nonresponders.', dict(valueRefId='100%', barLabel='B'), 'ambiguous_selector_binding', pct_panels),
                ('In Fig. 1, After excluding nonresponders, B reached 100%.', dict(valueRefId='100%', barLabel='B'), 'ambiguous_selector_binding', pct_panels),
                ('In Fig. 1, The maximum without the highest value was 50%.', dict(valueRefId='50%', metricKind='max'), 'ambiguous_selector_binding', pct_panels),
                ('Fig. 1 shows A at 50%. In a separate experiment, B (omitted from Fig. 2) reached 50%.', dict(valueRefId=('50%', 1), barLabel='B'), 'figure_mismatch', pct_panels),
                ('In Fig. 1, B was evaluated (sample size was 100 and the response rate for controls was 50%).', dict(valueRefId='50%', barLabel='B'), 'ambiguous_selector_binding', pct_panels),
                ('In Fig. 1, The response rate with group B removed was 50%.', dict(valueRefId='50%', barLabel='B'), 'label_outside_clause', pct_panels),
                ('In Fig. 1, The B group was 50% (cutoff (n = 10)).', dict(valueRefId='50%', barLabel='B'), 'ambiguous_selector_binding', pct_panels),
                ('In Fig. 1, A was 50%. The B group (not shown in the plot of Fig. 1) reached 50%.', dict(valueRefId=('50%', 1), barLabel='B'), 'figure_mismatch', pct_panels),
                ('In Fig. 1, B had a total of 5 excluded cases.', dict(valueRefId='5', barLabel='B'), 'ambiguous_selector_binding', BARS)):
            self.expect('error', reason, text, claim, panels=panels)
        for text, claim, panels in (
                ('In Fig. 1, The response rate for B in the second week was 70%.', dict(valueRefId='70%', barLabel='B'), pct_panels),
                ('In Fig. 1, B reached 70% (target met).', dict(valueRefId='70%', barLabel='B'), pct_panels),
                ('In Fig. 1, The score for B was measured at 70 points.', dict(valueRefId='70', barLabel='B'), BARS)):
            self.expect('consistent', None, text, claim, panels=panels)

    def test_r63_nested_asides_domain_cov_and_paren_fig_neg(self):
        pct_panels = measured(Chart().y_axis({100: '100%', 200: '50%', 300: '0%'}).bar(130, 200, 300, 'A').bar(210, 160, 300, 'B'),
                              'Figure 1. Mean ± SD.')
        for text, expected in (
                ('In Fig. 1, The temperature of B (index sample) was measured at 5 points.', ['label', 'ordinal']),
                ('In Fig. 1, B had an increase of 20%-points.', ['label', 'relative_change']),
                ('In Fig. 1, The bar for B was 40% (taller than the other bar).', ['label', 'relative_change']),
                ('In Fig. 1, B was 5% (standard deviation).', ['label', 'error']),
                ('In Fig. 1, B was 5% (SD, n = 10).', ['label', 'error', 'sample_size'])):
            self.assertEqual(list(code._token_roles(text).values()), expected, text)
        for text, claim, reason, panels in (
                ('In Fig. 1, B was evaluated (the response rate in the other study arm was 50%).', dict(valueRefId='50%', barLabel='B'), 'ambiguous_selector_binding', pct_panels),
                ('In Fig. 1, The B group was 50% (as predicted, not observed).', dict(valueRefId='50%', barLabel='B'), 'ambiguous_selector_binding', pct_panels),
                ('In Fig. 1, B reached 70% over the treatment period. B had a total of 5 patients who were excluded.', dict(valueRefId='5', barLabel='B'), 'ambiguous_selector_binding', pct_panels),
                ('In Fig. 1, B achieved dental coverage of 70% (confidence intervals shown). B had a total of 5 patients who were excluded.', dict(valueRefId='5', barLabel='B'), 'ambiguous_selector_binding', pct_panels),
                ('In Fig. 1, After the taller bar was removed, the maximum was 50%.', dict(valueRefId='50%', metricKind='max'), 'ambiguous_selector_binding', pct_panels),
                ('In Fig. 1, B reached 100% without nonresponders.', dict(valueRefId='100%', barLabel='B'), 'ambiguous_selector_binding', pct_panels),
                ('In Fig. 1, B had a total of 5 patients who were excluded.', dict(valueRefId='5', barLabel='B'), 'ambiguous_selector_binding', BARS),
                ('In Fig. 1, B was 5% (n = 10) (cutoff).', dict(valueRefId='5%', barLabel='B'), 'ambiguous_selector_binding', pct_panels),
                ('Fig. 1 shows A at 50%. The B group (Fig. 1 does not include this group) reached 50%.', dict(valueRefId=('50%', 1), barLabel='B'), 'figure_mismatch', pct_panels)):
            self.expect('error', reason, text, claim, panels=panels)
        for text, claim, panels in (
                ('The B group (not the control, see Fig. 1) reached 70%.', dict(valueRefId='70%', barLabel='B'), pct_panels),
                ('The B group (not shown in Fig. 2, see Fig. 1) reached 70%.', dict(valueRefId='70%', barLabel='B'), pct_panels),
                ('In Fig. 1, B reached 70% over the treatment period.', dict(valueRefId='70%', barLabel='B'), pct_panels),
                ('In Fig. 1, B achieved dental coverage of 70% (confidence intervals shown).', dict(valueRefId='70%', barLabel='B'), pct_panels)):
            self.expect('consistent', None, text, claim, panels=panels)

    def test_r64_incl_neg_fig_coverage_nested_err_and_veto(self):
        pct_panels = measured(Chart().y_axis({100: '100%', 200: '50%', 300: '0%'}).bar(130, 200, 300, 'A').bar(210, 160, 300, 'B'),
                              'Figure 1. Mean ± SD.')
        for text, expected in (
                ('In Fig. 1, The bar for B was 40% over the standard treatment.', ['label', 'relative_change']),
                ('In Fig. 1, B had a fixed coverage level of 95% for the confidence interval.', ['label', 'confidence_level']),
                ('In Fig. 1, B had a coverage level of 95% (for the confidence interval shown in blue).', ['label', 'confidence_level']),
                ('In Fig. 1, B had a coverage level of 95% (shown in blue for the confidence interval).', ['label', 'confidence_level']),
                ('In Fig. 1, B had a calibrated coverage level of 95% (CI computed using 100 bootstrap replicates).',
                 ['label', 'confidence_level', 'ordinal']),
                ('In Fig. 1, B achieved 95% coverage (for the confidence interval shown in blue).', ['label', 'confidence_level']),
                ('In Fig. 1, B was 5% (standard deviation (SD)).', ['label', 'error']),
                ('In Fig. 1, B was 5% (standard deviation (SD, n = 10)).', ['label', 'error', 'sample_size']),
                ('In Fig. 1, B was 5% (standard error of the mean).', ['label', 'error']),
                ('In Fig. 1, B was 5% (half-width of the 95% CI).', ['label', 'error', 'confidence_level']),
                ('In Fig. 1, B had an increase of 20 pp.', ['label', 'relative_change']),
                ('In Fig. 1, B had an increase of 20 p.p.', ['label', 'relative_change']),
                ('In Fig. 1, B had a gain of 40% (higher than the control).', ['label', 'relative_change']),
                ('In Fig. 1, The score for B was measured at 5 points in time.', ['label', 'ordinal'])):
            self.assertEqual(list(code._token_roles(text).values()), expected, text)
        for text, claim, reason, panels in (
                ('Fig. 1 shows A at 50%. The B group (not shown in any figure, including Fig. 1) reached 50%.', dict(valueRefId=('50%', 1), barLabel='B'), 'figure_mismatch', pct_panels),
                ('Fig. 1 shows A at 50%. The B group (not shown in any figure, e.g. Fig. 1) reached 50%.', dict(valueRefId=('50%', 1), barLabel='B'), 'figure_mismatch', pct_panels),
                ('Fig. 1 shows A at 50%. The B group (not shown in any figure, e.g., Fig. 1) reached 50%.', dict(valueRefId=('50%', 1), barLabel='B'), 'figure_mismatch', pct_panels),
                ('In Fig. 1, The maximum without the most effective treatment was 50%.', dict(valueRefId='50%', metricKind='max'), 'ambiguous_selector_binding', pct_panels),
                ('In Fig. 1, The maximum after removal of the taller bar was 50%.', dict(valueRefId='50%', metricKind='max'), 'ambiguous_selector_binding', pct_panels),
                ('In Fig. 1, The maximum after outlier removal was 50%.', dict(valueRefId='50%', metricKind='max'), 'ambiguous_selector_binding', pct_panels),
                ('In Fig. 1, B had a response rate of 70% (higher than the control). B was 5% (standard deviation (SD)).', dict(valueRefId='5%', barLabel='B'), 'invalid_value_ref', pct_panels),
                ('In Fig. 1 the score for B was measured at 70 points. B had a total of 5 patients who were subsequently excluded.', dict(valueRefId='5', barLabel='B'), 'ambiguous_selector_binding', BARS),
                ('In Fig. 1, B was 50% (not actually observed).', dict(valueRefId='50%', barLabel='B'), 'ambiguous_selector_binding', pct_panels),
                ('In Fig. 1, B was 50% (not an observed value).', dict(valueRefId='50%', barLabel='B'), 'ambiguous_selector_binding', pct_panels),
                ('In Fig. 1, B was 5%, not actually observed.', dict(valueRefId='5%', barLabel='B'), 'ambiguous_selector_binding', pct_panels),
                ('In Fig. 1, B was 5%, which was the cutoff.', dict(valueRefId='5%', barLabel='B'), 'ambiguous_selector_binding', pct_panels),
                ('In Fig. 1, B had a total of 5 patients who were subsequently excluded.', dict(valueRefId='5', barLabel='B'), 'ambiguous_selector_binding', BARS),
                ('In Fig. 1, B had a total of 5 patients who withdrew.', dict(valueRefId='5', barLabel='B'), 'ambiguous_selector_binding', BARS),
                ('In Fig. 1, B had a total of 5 patients (subsequently excluded).', dict(valueRefId='5', barLabel='B'), 'ambiguous_selector_binding', BARS),
                ('In Fig. 1, B was evaluated (the response rate for the matched control group was 50%).', dict(valueRefId='50%', barLabel='B'), 'ambiguous_selector_binding', pct_panels),
                ('In Fig. 1, B was evaluated (the matched control response rate was 50%).', dict(valueRefId='50%', barLabel='B'), 'ambiguous_selector_binding', pct_panels),
                ('In Fig. 1, B was 5% (n = 10), (cutoff).', dict(valueRefId='5%', barLabel='B'), 'ambiguous_selector_binding', pct_panels),
                ('In Fig. 1, B was 5% ± 1% (cutoff).', dict(valueRefId='5%', barLabel='B'), 'ambiguous_selector_binding', pct_panels)):
            self.expect('error', reason, text, claim, panels=panels)
        for text, claim, panels in (
                ('The B group (shown in Fig. 1, not in Fig. 2) reached 70%.', dict(valueRefId='70%', barLabel='B'), pct_panels),
                ('In Fig. 1 the score for B was measured at 70 points.', dict(valueRefId='70', barLabel='B'), BARS),
                ('In Fig. 1, B had a response rate of 70% (higher than the control).', dict(valueRefId='70%', barLabel='B'), pct_panels)):
            self.expect('consistent', None, text, claim, panels=panels)

    def test_r65_allowlist_asides_uniform_veto_and_nb_restores(self):
        pct_panels = measured(Chart().y_axis({100: '100%', 200: '50%', 300: '0%'}).bar(130, 200, 300, 'A').bar(210, 160, 300, 'B'),
                              'Figure 1. Mean ± SD.')
        for text, expected in (
                ('In Fig. 1, B had a value of 140% (of the control).', ['label', 'relative_change']),
                ('In Fig. 1, B had a coverage of 95% (CI computed using this confidence level).', ['label', 'confidence_level']),
                ('In Fig. 1, B was 5% (95% CI half-width).', ['label', 'error', 'confidence_level']),
                ('In Fig. 1, B had an increase of 20 (percentage points).', ['label', 'relative_change']),
                ('In Fig. 1, B was 5% (SD of 20 observations).', ['label', 'error', None])):
            self.assertEqual(list(code._token_roles(text).values()), expected, text)
        for text, claim, reason, panels in (
                ('In Fig. 1, B was 5% (SD of 20 observations).', dict(valueRefId='20', barLabel='B'), 'ambiguous_selector_binding', BARS),
                ('In Fig. 1, B achieved dental coverage of 70% (confidence intervals shown below). B was 5% (95% CI half-width).',
                 dict(valueRefId='5%', barLabel='B'), 'invalid_value_ref', pct_panels),
                ('In Fig. 1, B achieved 70% coverage (CI based on 100 bootstrap replicates). B was 5% (95% CI half-width).',
                 dict(valueRefId='5%', barLabel='B'), 'invalid_value_ref', pct_panels),
                ('In Fig. 1, B reached 70% over the treatment and follow-up periods. B was 5%, which was not measured.',
                 dict(valueRefId='5%', barLabel='B'), 'ambiguous_selector_binding', pct_panels),
                ('In Fig. 1, The score for B was measured at 70 points across all trials. B had a total of 5 patients who could not be included.',
                 dict(valueRefId='5', barLabel='B'), 'ambiguous_selector_binding', BARS),
                ('In Fig. 1, B reached 70% (higher than the control); B was 5%, which was not measured.',
                 dict(valueRefId='5%', barLabel='B'), 'ambiguous_selector_binding', pct_panels),
                ('In Fig. 1, B reached 70% (higher than the control), and B was 5%, which was not measured.',
                 dict(valueRefId='5%', barLabel='B'), 'ambiguous_selector_binding', pct_panels),
                ('In Fig. 1, B was 5%, which was not measured.', dict(valueRefId='5%', barLabel='B'), 'ambiguous_selector_binding', pct_panels),
                ('In Fig. 1, B was 5% (prediction only).', dict(valueRefId='5%', barLabel='B'), 'ambiguous_selector_binding', pct_panels),
                ('In Fig. 1, B was 5%, 95% CI half-width.', dict(valueRefId='5%', barLabel='B'), 'ambiguous_selector_binding', pct_panels),
                ('In Fig. 1, B had a total of 5 patients who could not be included.', dict(valueRefId='5', barLabel='B'), 'ambiguous_selector_binding', BARS),
                ('In Fig. 1, B was evaluated (the response rate for the other drug was 50%).', dict(valueRefId='50%', barLabel='B'), 'ambiguous_selector_binding', pct_panels),
                ('In Fig. 1, B was evaluated (the response rate for drug C was 50%).', dict(valueRefId='50%', barLabel='B'), 'ambiguous_selector_binding', pct_panels),
                ('Fig. 1 shows A at 50%. The B group (Fig. 1, which does not include B) reached 50%.',
                 dict(valueRefId=('50%', 1), barLabel='B'), 'figure_mismatch', pct_panels),
                ('In Fig. 1, The maximum with the tallest bar absent was 50%.', dict(valueRefId='50%', metricKind='max'), 'ambiguous_selector_binding', pct_panels)):
            self.expect('error', reason, text, claim, panels=panels)
        for text, claim, panels in (
                ('In Fig. 1, B was 70%, with SD = 5%.', dict(valueRefId='70%', barLabel='B'), pct_panels),
                ('In Fig. 1, The removal rate for B was 70%.', dict(valueRefId='70%', barLabel='B'), pct_panels),
                ('In Fig. 1, B reached 70% without the specified adjustment.', dict(valueRefId='70%', barLabel='B'), pct_panels),
                ('In Fig. 1, B achieved dental coverage of 70% (confidence intervals shown below).', dict(valueRefId='70%', barLabel='B'), pct_panels),
                ('In Fig. 1, B achieved 70% coverage (CI based on 100 bootstrap replicates).', dict(valueRefId='70%', barLabel='B'), pct_panels),
                ('In Fig. 1, B reached 70% over the treatment and follow-up periods.', dict(valueRefId='70%', barLabel='B'), pct_panels),
                ('In Fig. 1, The score for B was measured at 70 points across all trials.', dict(valueRefId='70', barLabel='B'), BARS)):
            self.expect('consistent', None, text, claim, panels=panels)

    def test_r66_unified_part_allowlist_same_clause_veto_and_nb_restores(self):
        pct_panels = measured(Chart().y_axis({100: '100%', 200: '50%', 300: '0%'}).bar(130, 200, 300, 'A').bar(210, 160, 300, 'B'),
                              'Figure 1. Mean ± SD.')
        for text, expected in (
                ('In Fig. 1, The score for B was measured at 5 points across the follow-up period.', ['label', 'ordinal']),
                ('In Fig. 1, B had a fixed coverage level of 95% (CI shown below).', ['label', 'confidence_level']),
                ('In Fig. 1, B had a coverage of 95% (CI based on the above level, n = 10).', ['label', 'confidence_level', 'sample_size']),
                ('In Fig. 1, B was 5% (SD based on n = 10).', ['label', 'error', 'sample_size']),
                ('In Fig. 1, B had a value of 40% (increase over the control).', ['label', 'relative_change'])):
            self.assertEqual(list(code._token_roles(text).values()), expected, text)
        for text, claim, reason, panels in (
                ('In Fig. 1, After the taller bar’s removal, the maximum was 50%.', dict(valueRefId='50%', metricKind='max'), 'ambiguous_selector_binding', pct_panels),
                ('In Fig. 1, B reached 100% without the dropouts.', dict(valueRefId='100%', barLabel='B'), 'ambiguous_selector_binding', pct_panels),
                ('In Fig. 1, B was 5%, as the prespecified cutoff for inclusion.', dict(valueRefId='5%', barLabel='B'), 'ambiguous_selector_binding', pct_panels),
                ('In Fig. 1, B was 5%, the standard deviation of the sample.', dict(valueRefId='5%', barLabel='B'), 'ambiguous_selector_binding', pct_panels),
                ('In Fig. 1, B was 5%, as an estimate of the standard error.', dict(valueRefId='5%', barLabel='B'), 'ambiguous_selector_binding', pct_panels),
                ('In Fig. 1, B reached 70% (higher than the control, where the response rate was 5%).', dict(valueRefId='5%', barLabel='B'), 'ambiguous_selector_binding', pct_panels),
                ('In Fig. 1, B was 5% (model output, n = 10).', dict(valueRefId='5%', barLabel='B'), 'ambiguous_selector_binding', pct_panels),
                ('In Fig. 1, B was 5% (model output with n = 10).', dict(valueRefId='5%', barLabel='B'), 'ambiguous_selector_binding', pct_panels),
                ('In Fig. 1, B was 5 kg (prediction only).', dict(valueRefId='5', barLabel='B'), 'ambiguous_selector_binding', BARS),
                ('In Fig. 1, B had a total of 5 patients who chose to withdraw.', dict(valueRefId='5', barLabel='B'), 'ambiguous_selector_binding', BARS),
                ('In Fig. 1, B was evaluated (the response rate in subgroup C was 50%).', dict(valueRefId='50%', barLabel='B'), 'ambiguous_selector_binding', pct_panels),
                ('In Fig. 1, B was evaluated (the response rate for drug C showed 50%).', dict(valueRefId='50%', barLabel='B'), 'ambiguous_selector_binding', pct_panels),
                ('Fig. 1 shows A at 50%. The B group (Fig. 1, in which B is not shown) reached 50%.',
                 dict(valueRefId=('50%', 1), barLabel='B'), 'figure_mismatch', pct_panels)):
            self.expect('error', reason, text, claim, panels=panels)
        for text, claim, panels in (
                ('In Fig. 1, B reached 70% (observed).', dict(valueRefId='70%', barLabel='B'), pct_panels),
                ('In Fig. 1, B reached 70% (mean ± SD).', dict(valueRefId='70%', barLabel='B'), pct_panels),
                ('In Fig. 1, B achieved dental coverage of 70% (CI computed using bootstrap replicates).', dict(valueRefId='70%', barLabel='B'), pct_panels),
                ('In Fig. 1, B reached 70% without treatment.', dict(valueRefId='70%', barLabel='B'), pct_panels)):
            self.expect('consistent', None, text, claim, panels=panels)

    def test_r67_closed_part_grammar_without_allowlist_and_nb_restores(self):
        pct_panels = measured(Chart().y_axis({100: '100%', 200: '50%', 300: '0%'}).bar(130, 200, 300, 'A').bar(210, 160, 300, 'B'),
                              'Figure 1. Mean ± SD.')
        for text, expected in (
                ('In Fig. 1, B had a coverage of 95% (CI computed using this percentage as the confidence coefficient).', ['label', 'confidence_level']),
                ('In Fig. 1, B reached 95% coverage level (CI is shown below).', ['label', 'confidence_level']),
                ('In Fig. 1, The score for B was measured at 5 points across the study.', ['label', 'ordinal'])):
            self.assertEqual(list(code._token_roles(text).values()), expected, text)
        for text, claim, reason, panels in (
                ('In Fig. 1, B was 5% (CI computed using this value as the standard error).', dict(valueRefId='5%', barLabel='B'), 'ambiguous_selector_binding', pct_panels),
                ('In Fig. 1, B reached 100% without treatment failures.', dict(valueRefId='100%', barLabel='B'), 'ambiguous_selector_binding', pct_panels),
                ('In Fig. 1, B was 5% (n = 10 (model output)).', dict(valueRefId='5%', barLabel='B'), 'ambiguous_selector_binding', pct_panels),
                ('In Fig. 1, B was 5% (n = 10 — standard deviation).', dict(valueRefId='5%', barLabel='B'), 'ambiguous_selector_binding', pct_panels),
                ('In Fig. 1, B was 5 kg — prediction only.', dict(valueRefId='5', barLabel='B'), 'ambiguous_selector_binding', BARS),
                ('In Fig. 1, B was 5%, as reported for the standard error.', dict(valueRefId='5%', barLabel='B'), 'ambiguous_selector_binding', pct_panels),
                ('In Fig. 1, B was 5%, which represents the model output.', dict(valueRefId='5%', barLabel='B'), 'ambiguous_selector_binding', pct_panels),
                ('In Fig. 1, B was evaluated (the response rate was 5%), as the cutoff.', dict(valueRefId='5%', barLabel='B'), 'ambiguous_selector_binding', pct_panels),
                ('In Fig. 1, B was evaluated (the response rate at site C was 50%).', dict(valueRefId='50%', barLabel='B'), 'ambiguous_selector_binding', pct_panels),
                ('In Fig. 1, B was evaluated (the response rate for all other groups was 50%).', dict(valueRefId='50%', barLabel='B'), 'ambiguous_selector_binding', pct_panels),
                ('Fig. 1 shows A at 50%. The B group (Fig. 1, in which no data for B are reported) reached 50%.',
                 dict(valueRefId=('50%', 1), barLabel='B'), 'figure_mismatch', pct_panels),
                ('In Fig. 1, B had a total of 5 patients who chose not to participate.', dict(valueRefId='5', barLabel='B'), 'ambiguous_selector_binding', BARS),
                ('In Fig. 1, The maximum with the taller bar left off was 50%.', dict(valueRefId='50%', metricKind='max'), 'ambiguous_selector_binding', pct_panels)):
            self.expect('error', reason, text, claim, panels=panels)
        for text, claim, panels in (
                ('B reached 70% (Fig. 1).', dict(valueRefId='70%', barLabel='B'), pct_panels),
                ('In Fig. 1, B reached 70% (C.I.: 60% to 80%).', dict(valueRefId='70%', barLabel='B'), pct_panels),
                ('In Fig. 1, B was 70% (SD = .5%).', dict(valueRefId='70%', barLabel='B'), pct_panels),
                ('In Fig. 1, B had a total of 70 patients who chose to participate.', dict(valueRefId='70', barLabel='B'), BARS)):
            self.expect('consistent', None, text, claim, panels=panels)

    def test_r68_exact_offsets_closed_stat_parts_and_nb_restores(self):
        pct_panels = measured(Chart().y_axis({100: '100%', 200: '50%', 300: '0%'}).bar(130, 200, 300, 'A').bar(210, 160, 300, 'B'),
                              'Figure 1. Mean ± SD.')
        self.assertEqual(
            list(code._token_roles('In Fig. 1, The score for B was measured at 5 points throughout the study.').values()),
            ['label', 'ordinal'])
        for text, claim, reason, panels in (
                ('The patients received treatment. B reached 100% without the dropouts in Fig. 1.', dict(valueRefId='100%', barLabel='B'), 'ambiguous_selector_binding', pct_panels),
                ('In Fig. 1, B reached 100% without the matching control group.', dict(valueRefId='100%', barLabel='B'), 'ambiguous_selector_binding', pct_panels),
                ('In Fig. 1, B was 5%, which was the standard error, as expected.', dict(valueRefId='5%', barLabel='B'), 'ambiguous_selector_binding', pct_panels),
                ('In Fig. 1, B was 5%–prediction only.', dict(valueRefId='5%', barLabel='B'), 'ambiguous_selector_binding', pct_panels),
                ('In Fig. 1, B was 5% (standard error with bars 10% wide).', dict(valueRefId='5%', barLabel='B'), 'ambiguous_selector_binding', pct_panels),
                ('In Fig. 1, B was 5% (CI computed using this value as the standard error for n = 10).', dict(valueRefId='5%', barLabel='B'), 'ambiguous_selector_binding', pct_panels),
                ('In Fig. 1, B was 5% (95% CI [model output]: 3% to 7%).', dict(valueRefId='5%', barLabel='B'), 'ambiguous_selector_binding', pct_panels),
                ('In Fig. 1, B was 5%, with n = 10, representing the standard deviation.', dict(valueRefId='5%', barLabel='B'), 'ambiguous_selector_binding', pct_panels),
                ('In Fig. 1, B was 5%, with n = 10 for the standard error.', dict(valueRefId='5%', barLabel='B'), 'ambiguous_selector_binding', pct_panels),
                ('In Fig. 1, B was evaluated (the response rate was 5%) (n = 10), as the cutoff.', dict(valueRefId='5%', barLabel='B'), 'ambiguous_selector_binding', pct_panels),
                ('In Fig. 1, B was 5%, as observed in 100 patients in group A.', dict(valueRefId='5%', barLabel='B'), 'ambiguous_selector_binding', pct_panels),
                ('In Fig. 1, B was evaluated (the response rate under treatment C was 50%).', dict(valueRefId='50%', barLabel='B'), 'ambiguous_selector_binding', pct_panels),
                ('In Fig. 1, B was evaluated (the response rate for both groups was 50%).', dict(valueRefId='50%', barLabel='B'), 'ambiguous_selector_binding', pct_panels),
                ('Fig. 1 shows A at 50%. The B group (Fig. 1, which provides no data for B) reached 50%.',
                 dict(valueRefId=('50%', 1), barLabel='B'), 'figure_mismatch', pct_panels),
                ('In Fig. 1, B had a total of 5 patients who opted out of the trial.', dict(valueRefId='5', barLabel='B'), 'ambiguous_selector_binding', BARS),
                ('In Fig. 1, the maximum after the higher of the two bars’ removal was 50%.', dict(valueRefId='50%', metricKind='max'), 'ambiguous_selector_binding', pct_panels)):
            self.expect('error', reason, text, claim, panels=panels)
        for text, claim, panels in (
                ('In Fig. 1, A reached 50%; B reached 70% without adjustment.', dict(valueRefId='70%', barLabel='B'), pct_panels),
                ('In Fig. 1, B reached 70% without covariate adjustment.', dict(valueRefId='70%', barLabel='B'), pct_panels),
                ('In Fig. 1, B was 70% (n = 10 per arm).', dict(valueRefId='70%', barLabel='B'), pct_panels),
                ('In Fig. 1, B was 70% (95% CI: 60% to 80%, SE = 5% (n = 10)).', dict(valueRefId='70%', barLabel='B'), pct_panels),
                ('The B group (Fig. 1, in which no error bars are shown) reached 70%.', dict(valueRefId='70%', barLabel='B'), pct_panels)):
            self.expect('consistent', None, text, claim, panels=panels)

    def test_r69_r68_regressions_and_nb_restores(self):
        pct_panels = measured(Chart().y_axis({100: '100%', 200: '50%', 300: '0%'}).bar(130, 200, 300, 'A').bar(210, 160, 300, 'B'),
                              'Figure 1. Mean ± SD.')
        for text, claim, reason, panels in (
                ('Fig. 1 shows A at 50%. The B group (Fig. 1, in which no CIs or data for B are reported) reached 50%.',
                 dict(valueRefId=('50%', 1), barLabel='B'), 'figure_mismatch', pct_panels),
                ('In Fig. 1, B reached 100% without covariate adjustment or nonresponders.',
                 dict(valueRefId='100%', barLabel='B'), 'ambiguous_selector_binding', pct_panels),
                ('In Fig. 1, B was evaluated (the response rate from group C was 50%).',
                 dict(valueRefId='50%', barLabel='B'), 'ambiguous_selector_binding', pct_panels),
                ('In Fig. 1, B had a total of 5 patients who did not enroll.',
                 dict(valueRefId='5', barLabel='B'), 'ambiguous_selector_binding', BARS)):
            self.expect('error', reason, text, claim, panels=panels)
        for text, claim, panels in (
                ('In Fig. 1, B reached 70% (± 5%).', dict(valueRefId='70%', barLabel='B'), pct_panels),
                ('In Fig. 1, B reached 70% (95% CI from 60% to 80%).', dict(valueRefId='70%', barLabel='B'), pct_panels),
                ('In Fig. 1, B reached 70% (95% CI for B: 60% to 80%).', dict(valueRefId='70%', barLabel='B'), pct_panels),
                ('In Fig. 1, B reached 70% (95% Wilson CI: 60% to 80%).', dict(valueRefId='70%', barLabel='B'), pct_panels),
                ('In Fig. 1, B reached 70% (bar width 5%).', dict(valueRefId='70%', barLabel='B'), pct_panels),
                ('In Fig. 1, B was 70%, with a group size of 100.', dict(valueRefId='70%', barLabel='B'), pct_panels),
                ('The B group (Fig. 1, which shows no individual points) reached 70%.', dict(valueRefId='70%', barLabel='B'), pct_panels),
                ('In Fig. 1, B was 70%, which was as expected.', dict(valueRefId='70%', barLabel='B'), pct_panels)):
            self.expect('consistent', None, text, claim, panels=panels)

    def test_listed_values_with_coordinates_are_held(self):
        for text in ('In Fig. 1 A and B were 50 at day 20 and 70 at day 20.', 'In Fig. 1 A and B were 50 at day 10 and 70 at day 20.',
                     'In Fig. 1, A, B were 50 at 10 days, and 70 at 20 days.', 'In Fig. 1 A and B were 50 at day 20 and 70.',
                     'In Fig. 1 A (n = 5) and B (n = 6) were 50 at day 10 and 70 at day 20.',
                     'In Fig. 1 A and B were 50 ± 5 at day 20 and 70 ± 3 at day 20.',
                     'In Fig. 1 A and B were 50 at day 10 and reached 70 at day 20.'):
            for raw in ('50', '70'):
                for label in 'AB':
                    self.expect('error', 'ambiguous_selector_binding', text, dict(valueRefId=raw, barLabel=label))

    def test_a_statement_for_each_coordinate_is_bound(self):
        for text in ('Fig. 1 shows 50 at 20 days and 30 at 10 days.', 'Fig. 1 shows 50 at day 20 and 30 at day 10.'):
            for raw, x in (('50', '20'), ('30', '10')):
                self.expect('consistent', None, text, dict(valueRefId=raw, xValue=x), panels=LINE)
            self.expect('error', 'invalid_x_selector', text, dict(valueRefId='30', xValue='20'), panels=LINE)
        for text in ('Fig. 1 shows A was 50 at day 20 and B was 70 at day 20.', 'In Fig. 1, A increased and B was 70.',
                     'Unlike A, B was 70 in Fig. 1.', 'In Fig. 1, A was 50, and B was 70.', 'Unlike A, B reached 70 in Fig. 1.',
                     'Compared with A, B reached 70 in Fig. 1.', 'In Fig. 1, in contrast to A, B reached 70.'):
            self.expect('consistent', None, text, dict(valueRefId='70', barLabel='B'))
            self.expect('confirmed', None, text.replace('70', '90'), dict(valueRefId='90', barLabel='B'))
        for text in ('In Fig. 1 A, B were 50 and 70.', 'In Fig. 1, A, B reached 70.', 'In Fig. 1, unlike before, A, B reached 70.'):
            self.expect('error', 'ambiguous_selector_binding', text, dict(valueRefId='70', barLabel='B'))

    def test_figure_references_name_every_figure_and_panel(self):
        for text, names in (('Fig. 1(a) and (b)', '1A 1B'), ('Fig. 1(a), (b), and (c)', '1A 1B 1C'), ('Fig. 1(a)-(c)', '1A 1C'),
                            ('Fig. 1a and b', '1A 1B'), ('Fig. 1a, b', '1A 1B'), ('Fig. 1 and 2', '1 2'), ('Fig. 1 & 2', '1 2'),
                            ('Fig. 1–2', '1 2'), ('Figs. 1, 2', '1 2'), ('Figs. 1, 2, and 3', '1 2 3'), ('Fig. 1A and 1B', '1A 1B'),
                            ('Fig. S1 and S2', 'S1 S2'), ('Fig. 1A, B show', '1A 1B'), ('Fig. 1, 50 patients', '1'),
                            ('Fig. 1 and 70% of', '1'), ('In Fig. 1A, B was 70', '1A'), ('Fig. 1b, a curve', '1B'),
                            ('50 in Fig. 1 and 7 in Fig. 2', '1 2'), ('50 in Fig. 1 and 70 at day 3', '1'),
                            ('Fig. 1, 2 show A', '1 2'), ('Fig. 1, 2 clearly show A', '1 2'), ('Fig. 1, 2, and 3 show A', '1 2 3'),
                            ('Fig. 1, 2 and 3 illustrate A', '1 2 3'), ('(Fig. 1, 2)', '1 2'), ('In Fig. 1, 2, A was 50', '1 2'),
                            ('In Fig. 1, 2 bars', '1'), ('In Fig. 1, 50 and 60 patients', '1'), ('In Fig. 1, 50 ± 5', '1'),
                            ('In Fig. 1 (a, b), A reached 70.', '1A 1B'), ('Fig. 1 (a, b) and (c)', '1A 1B 1C'),
                            ('Fig. 1 (a and b)', '1A 1B'), ('Fig. 1 (a–c)', '1A 1B 1C'), ('Fig. 1 (A, B, and C)', '1A 1B 1C'),
                            ('Fig. 1, 2 (a, b) show', '1 2A 2B'), ('Fig. 1(a) and (b, c)', '1A 1B 1C')):
            with self.subTest(text):
                self.assertEqual(code._figure_refs(text), set(names.split()))

    def test_several_figures_or_panels_bind_none(self):
        lead = 'Fig. 1 shows B at 70. '   # sends the panel, so that the claim itself is refused
        for text in ('Fig. 1 and 2 show A at 50.', 'Fig. 1–2 show A at 50.', 'Fig. 1 & 2 show A at 50.', 'Fig. 1, 2 show A at 50.'):
            self.expect('error', 'invalid_value_ref', lead + text, dict(valueRefId='2', barLabel='A'))
            self.expect('error', 'figure_mismatch', lead + text, dict(valueRefId='50', barLabel='A'))
            for prompt in self.plain_and_chart_prompts(text, BARS):
                self.assertIs(prompt[1], NUMERIC_CHECK_SCHEMA)
        self.expect('error', 'figure_mismatch', lead + 'A was 50 in Fig. 1 and 2.', dict(valueRefId='50', barLabel='A'))
        self.expect('consistent', None, 'A was 50 in Fig. 1 and 70 in Fig. 2.', dict(valueRefId='50', barLabel='A'))
        for panels in (BARS, bar_panels('Figure 1A. Mean ± SD.'), bar_panels('Figure 1B. Mean ± SD.')):
            lead = f"Fig. {panels[0]['figureLabel']} shows B at 70. "
            self.expect('error', 'figure_mismatch', lead + 'In Fig. 1 (a, b), A reached 70.', dict(valueRefId=('70', 1), barLabel='A'),
                        panels=panels)
        panels = bar_panels('Figure 1A. Mean ± SD.')
        lead = 'Fig. 1A shows B at 70. '
        for text in ('Panels in Fig. 1(a) and (b) summarize the trial. In (b), A was 90.', 'In (b), A was 90.', 'In (b, c), A was 90.',
                     'Fig. 1(a) shows growth, and in (b), A was 90.', 'A was 90 in Fig. 1a, b.'):
            self.expect('error', 'figure_mismatch', lead + text, dict(valueRefId='90', barLabel='A'), panels=panels)
        self.expect('consistent', None, 'In Fig. 1A, B was 70.', dict(valueRefId='70', barLabel='B'), panels=panels)

    def test_labels_and_metric_are_in_the_clause(self):
        claim = dict(valueRefId='70')
        self.expect('consistent', None, 'The maximum in Fig. 1 was 70.', dict(claim, metricKind='max'))
        self.expect('error', 'metric_not_in_clause', 'Fig. 1 shows 70.', dict(claim, metricKind='max'))
        self.expect('error', 'metric_not_in_clause', 'The maximum in Fig. 1 was 70.', dict(claim, metricKind='min'))
        self.expect('error', 'invalid_metric_kind', 'The maximum in Fig. 1 was 70.', dict(claim, metricKind='average'))
        self.expect('error', 'unmatched_label', 'Fig. 1 shows C at 70.', dict(claim, barLabel='C'))
        self.expect('error', 'ambiguous_selector_binding', 'Fig. 1 shows B over A at 70.', dict(claim, barLabel='B'))
        # Without its label the peak of A would be compared with the taller bar B.
        self.expect('error', 'ambiguous_selector_binding', 'In Fig. 1 the peak of A was 50.', dict(valueRefId='50', metricKind='max'))
        self.expect('consistent', None, 'Fig. 1 shows B at 70.', dict(claim, xValue='B'))
        self.expect('error', 'label_outside_clause', 'Fig. 1 shows B at 70.', dict(claim, xValue='A'))
        self.expect('not_evaluable', 'ambiguous_series', 'Fig. 1 shows 70.', claim)

    def test_the_model_cannot_supply_values_axes_or_unknown_ids(self):
        text, claim = 'Fig. 1 shows A at 50.', dict(valueRefId='50', barLabel='A')
        for extra in (dict(valueRaw='50'), dict(axisSide='left'), dict(templateId='chart_claim'), dict(barLabel=['A']),
                      dict(barLabel='')):
            self.expect('error', 'invalid_chart_claim', text, dict(claim, **extra))
        self.expect('error', 'unknown_panel', text, dict(claim, panelId='other'))
        self.expect('error', 'unknown_ref', text, dict(claim, valueRefId='nt0'))
        self.expect('error', 'unknown_ref', text, dict(barLabel='A'))
        self.expect('error', 'invalid_error_margin', text, dict(claim, errorMarginRefId='50'))

    def test_ref_of_another_finding_and_other_types_are_refused(self):
        segments = [dict(id='p1', text='Fig. 1 shows A at 50.'), dict(id='p2', text='Fig. 1 shows B at 70.')]
        refs = {e['raw']: e['refId'] for e in build_proof_catalog(segments)['numericCatalog']}
        found = [finding('a', findingType='D4', quote=segments[0]['text'], evidence=[]),
                 finding('b', findingType='D4', segmentId='p2', quote=segments[1]['text'], evidence=[]),
                 finding('c', findingType='MATH', quote='A at 50', evidence=[])]
        checks = [check(f, op='chart_claim', chartClaimJson=json.dumps(dict(panelId='fig', valueRefId=refs[raw], barLabel=label)))
                  for f, raw, label in (('a', '70', 'B'), ('b', '70', 'B'), ('c', '50', 'A'))]
        invoke = Mock(return_value=dict(checks=checks))
        out, _ = verify_findings_with_code(found, segments, invoke, chart_panels=lambda: BARS)
        self.assertEqual([(f['codeVerification']['status'], f['codeVerification']['reason']) for f in out],
                         [('error', 'ref_outside_finding'), ('consistent', None), ('error', 'not_chart_candidate')])

    def test_candidate_types(self):
        text = dict(quote='A at 50', rationale='Fig. 1 shows 70.')
        for kind, expected in (('D4', True), ('D4-2', True), ('D1', True), ('MATH', True), ('ALGO', True), ('', True),
                               (None, True), ('D4-1', False), ('D3', False)):
            self.assertEqual(code._chart_eligible(finding('a', **dict(text, findingType=kind))), expected, kind)
        self.assertFalse(code._chart_eligible(finding('a', findingType='D1', quote='A at 50')))
        self.assertTrue(code._chart_eligible(finding('a', findingType='D4', quote='no number')))

    def plain_and_chart_prompts(self, text, panels, quote=None, **options):
        found = [finding('a', findingType='D1', quote=quote or text, rationale='See Fig. 1.', evidence=[]),
                 finding('d', findingType='D4', quote=quote or text, evidence=[])]
        calls = []
        for chart_panels in (None, panels):
            invoke = Mock(return_value=dict(checks=[]))
            verify_findings_with_code(deepcopy(found), [dict(id='p1', text=text)], invoke, chart_panels=chart_panels, **options)
            calls.append(invoke.call_args.args)
        return calls

    def test_without_a_usable_value_the_plain_path_runs(self):
        cases = [('Fig. 1 has 95% CI.', LINE), ('Fig. 1 differs at 20 days.', LINE), ('Fig. 1 differs at 20 Days.', LINE),
                 ('Fig. 1 differs (t(15) = 3).', LINE), ('Fig. 1 is wrong.', LINE),
                 ('Fig. 2 shows 50.', LINE), ('The value was 50.', LINE), ('Fig. 1 shows A at 50.', []),
                 ('Fig. 1 shows A at 50.', bar_panels('Data')), ('Fig. 1 shows A at 50.', measured(Chart(), 'Figure 1.'))]
        for text, panels in cases:
            with self.subTest(text):
                plain, chart = self.plain_and_chart_prompts(text, panels)
                self.assertEqual(plain, chart)
                self.assertIs(chart[1], NUMERIC_CHECK_SCHEMA)

    def test_prompt_reserves_a_panel_and_a_value(self):
        text = 'Fig. 1 shows A at 50. ' + ' '.join(f'Row {i} had {i}/900 cases.' for i in range(1, 200))
        quote = 'Fig. 1 shows A at 50.'
        for limit in (32000, 11000):
            plain, chart = self.plain_and_chart_prompts(text, BARS, quote=quote, max_prompt=limit)
            self.assertLessEqual(len(chart[0]), limit)
            self.assertIs(chart[1], CHART_NUMERIC_CHECK_SCHEMA)
            invoke = Mock(call_args=Mock(args=chart))
            data = sent_data(invoke)
            self.assertEqual(data['chartPanels'], [dict(panelId='fig', figure='1', barLabels=['A', 'B'], seriesLabels=[], numericX=False)])
            raws = [e['raw'] for e in data['numericCatalog']]
            self.assertIn('50', raws)
        smallest = len(code._chart_prompt([dict(id='p1', text=text)], [finding('d', findingType='D4', quote=quote, evidence=[])], [e for e in build_proof_catalog([dict(id='p1', text=text)])['numericCatalog']
                                       if e['raw'] == '50'][:1], BARS))
        for limit, schema in ((smallest, CHART_NUMERIC_CHECK_SCHEMA), (smallest - 1, NUMERIC_CHECK_SCHEMA)):
            self.assertIs(self.plain_and_chart_prompts(text, BARS, quote=quote, max_prompt=limit)[1][1], schema)

    def test_unsent_ref_is_unknown(self):
        text = 'Fig. 1 shows A at 50. ' + ' '.join(f'Row {i} had {i}/900 cases.' for i in range(1, 400))
        ref = build_proof_catalog([dict(id='p1', text=text)])['numericCatalog'][-1]['refId']
        self.expect('error', 'unknown_ref', text, dict(valueRefId=ref), quote='Fig. 1 shows A at 50.', max_prompt=17000)

    def test_panels_load_only_for_a_chart_finding(self):
        load, invoke = Mock(return_value=BARS), Mock(return_value=dict(checks=[]))
        verify_findings_with_code([finding('a')], [], invoke, chart_panels=load)
        load.assert_not_called()
        self.assertIs(invoke.call_args.args[1], NUMERIC_CHECK_SCHEMA)
        found = [finding('a', findingType='D4', quote='Fig. 1 shows 50.', evidence=[])]
        with self.assertRaises(ReviewCancelled):
            verify_findings_with_code(found, [dict(id='p1', text='Fig. 1 shows 50.')], self.fail,
                                      chart_panels=Mock(side_effect=ReviewCancelled()))


if __name__ == '__main__':
    unittest.main()
