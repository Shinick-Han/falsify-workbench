"""Offline team planning, settlement and verification on synthetic papers."""
import copy
import hashlib
import json
import os
import sys
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'local'))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import pymupdf

import blue_service as blue
from hosted_runtime import blue_sensor_bridge as bridge, blue_team as team, service as runtime
from hosted_runtime.grade_service import can_score_result
from test_chart_claim_bounds import BLUE, LINEAR, Chart
from test_hosted_runtime import MODEL, BaseRuntimeTest, OWNER, wait_state
from test_hosted_single_call_blue import STRUCTURED, TABLE
from test_p7_blue_core import VISUAL, finding, paper, refuting, reply, request, with_methods

CLAUDE, GPT, AGY = MODELS = ('claude-sonnet-5-5', 'gpt-5', 'gemini-4-neon')
ENV = {'HOSTED_AI_MODELS': ','.join(MODELS)}
BASE = dict(has_cli_socket=True, base_model=CLAUDE, base_effort='max')
ITEM = finding(findingType='D1', verdictLabel='아님')
META = {'status': 'confirmed'}


def code_check(findings, segments, invoke, *, max_prompt, cancelled):
    invoke('CHECK', {'properties': {'findings': {}}}, 'code_verifying')
    findings[0]['codeVerification'] = META
    return findings, dict(attempted=True, applied=True, confirmed=1)


def role_of(prompt):
    return next((r for r in team.ROLES if f'Focus ({r})' in prompt), 'tail')


class TeamSelection(unittest.TestCase):
    def test_priority_and_effort(self):
        def pick(visual=False, efforts=('high',), socket=True):
            roles = team.select_team_models(MODELS, efforts, need_visual=visual,
                                            **dict(BASE, has_cli_socket=socket))
            return [(roles[r]['model'], roles[r]['effort']) for r in team.ROLES]
        self.assertEqual(pick(), [(GPT, 'high'), (CLAUDE, 'high'), (AGY, 'high')])
        self.assertEqual(pick(True)[2], (CLAUDE, 'high'))
        self.assertEqual(pick(efforts=('max', 'low', 'xhigh'))[2], (AGY, 'xhigh'))
        self.assertEqual(pick(efforts=('max',))[2], (CLAUDE, 'max'))
        self.assertEqual(pick(socket=False), [(CLAUDE, 'max')] * 3)
        only_agy = team.select_team_models([AGY], ('high',), need_visual=True,
                                           **dict(BASE, base_model=AGY, base_effort='high'))
        self.assertIsNone(only_agy['visual_citation']['model'])

    def test_cross_family_only_if_eligible(self):
        def choose(models, visual=False):
            return team.select_team_verifier(models, ('high',), majority_family='anthropic', need_visual=visual, **BASE)
        self.assertEqual(choose(MODELS), (GPT, 'high', True))
        self.assertEqual(choose([AGY]), (AGY, 'high', True))
        for models in ([AGY], [CLAUDE]):
            self.assertEqual(choose(models, True), (CLAUDE, 'max', False))

    def test_location_first_and_unique_same_role(self):
        a = dict(ITEM, span=[10, 18], verdictLabel='확인필요')
        b = dict(ITEM, span=[13, 22])
        distinct = [dict(b, span=[18, 26]), dict(b, rationale='Compare these numbers 42.'),
                    dict(b, findingType='MATH'), dict(b, evidence=[]), dict(b, segmentId='p2-b1')]
        by_role = dict(zip(team.ROLES, ([a, a], [b], distinct)))
        out = team._cluster_union_findings(by_role, paper(chars=1000))
        self.assertEqual(len(out), 7)
        self.assertEqual(out[0]['verdictLabel'], '확인필요')
        self.assertEqual(out[1]['verdictLabel'], '아님')
        self.assertEqual(out[-1]['segmentId'], 'p2-b1')
        self.assertEqual([f['id'] for f in out], [f't{i}' for i in range(1, 8)])
        self.assertTrue(team._same_location(ITEM, dict(ITEM, quote='Table 1 reports')))
        self.assertFalse(team._same_location(ITEM, dict(ITEM, quote='Table 1')))
        self.assertFalse(team._same_location(ITEM, dict(ITEM, occurrence=1)))
        self.assertTrue(team._same_location(dict(ITEM, quote='a b c d'), dict(ITEM, quote='a b c e')))


class SingleCode(unittest.TestCase):
    def test_code_priority_isolation_and_round_trip(self):
        for budget, two_pass, calls in [(1, True, 1), (2, True, 2), (3, False, 2), (3, True, 3)]:
            data = request(paper(chars=1500), max_calls=budget)
            factory, observed, progress = Mock(), [], []
            opts = dict(two_pass=two_pass, code_verify=True)
            self.assertEqual(blue.validate_request(data, **opts)[1], calls)
            def response(*args):
                return reply(dict(ITEM), dict(ITEM, id='f2', findingType='D3'))
            engine = factory.return_value
            engine.infer.side_effect = engine.infer_visual.side_effect = response
            result = blue.run_review(data, progress.append, threading.Event(), hosted_factory=factory, **opts, **VISUAL,
                                     sensor_advisory='HINT', code_verifier=code_check, on_model_result=observed.append)
            cov = result['coverage']
            self.assertEqual((cov['calls'], cov['requiredCalls'], len(observed)), (calls,) * 3)
            self.assertEqual(factory.call_args.kwargs['max_calls'], calls)
            self.assertEqual('verifyPass' in cov, two_pass)
            self.assertEqual(result['findings'][0]['verdictLabel'], '아님')
            if budget == 1:
                self.assertEqual(cov['codeVerify']['skippedReason'], 'budget_exhausted')
                continue
            self.assertEqual(engine.infer.call_args.args[0], 'CHECK')
            self.assertEqual(engine.infer_visual.call_count, calls - 1)
            self.assertEqual(result['findings'][0]['codeVerification'], META)
            self.assertNotIn('codeVerification', result['findings'][1])
            if budget == 2:
                self.assertEqual(cov['verifyPass']['skippedReason'], 'budget_exhausted')
            elif two_pass:
                self.assertTrue(cov['verifyPass']['applied'])
                phases = [p['phase'] for p in progress]
                self.assertLess(phases.index('verifying'), phases.index('code_verifying'))

    @patch.dict(os.environ, {'HOSTED_AI_PROMPT_CHARS': '145000'})
    def test_after_hosted_batches_and_structured_reread(self):
        segments = paper(filler='"quoted" claim. ', chars=360000)
        scan = dict(status='ok', response=dict(status='ok', summary='check', evidence=[]))
        selection = dict(status='ok', response=dict(status='ok', targets=[
            dict(segmentId='p1-b1', anchor=TABLE, reason='check')]))
        for structured in (False, True):
            first = [scan] * 4 + [selection, reply(dict(ITEM))] if structured else [reply(dict(ITEM))] + [reply()] * 3
            calls = len(first) + 2
            data = request(segments, evidence=structured, max_calls=calls)
            factory = Mock()
            factory.return_value.infer.side_effect = first + [reply(dict(ITEM, rationale='Revised Pass-2 rationale.')), reply()]
            with patch('paper_evidence_blue.context_for_review', return_value=STRUCTURED):
                result = blue.run_review(data, Mock(), threading.Event(), hosted_factory=factory,
                                         two_pass=True, code_verify=True, code_verifier=code_check)
            self.assertEqual(result['coverage']['calls'], calls)
            active = result['findings'][0]
            self.assertEqual((active['rationale'], active['verdictLabel']), ('Revised Pass-2 rationale.', '아님'))
            self.assertEqual(active['codeVerification'], META)
            self.assertTrue(result['coverage']['verifyPass']['applied'])
            self.assertEqual('reread' in result['coverage'], structured)

    def test_code_skipped_without_candidates(self):
        for status, reason in [('ok', 'pass1_empty'), ('refusal', 'pass1_non_ok')]:
            factory = Mock()
            factory.return_value.infer.return_value = reply(status=status)
            result = blue.run_review(request(paper(chars=1500)), Mock(), threading.Event(),
                                     hosted_factory=factory, code_verify=True)
            self.assertEqual(result['coverage']['codeVerify']['skippedReason'], reason)
            self.assertEqual(result['coverage']['requiredCalls'], 1)


@patch.dict(os.environ, ENV)
class TeamRun(unittest.TestCase):
    def setUp(self):
        self.data = request(paper(chars=1500), max_calls=5)
        self.progress, self.cancelled = [], threading.Event()
        self.factory = Mock()
        self.engine = self.factory.return_value

    def review(self, **options):
        return team.run_team_review(self.data, self.progress.append, self.cancelled, available_models=MODELS,
                                    efforts=('high',), **options)

    def test_parallel_then_adjudication_then_code(self):
        barrier = threading.Barrier(3, timeout=5)
        seen = {}
        def respond(prompt, schema, images=()):
            role = role_of(prompt)
            if role != 'tail':
                barrier.wait()
                self.assertIn(f'HINT-{role}', prompt)
                seen[role] = images
                result = reply(dict(ITEM))
            elif prompt == 'CHECK':
                self.assertFalse(images)
                result = reply()
            else:
                self.assertNotIn('codeVerification', prompt)
                self.assertNotIn('HINT-', prompt)
                self.assertIn('Adversarial verification', prompt)
                self.assertEqual(images, VISUAL['visual_images'])
                result = reply(dict(ITEM, id='t1', rationale='Team verifier reworded rationale.'))
            return dict(result, request_id=role, usage={'inputTokens' if images else 'input_tokens': 2})
        self.engine.infer.side_effect = self.engine.infer_visual.side_effect = respond
        original = copy.deepcopy(self.data)
        with patch('cli_broker.CliBrokerBackend', self.factory):
            result = self.review(cli_socket='mock', specialist_advisory=lambda cap, role: 'HINT-' + role,
                                 code_verify=True, code_verifier=code_check, **VISUAL)
        self.assertEqual(original, self.data)
        self.assertEqual(seen, dict(numeric_math=(), method_logic=(), visual_citation=VISUAL['visual_images']))
        cov = result['coverage']
        info = cov['teamUp']
        self.assertEqual((info['rawUnionCount'], info['clusteredCount'], info['finalCount']), (3, 1, 1))
        self.assertTrue(info['heterogeneous'] and can_score_result(result))
        self.assertEqual(result['findings'][0]['rationale'], 'Team verifier reworded rationale.')
        self.assertEqual(result['findings'][0]['codeVerification'], META)
        self.assertEqual(result['usage'], {'inputTokens': 10})
        self.assertEqual(result['provider']['requestId'], 'tail')
        self.assertNotIn('reread', cov)
        self.assertEqual(cov['visual']['attached'], 2)
        self.assertTrue(cov['verifyPass']['crossFamily'])
        self.assertEqual(cov['verifyPass']['verifierModelRequested'], GPT)
        self.assertEqual([c.kwargs['model'] for c in self.factory.call_args_list[-2:]], [GPT, GPT])
        completed = [p['completedCalls'] for p in self.progress]
        self.assertEqual(completed, sorted(completed))
        self.assertEqual((completed[-1], cov['calls'], cov['requiredCalls']), (5, 5, 5))
        phases = [p['phase'] for p in self.progress]
        self.assertLess(phases.index('verifying'), phases.index('code_verifying'))

    def test_team_verifier_observed_not_overwritten_by_code_verify(self):
        def build(*args, model, **kwargs):
            def infer(prompt, schema):
                return dict(reply() if prompt == 'CHECK' else reply(dict(ITEM, id='t1')), provider_model=model)
            return Mock(infer=Mock(side_effect=infer))
        self.factory.side_effect = build
        with patch('cli_broker.CliBrokerBackend', self.factory):
            result = self.review(cli_socket='mock', code_verify=True, code_verifier=code_check)
        verify = result['coverage']['verifyPass']
        self.assertEqual(self.factory.call_args.kwargs['model'], GPT)
        self.assertEqual((verify['verifierModelRequested'], verify['verifierModelObserved']), (CLAUDE, CLAUDE))
        self.assertEqual(result['findings'][0]['codeVerification'], META)

    def test_refutation_is_a_preserved_proposal_only_when_applied(self):
        # The team verifier receives the whole paper when it fits.
        for index, second, applied, grounded in [(1, refuting(fid='t1'), True, True), (2, refuting(fid='t1'), True, True),
                                                 (1, refuting('1', fid='t1'), True, False),
                                                 (1, reply(status='refusal'), False, False)]:
            self.data = request(with_methods(paper(chars=1500), index=index), max_calls=5)
            self.engine.infer.side_effect = lambda prompt, schema: (
                copy.deepcopy(second) if role_of(prompt) == 'tail' else reply(copy.deepcopy(ITEM)))
            result = self.review(backend_factory=self.factory)
            verify, (active,) = result['coverage']['verifyPass'], result['findings']
            self.assertEqual((verify['applied'], verify['pass1Count'], verify['pass2Count'], verify['refutedCount']),
                             (applied, 1, int(applied), int(grounded)))
            self.assertEqual('refutation' in active, grounded)
            self.assertEqual('refutedCandidates' in result, grounded)
            if grounded:
                self.assertEqual(result['refutedCandidates'], [dict(active, verdictLabel='아님')])
                self.assertEqual((active['verdictLabel'], active['refutation']['refuteSegmentId']), ('확인필요', f'p{index + 1}-b1'))

    @patch.dict(os.environ, {'HOSTED_AI_PROMPT_CHARS': '145000'})
    def test_a_partly_delivered_paper_never_auto_refutes(self):
        self.data = request(with_methods(paper(filler='"quoted" claim. ', chars=360000), index=0), max_calls=14)
        self.engine.infer.side_effect = lambda prompt, schema: (
            refuting(fid='t1') if role_of(prompt) == 'tail' else
            reply(copy.deepcopy(ITEM)) if TABLE in prompt else reply())
        result = self.review(backend_factory=self.factory)
        active, = result['findings']
        self.assertEqual((active['verdictLabel'], active['refutation']['status']), ('확인필요', 'not_evaluable'))
        self.assertNotIn('refutedCandidates', result)
        self.assertEqual(result['coverage']['verifyPass']['refutedCount'], 0)

    def test_verified_citations_reach_the_tail_and_the_single_review(self):
        entry = 'Smith J. Effects of aspirin on cardiovascular mortality. 2021.'
        record = dict(title='Effects of aspirin on cardiovascular mortality', authors='Smith J', year=2021)
        cited = dict(ITEM, segmentId='p2-b1', quote=entry, evidence=[dict(segmentId='p2-b1', quote=entry, relation='source')])
        for budget, team_up, fid in ((5, True, 't1'), (2, False, 'f1')):
            self.data = request(with_methods(with_methods(paper(chars=1500), entry, 1)), max_calls=budget)
            self.engine.infer.side_effect = lambda prompt, schema: (
                refuting(fid=fid, kind='CITATION_RESOLVES', binds=None) if 'Adversarial verification' in prompt
                else reply(copy.deepcopy(cited)))
            for citations, refuted in ((None, 0), ([record], 1)):
                coverage = self.review(backend_factory=self.factory, two_pass=True, verified_citations=citations)['coverage']
                self.assertEqual((coverage['teamUp']['applied'], coverage['verifyPass']['refutedCount']), (team_up, refuted))

    def test_fallback_before_inference_and_strip_visual(self):
        self.data['harness']['adapter']['model'] = AGY
        self.engine.infer.side_effect = lambda *a: reply()
        for budget, length, reason in [(2, 50, 'budget_insufficient'), (5, 32000, 'plan_unavailable')]:
            self.factory.reset_mock()
            self.data['maxCalls'] = budget
            self.data['harness']['instructions'] = 'x' * length
            with patch('cli_broker.CliBrokerBackend', self.factory):
                result = self.review(cli_socket='mock', specialist_advisory=Mock(side_effect=AssertionError),
                                     sensor_advisory='REGULAR', **VISUAL)
            self.assertEqual(result['coverage']['teamUp']['skippedReason'], reason)
            self.assertEqual(result['coverage']['visual']['skippedReason'], 'provider_text_only')
            self.engine.infer.assert_called_once()
            self.engine.infer_visual.assert_not_called()
            self.assertIn('REGULAR', self.engine.infer.call_args.args[0])

    def test_unspent_code_call_available_for_adjudication(self):
        self.data['maxCalls'] = 4
        self.engine.infer.side_effect = lambda *a: reply(dict(ITEM))
        def skip(findings, *args, **kwargs):
            return findings, dict(attempted=False, applied=False, skippedReason='no_numeric_candidates')
        cov = self.review(backend_factory=self.factory, code_verify=True, code_verifier=skip)['coverage']
        self.assertEqual(cov['calls'], 4)
        self.assertTrue(cov['verifyPass']['applied'])
        self.assertFalse(cov['codeVerify']['attempted'])
        self.assertEqual(self.factory.call_count, 4)

    def test_socketless_all_providers_no_spare(self):
        self.data['maxCalls'] = 3
        self.engine.infer.side_effect = lambda *a: reply(dict(ITEM))
        for model in MODELS:
            self.data['harness']['adapter']['model'] = model
            cov = self.review(backend_factory=self.factory, code_verify=True)['coverage']
            self.assertFalse(cov['teamUp']['heterogeneous'])
            self.assertEqual(cov['calls'], 3)
            for key in ('codeVerify', 'verifyPass'):
                self.assertEqual(cov[key]['skippedReason'], 'budget_exhausted')

    def test_incomplete_role_blocks_scoring(self):
        for status in ('refusal', 'abstain', 'error'):
            def respond(prompt, schema):
                if role_of(prompt) != 'method_logic':
                    return reply()
                return dict(status='error') if status == 'error' else reply(status=status)
            self.engine.infer.side_effect = respond
            out = self.review(backend_factory=self.factory)
            self.assertFalse(can_score_result(out))
            cov = out['coverage']
            self.assertFalse(cov['complete'])
            self.assertTrue(cov['teamUp']['degraded'])
            self.assertEqual(cov['teamUp']['failedRoles'], ['method_logic'])
            self.assertEqual(cov['resultCoverage']['modelStatus'], 'refusal' if status == 'refusal' else 'abstain')

    def test_cancel_settles_late_usage(self):
        barrier = threading.Barrier(3, timeout=5)
        def respond(prompt, schema):
            role = role_of(prompt)
            barrier.wait()
            if role == 'numeric_math':
                self.cancelled.set()
                raise blue.ReviewCancelled('stop', dict(input_tokens=5), role, [role])
            self.assertTrue(self.cancelled.wait(5))
            return dict(reply(), request_id=role, provider_model=role, usage=dict(inputTokens=1))
        self.engine.infer.side_effect = respond
        with self.assertRaises(blue.ReviewCancelled) as ctx:
            self.review(backend_factory=self.factory)
        self.assertEqual(ctx.exception.usage, {'inputTokens': 7})
        self.assertEqual(set(ctx.exception.models), set(team.ROLES))
        self.assertEqual(ctx.exception.request_id, 'visual_citation')

    @patch.dict(os.environ, {'HOSTED_AI_PROMPT_CHARS': '145000'})
    def test_failed_second_batch_retains_first_usage_and_other_roles(self):
        self.data = request(paper(filler='"quoted" claim. ', chars=360000), max_calls=12)
        def respond(prompt, schema):
            if role_of(prompt) == 'numeric_math' and 'text batch 2' in prompt:
                raise team.AdapterFailure('timeout')
            return dict(reply(), usage=dict(output_tokens=1))
        self.engine.infer.side_effect = respond
        result = self.review(backend_factory=self.factory)
        self.assertEqual(result['usage'], {'outputTokens': 9})
        self.assertEqual(result['coverage']['calls'], 10)
        self.assertFalse(can_score_result(result))
        self.assertNotIn('_text_batches', self.data)


class TeamService(BaseRuntimeTest):
    def test_the_service_passes_verified_citations_to_the_team(self):
        asked = Mock(role='blue', team_up=True, code_verify=False, two_pass=False)
        with patch('hosted_runtime.blue_team.run_team_review') as run:
            self.service(None)._run_engine({}, asked, verified_citations=['record'])
        self.assertEqual(run.call_args.kwargs['verified_citations'], ['record'])

    def test_total_failure_billing_is_persisted(self):
        service = self.service(None)
        service.backend_factory = Mock()
        def fail(prompt, schema):
            return dict(status='error', error_code='timeout', usage=dict(input_tokens=7), request_id=role_of(prompt))
        service.backend_factory.return_value.infer.side_effect = fail
        body = self.body(self.upload(service), role='blue', useEvidence=False, teamUp=True)
        job, _ = service.submit_job(body)
        done = wait_state(service, OWNER, job['id'])
        self.assertEqual(done['state'], 'failed')
        self.assertEqual(done['usage'], {'inputTokens': 21})
        self.assertEqual(done['providerRequestId'], 'visual_citation')


CLAIM = 'Fig. 1 shows A at 90 in the final analysis.'


def chart_pdf(charts=1):
    """Pages with one sentence and one native bar chart; the bar A stands at 50."""
    out = pymupdf.open()
    for _ in range(charts):
        chart = Chart().y_axis(LINEAR).x_axis({}).bar(130, 200, 300, 'A').bar(210, 160, 300, 'B')
        chart.page.insert_text((120, 345), 'Figure 1. Mean response by group', fontsize=8)
        chart.page.insert_text((60, 380), CLAIM, fontsize=9)
        out.insert_pdf(chart.doc)
    return out.tobytes()


class ChartService(BaseRuntimeTest):
    """The whole hosted path from an uploaded PDF to the archived chart verdict, with an offline model."""

    def respond(self, prompt, schema, images=()):
        usage = dict(usage=dict(input_tokens=3), request_id='req', provider_model='m')
        if 'checks' not in schema['properties']:
            return dict(reply(dict(ITEM, segmentId=self.segment, quote=CLAIM, findingType='D4', evidence=[])), **usage)
        self.checks.append(prompt)
        sent = json.loads(prompt[prompt.index('{"candidates"'):])
        value = next(e['refId'] for e in sent['numericCatalog'] if e['raw'] == '90')
        claim = dict(panelId=sent['chartPanels'][0]['panelId'], valueRefId=value, barLabel='A')
        spec = dict.fromkeys(schema['properties']['checks']['items']['properties'])
        spec.update(findingId=sent['candidates'][0]['id'], op='chart_claim', chartClaimJson=json.dumps(claim))
        return dict(status='ok', response=dict(checks=[spec]), **usage)

    def run_job(self, raw=None, **body):
        self.checks, self.raw = [], raw or chart_pdf()
        self.segment = next(s['id'] for s in runtime.extract_pdf(self.raw)['segments'] if CLAIM in s['text'])
        service = self.service(None, max_upload_bytes=200000,
                               cli_socket=os.path.abspath('/tmp/falsify-test-broker.sock'))
        broker = Mock()
        broker.return_value.infer.side_effect = broker.return_value.infer_visual.side_effect = self.respond
        with patch('cli_broker.CliBrokerBackend', broker):
            job, _ = service.submit_job(self.body(self.upload(service, self.raw), role='blue', codeVerify=True, **body))
            return service, wait_state(service, OWNER, job['id'], timeout=20)

    def test_every_route_ends_in_an_archived_chart_verdict(self):
        routes = (('evidence', dict(useEvidence=True)), ('no evidence', dict(useEvidence=False)),
                  ('team', dict(useEvidence=False, teamUp=True)), ('team with evidence', dict(useEvidence=True, teamUp=True)),
                  ('team fallback', dict(useEvidence=False, teamUp=True, budget=dict(maxCalls=2))))
        for number, (name, options) in enumerate(routes):
            with self.subTest(name), patch.object(runtime, 'load_vector_chart_panels', wraps=bridge.load_vector_chart_panels) as load:
                service, done = self.run_job(job_id=f'job-chart-{number}', key=f'idem-chart-{number}', **options)
                self.assertEqual(done['state'], 'completed', done)
                coverage, (found,) = done['result']['coverage'], done['result']['findings']
                self.assertEqual((found['codeVerification']['status'], found['codeVerification']['grounding']),
                                 ('confirmed', 'vector_chart_bound'), found)
                self.assertEqual((coverage['codeVerify']['confirmed'], len(self.checks), load.call_count), (1, 1, 1))
                self.assertEqual(load.call_args.kwargs.get('store') is not None, options['useEvidence'])
                if options.get('teamUp'):
                    self.assertEqual(coverage['teamUp']['applied'], 'fallback' not in name)
                store, paper = service.store, hashlib.sha256(self.raw).hexdigest()
                self.assertEqual(store.get_grade_source(done['id'], paper)['kind'], 'live')
                store.prune_jobs(retention_seconds=1, now=time.time() + 60)
                kept = store.get_grade_source(done['id'], paper)
                self.assertEqual((kept['kind'], kept['findings'][0]['codeVerification']['grounding']), ('archived', 'vector_chart_bound'))
                service.close()

    def test_one_spare_call_is_the_only_code_call(self):
        _, done = self.run_job(useEvidence=False, budget=dict(maxCalls=1))
        self.assertEqual((done['state'], self.checks), ('completed', []))
        self.assertEqual(done['result']['coverage']['codeVerify']['skippedReason'], 'budget_exhausted')

    def test_cancelling_while_charts_load_keeps_the_paid_usage(self):
        def cancel(raw, *, cancelled, **bound):
            cancelled.set()
            return bridge.load_vector_chart_panels(raw, cancelled=cancelled, **bound)
        with patch.object(runtime, 'load_vector_chart_panels', side_effect=cancel):
            _, done = self.run_job(useEvidence=False)
        self.assertEqual((done['state'], done['usage'], self.checks), ('cancelled', {'inputTokens': 3}, []))

    def test_loader_only_serves_blue_code_checks(self):
        service = self.service(None)
        seen = []
        with patch.object(service, '_run_engine', side_effect=lambda data, request, **options: seen.append(options) or {}):
            for number, options in enumerate((dict(role='blue'), dict(role='red'), dict(role='blue', codeVerify=True))):
                upload = self.upload(service)
                job, _ = service.submit_job(self.body(upload, job_id=f'job-load-{number}', key=f'idem-load-{number}',
                                                      useEvidence=False, **options))
                wait_state(service, OWNER, job['id'])
        self.assertEqual([set(options) for options in seen], [set(), set(), {'chart_panels'}])


class ChartPanels(unittest.TestCase):
    def store(self, items, **page):
        """An evidence store of 50 items a page."""
        def list_items(paper_id, offset=0, limit=50):
            rest = offset + limit
            return dict(dict(paperId=paper_id, fileHash='hash', items=items[offset:rest],
                             nextOffset=rest if rest < len(items) else None), **page)
        return Mock(list_items=Mock(side_effect=list_items))

    def load(self, store=None, raw=None, **options):
        return bridge.load_vector_chart_panels(raw or chart_pdf(), store=store, paper_id='paper', file_hash='hash', **options)

    def test_charts_are_found_without_stored_figures(self):
        for store in (None, self.store([])):
            panel, = self.load(store)
            self.assertEqual((panel['status'], panel['figureLabel']), ('ready', '1'))
        self.assertEqual(len(self.load(raw=chart_pdf(3), max_figures=2)), 2)

    def test_stored_figures_come_from_every_page_of_the_store(self):
        table = dict(id='t', type='table', pageIndex=5, bbox=[0, 0, 1, 1])
        figure = dict(id='f', type='figure', pageIndex=0, bbox=[40, 40, 360, 330], caption='Figure 7. Data', classification='scientific')
        store = self.store([table] * 120 + [dict(figure, id='logo', classification='decorative'), figure])
        self.assertEqual([(p['panelId'], p['figureLabel'], p['status']) for p in self.load(store)], [('f', '7', 'ready')])
        self.assertEqual([c.kwargs['offset'] for c in store.list_items.call_args_list], [0, 50, 100])
        endless = Mock(list_items=Mock(side_effect=lambda paper_id, offset, limit: dict(
            paperId='paper', fileHash='hash', items=[table], nextOffset=offset + 1)))
        self.load(endless)
        self.assertEqual(endless.list_items.call_count, 64)

    def test_another_document_is_an_error_and_a_broken_pdf_is_not(self):
        for wrong in (dict(fileHash='other'), dict(paperId='other')):
            with self.assertRaisesRegex(ValueError, 'paper_evidence_hash_mismatch'):
                self.load(self.store([], **wrong))
        self.assertEqual(self.load(raw=b'no pdf'), [])
        self.assertEqual(len(self.load(Mock(list_items=Mock(side_effect=KeyError('paper'))))), 1)

    def test_cancellation_leaves_at_every_step(self):
        cancelled = threading.Event()
        cancelled.set()
        with self.assertRaises(blue.ReviewCancelled):
            self.load(cancelled=cancelled)
        import chart_claim_bounds
        for error in (None, RuntimeError('pdf')):
            late = threading.Event()
            def extract(*args):
                late.set()
                if error:
                    raise error
                return []
            with patch.object(chart_claim_bounds, 'extract_vector_chart_bounds', side_effect=extract):
                with self.assertRaises(blue.ReviewCancelled):
                    self.load(cancelled=late)
        for event in (None, threading.Event()):   # raised by the measurement itself, with no event set
            with patch.object(chart_claim_bounds, 'extract_vector_chart_bounds', side_effect=blue.ReviewCancelled()):
                with self.assertRaises(blue.ReviewCancelled):
                    self.load(cancelled=event)

    def test_custom_verifier_sees_panels_only_when_there_are_some(self):
        for panels, expected in ((None, {}), ([], dict(chart_panels=[]))):
            verifier = Mock(return_value=([], {}))
            blue._verify_code([ITEM], [], None, 9, verifier, None, None, Mock(), chart_panels=panels)
            self.assertEqual(verifier.call_args.kwargs, dict(max_prompt=9, cancelled=None, **expected))
