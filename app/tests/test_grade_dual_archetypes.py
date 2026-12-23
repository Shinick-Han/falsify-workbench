"""Offline tests for the slot rubric, edge reconciliation and dual-judge grading."""

import hashlib
import io
import itertools
import json
import random
import subprocess
import sys
import tempfile
import time
import types
import unittest
import uuid
from pathlib import Path
from unittest.mock import patch

from jsonschema import Draft202012Validator

ROOT = Path(__file__).resolve().parents[2]
LOCAL = ROOT / 'app' / 'local'
if str(LOCAL) not in sys.path:
    sys.path.insert(0, str(LOCAL))

from agy_backend import _prepare_schema
from hosted_runtime import ServiceError, backfill_grade
from hosted_runtime.grade_archetypes import (ARCHETYPES, GRADE_WEIGHTS, PAIRS_PER_TILE, assign_edge_matches, best_grade,
                                             infer_archetype, order_and_tile_pairs, read_tile, reconcile_dual_judges,
                                             resolve_exclusions, rollup_edge_verdict, verify_slot_eval)
from hosted_runtime.grade_service import (build_judge_backend, compute_run_metrics, grade_archived_job,
                                          grade_findings_dual, measure_refuted_true_positives)
from hosted_runtime.store import PUBLIC_GRADE_FIELDS, Store
from schema_wire import wire_schema

MODELS = ('claude-sonnet-5-5', 'gpt-6.3-astra', 'gemini-4-neon')
FINDING = {'id': 'F1', 'quote': 'p = 0.04, n = 40', 'rationale': '표 2의 표본 수와 본문이 서로 맞지 않는다.',
           'evidence': [{'quote': 'Table 2 reports n = 400', 'relation': '본문은 40명으로 적었다'}]}


def defect(d_id, **fields):
    return {'defectId': d_id, 'locationLabel': d_id, 'findingType': 'D1', **fields}


def finding(f_id, **fields):
    return {'id': f_id, 'locationLabel': f_id, 'quote': f'{f_id} n = 400', 'rationale': f'{f_id} 표본 수가 표와 서로 다르다', **fields}


def key(*d_ids, **fields):
    return {'defects': [defect(d_id) for d_id in d_ids], **fields}


def yes(span):
    return {'answer': 'yes', 'supportSpan': span}


NO, UNSURE = {'answer': 'no', 'supportSpan': ''}, {'answer': 'unsure', 'supportSpan': ''}


def slot_answers(grade, seen):
    """A_VALUE answers that roll up to grade; a trailing ? leaves BASIS unsure."""
    if grade == 'missed':
        return {'TARGET': NO, 'ERROR': NO, 'BASIS': NO}
    basis = {'detected': yes(seen['rationale']), 'partial': NO, 'partial?': UNSURE}[grade]
    return {'TARGET': yes(seen['quote']), 'ERROR': yes(seen['rationale']), 'BASIS': basis}


class Judge:
    """Answers from {(defect, finding): grade}; it finds the real ids through locationLabel, as aliases are opaque."""

    def __init__(self, model, table=(), issues=None, drop=None, status='ok'):
        self.model, self.table, self.issues = model, dict(table), issues or {}
        self.drop, self.status, self.prompts, self.asked = drop, status, [], []

    def infer(self, prompt, schema):
        Draft202012Validator.check_schema(schema)
        data = json.loads(prompt[prompt.index('\n{"') + 1:])
        self.prompts.append(data)
        response = self.edges(data) if 'pairs' in data else self.exclusions(data)
        if self.drop is None:
            Draft202012Validator(schema).validate(response)
        return {'status': self.status, 'response': response if self.status == 'ok' else None}

    def edges(self, data):
        defects = {d['defectId']: d['locationLabel'] for d in data['defects']}
        findings = {f['id']: f for f in data['findings']}
        out = {}
        for archetype, pairs in data['pairs'].items():
            out[archetype] = []
            for d_alias, f_alias in pairs:
                pair = (defects[d_alias], findings[f_alias]['locationLabel'])
                self.asked.append(pair)
                if pair != self.drop:
                    out[archetype].append({'defectId': d_alias, 'findingId': f_alias,
                                           **slot_answers(self.table.get(pair, 'missed'), findings[f_alias])})
        return out

    def exclusions(self, data):
        return {'items': [{'findingId': f['id'], 'issueId': self.issues.get(f['locationLabel'])} for f in data['findings']]}


def judges(a, b, **options):
    return [Judge(MODELS[0], a, **options), Judge(MODELS[1], b, **options)]


def edges(table):
    return {pair: {'grade': grade.rstrip('?'), 'needsTiebreak': grade.endswith('?')} for pair, grade in table.items()}


def verdicts(grading):
    return {item['defectId']: item['verdict'] for item in grading['items']}


class RubricTests(unittest.TestCase):
    def test_archetype_from_field_type_and_fallback(self):
        cases = {'D1': 'A_VALUE', 'MATH': 'A_VALUE', 'algo': 'A_VALUE', 'D4': 'A_PAIR', 'D4-1 outcome': 'A_PAIR',
                 'D4-2': 'A_PAIR', 'D3': 'A_OMISSION', 'OMISSION': 'A_OMISSION', 'D5': 'A_OMISSION', 'D6(누락)': 'A_OMISSION',
                 'D2': 'A_REFERENCE', 'S1': 'A_SEMANTIC', 'TERM': 'A_SEMANTIC'}
        for kind, archetype in cases.items():
            self.assertEqual(infer_archetype({'findingType': kind}), archetype, kind)
        for kind in ('OTHER', 'D9', 'D12', '수치 불일치', '', None):
            self.assertEqual(infer_archetype({'findingType': kind, 'before': 'a', 'after': 'b'}), 'A_VALUE', kind)
            self.assertEqual(infer_archetype({'findingType': kind}), 'A_SEMANTIC', kind)
        self.assertEqual(infer_archetype({'findingType': 'D1', 'archetype': 'A_PAIR'}), 'A_PAIR')
        self.assertEqual(infer_archetype({'findingType': 'D1', 'archetype': 'A_NONE'}), 'A_VALUE')

    def test_every_slot_combination_rolls_up_by_the_rubric(self):
        rules = {
            'A_VALUE': lambda t, e, b: 'detected' if t and e and b else 'partial' if t and e else 'missed',
            'A_PAIR': lambda a, b, c: 'detected' if a and b and c else 'partial' if (a or b) and c else 'missed',
        }
        for archetype, rubric in ARCHETYPES.items():
            rule = rules.get(archetype, lambda loc, main, weak: 'missed' if not loc else 'detected' if main else
                             'partial' if weak else 'missed')
            for bits in itertools.product([True, False], repeat=3):
                answers = {slot: yes(FINDING['rationale']) if bit else NO for slot, bit in zip(rubric['slots'], bits)}
                self.assertEqual(rollup_edge_verdict(archetype, answers, FINDING),
                                 {'grade': rule(*bits), 'needsTiebreak': False}, (archetype, bits))

    def test_support_spans_are_checked_per_slot(self):
        cases = [
            ('TARGET', 'n =  40', 'yes'), ('TARGET', 'Table 2', 'yes'), ('TARGET', '40', 'yes'), ('TARGET', '4', 'unsure'),
            ('TARGET', '2', 'yes'), ('TARGET', 'n', 'unsure'), ('TARGET', '', 'unsure'), ('TARGET', 'n = 41', 'unsure'),
            ('ERROR', 'p=', 'unsure'), ('ERROR', 'p = 0.04, n = 40', 'unsure'), ('ERROR', '표본 수', 'unsure'),
            ('ERROR', '표본 수와 본문이 서로', 'yes'), ('BASIS', 'Table 2 reports', 'yes'), ('BASIS', '본문은 40명으로 적었다', 'yes'),
            ('CONFLICT', '지어낸 근거 문장입니다', 'unsure')]
        for slot, span, expected in cases:
            self.assertEqual(verify_slot_eval(slot, yes(span), FINDING), expected, (slot, span))
        for answer, expected in [(NO, 'no'), (UNSURE, 'unsure'), (None, 'unsure')]:
            self.assertEqual(verify_slot_eval('TARGET', answer, FINDING), expected)
        fabricated = {'TARGET': yes('n = 40'), 'ERROR': yes('표본 수와 본문이'), 'BASIS': yes('p=')}
        self.assertEqual(rollup_edge_verdict('A_VALUE', fabricated, FINDING), {'grade': 'partial', 'needsTiebreak': True})


class TileTests(unittest.TestCase):
    def test_every_pair_is_tiled_once_whatever_its_page(self):
        defects = [defect('D1', page=3), defect('D2', page=12, locationLabel='Table II'), defect('D3')]
        findings = [finding('F1', pageIndex=2), finding('F2', pageIndex=None), finding('F3', pageIndex=11)]
        everything = {(d['defectId'], f['id']) for d in defects for f in findings}
        for size in (1, 4, PAIRS_PER_TILE):
            tiles = order_and_tile_pairs(defects, findings, size=size)
            flat = [pair for tile in tiles for pair in tile]
            self.assertEqual((len(flat), set(flat)), (9, everything))
            self.assertLessEqual(max(map(len, tiles)), size)
            self.assertEqual(tiles, order_and_tile_pairs(defects, findings, size=size))
        self.assertEqual(flat[:2], [('D1', 'F1'), ('D2', 'F3')])
        self.assertIn(('D2', 'F1'), flat)
        self.assertEqual(order_and_tile_pairs(defects, findings, only={('D2', 'F2')}), [[('D2', 'F2')]])

    def test_a_tile_needs_each_pair_exactly_once(self):
        tile, archetypes = [('D1', 'F1'), ('D1', 'F2')], {'D1': 'A_VALUE'}
        findings = {f_id: finding(f_id) for f_id in ('F1', 'F2')}
        rows = [('A_VALUE', {'defectId': 'D1', 'findingId': f_id, **slot_answers('detected', findings[f_id])}) for f_id in findings]
        self.assertEqual(read_tile(rows, tile, archetypes, findings), edges(dict.fromkeys(tile, 'detected')))
        for bad in (rows[:1], [*rows, rows[0]], [rows[0], ('A_PAIR', rows[1][1])]):
            self.assertIsNone(read_tile(bad, tile, archetypes, findings))


class ReconcileTests(unittest.TestCase):
    def merge(self, a, b, c=None):
        asked = []

        def ask(pairs):
            asked.extend(pairs)
            return None if c is None else edges({pair: c[pair] for pair in pairs})
        return reconcile_dual_judges(edges(a), edges(b), ask), asked

    def test_agreement_needs_no_tiebreaker(self):
        table = {('D1', 'F1'): 'detected', ('D1', 'F2'): 'partial', ('D2', 'F1'): 'missed'}
        merged, asked = self.merge(table, table)
        self.assertEqual((asked, merged['edges']), ([], {('D1', 'F1'): 'detected', ('D1', 'F2'): 'partial'}))

    def test_agreed_grade_with_an_unsure_slot_still_goes_to_c(self):
        pair = ('D1', 'F1')
        for a, b in [('partial?', 'partial'), ('partial', 'partial?'), ('missed?', 'missed')]:
            self.assertEqual(self.merge({pair: a}, {pair: b}, {pair: 'missed'})[1], [pair])

    def test_contested_edges_keep_the_second_highest_vote(self):
        pair = ('D1', 'F1')
        for a, b, c, expected in [
                ('detected', 'missed', 'detected', 'detected'), ('detected', 'partial', 'detected', 'detected'),
                ('detected', 'missed', 'partial', 'partial'), ('partial', 'missed', 'partial', 'partial'),
                ('detected', 'partial', 'missed', 'partial'), ('detected', 'missed', 'missed', None)]:
            self.assertEqual(self.merge({pair: a}, {pair: b}, {pair: c})[0]['edges'].get(pair), expected, (a, b, c))

    def test_id_conflict_sends_only_contested_edges_and_may_leave_the_defect_unstable(self):
        f1, f2, f3 = (('D1', f_id) for f_id in ('F1', 'F2', 'F3'))
        a, b = {f1: 'detected', f2: 'missed', f3: 'partial'}, {f1: 'missed', f2: 'detected', f3: 'partial'}
        merged, asked = self.merge(a, b, {f1: 'missed', f2: 'missed'})
        self.assertEqual((asked, merged['edges'], merged['unstableDefects']), ([f1, f2], {f3: 'partial'}, set()))
        a.pop(f3), b.pop(f3)
        merged, _ = self.merge(a, b, {f1: 'missed', f2: 'missed'})
        self.assertEqual((merged['edges'], merged['unstableDefects']), ({}, {'D1'}))

    def test_missing_answers_are_incomplete(self):
        pair, full = ('D1', 'F1'), edges({('D1', 'F1'): 'detected'})
        self.assertTrue(self.merge({pair: 'detected'}, {pair: 'partial'})[0]['incomplete'])
        for a, b in [(None, full), (full, None), (full, {})]:
            self.assertTrue(reconcile_dual_judges(a, b, self.fail)['incomplete'])
        self.assertTrue(reconcile_dual_judges(full, edges({pair: 'missed'}), lambda pairs: {})['incomplete'])

    def test_exclusions_need_two_votes_for_the_same_issue(self):
        a, b = {'F1': 'X1', 'F2': 'X1', 'F3': 'X1', 'F4': None}, {'F1': 'X1', 'F2': 'X2', 'F3': None, 'F4': 'X2'}
        for vote, expected in [('X2', {'F1': 'X1', 'F2': 'X2'}), ('X3', {'F1': 'X1'}), (None, {'F1': 'X1'})]:
            self.assertEqual(resolve_exclusions(a, b, lambda split: dict.fromkeys(split, vote)), expected)
        self.assertIsNone(resolve_exclusions(a, b, lambda split: None))


def objective(defects, kept):
    """(weight, covered defects in order, detected defects in order) of kept edges."""
    grades = [best_grade(kept.get(d['defectId'], {}).values()) for d in defects]
    return (sum(GRADE_WEIGHTS[g] for g in grades), [g != 'missed' for g in grades], [g == 'detected' for g in grades])


def brute_force(defects, table):
    group = {d['defectId']: d.get('sharedRootGroup') or d['defectId'] for d in defects}
    links = {}
    for d_id, f_id in table:
        links.setdefault(f_id, set()).add(group[d_id])
    best = None
    for choice in itertools.product(*links.values()):
        owner, kept = dict(zip(links, choice)), {}
        for (d_id, f_id), grade in table.items():
            if owner[f_id] == group[d_id]:
                kept.setdefault(d_id, {})[f_id] = grade
        score = objective(defects, kept)
        best = score if best is None or score > best else best
    return best


class AssignmentTests(unittest.TestCase):
    def test_named_assignments(self):
        cases = [
            ('both findings stay', {('D1', 'F1'): 'detected', ('D1', 'F2'): 'detected'}, {'D1': {'F1': 'detected', 'F2': 'detected'}}),
            ('the verdict follows the surviving edge',
             {('D1', 'F1'): 'detected', ('D1', 'F2'): 'partial', ('D2', 'F1'): 'detected'},
             {'D1': {'F2': 'partial'}, 'D2': {'F1': 'detected'}}),
            ('an earlier defect wins a tie', {('D1', 'F1'): 'partial', ('D2', 'F1'): 'partial'}, {'D1': {'F1': 'partial'}}),
            ('a heavier later defect wins', {('D1', 'F1'): 'partial', ('D2', 'F1'): 'detected'}, {'D2': {'F1': 'detected'}})]
        for name, table, expected in cases:
            kept = assign_edge_matches([defect('D1'), defect('D2')], table, ['F1', 'F2'])
            self.assertEqual({d_id: row for d_id, row in kept.items() if row}, expected, name)
        grouped = [defect('D1', sharedRootGroup='G'), defect('D2', sharedRootGroup='G')]
        table = {('D1', 'F1'): 'detected', ('D2', 'F1'): 'partial'}
        self.assertEqual(assign_edge_matches(grouped, table, ['F1']), {'D1': {'F1': 'detected'}, 'D2': {'F1': 'partial'}})

    def test_random_assignments_are_optimal(self):
        rng = random.Random(30)
        for round_index in range(400):
            groups = [None] if round_index % 2 else [None, 'G', 'H']
            defects = [defect(f'D{n}', **({'sharedRootGroup': g} if (g := rng.choice(groups)) else {})) for n in range(rng.randint(1, 5))]
            ids = [f'F{n}' for n in range(rng.randint(1, 5))]
            table = {(d['defectId'], f_id): rng.choice(['detected', 'partial']) for d in defects for f_id in ids if rng.random() < 0.6}
            kept = assign_edge_matches(defects, table, ids)
            self.assertEqual(objective(defects, kept), brute_force(defects, table) if table else objective(defects, {}), table)
            self.assertEqual({f_id for row in kept.values() for f_id in row}, {f_id for _, f_id in table})

    def test_dense_findings_stay_tractable(self):
        rng, ids = random.Random(5), [f'F{n}' for n in range(30)]
        defects = [defect(f'D{n}') for n in range(30)]
        table = {(d['defectId'], f_id): rng.choice(['detected', 'partial']) for d in defects for f_id in ids}
        started = time.monotonic()
        self.assertEqual(objective(defects, assign_edge_matches(defects, table, ids))[0], 60)
        self.assertLess(time.monotonic() - started, 10)


class DualGradingTests(unittest.TestCase):
    F2 = [finding('F1'), finding('F2')]

    def grade(self, a, b, c=None, answer_key=None, findings=None, **options):
        tiebreaker = None if c is None else Judge(MODELS[2], c, issues=options.get('issues'))
        return grade_findings_dual(answer_key or key('D1', 'D2'), findings or self.F2, judges=judges(a, b, **options),
                                   tiebreaker=tiebreaker, seed='s')

    def test_judges_see_aliases_in_their_own_order_and_no_hints(self):
        ids = range(1, 9)
        findings = [finding(f'F{n}', codeVerification={'status': 'SECRET'}, refutation={'status': 'SECRET'}, quoteStatus='SECRET',
                            rationale=f'F{n} 표본 수가 서로 다르다 [CODE_VERIFIED: SECRET]') for n in ids]
        pair = judges({}, {})
        grading = grade_findings_dual(key(*(f'D{n}' for n in ids)), findings, judges=pair, seed='s')
        self.assertEqual(set(verdicts(grading).values()), {'missed'})
        orders = []
        for judge in pair:
            self.assertEqual(len(judge.asked), len(set(judge.asked)))
            self.assertEqual(len(judge.asked), 64)
            self.assertEqual(len(judge.prompts), 2)
            self.assertNotIn('SECRET', json.dumps(judge.prompts))
            data = judge.prompts[0]
            self.assertEqual([d['defectId'] for d in data['defects']], [f'D{n}' for n in range(1, len(data['defects']) + 1)])
            orders.append(([d['locationLabel'] for d in data['defects']], [f['locationLabel'] for f in data['findings']]))
        self.assertNotEqual(orders[0][0], orders[1][0])
        self.assertNotEqual(orders[0][1], orders[1][1])

    def test_schema_passes_every_backend_gate(self):
        seen = []
        judge = Judge(MODELS[0])
        infer = judge.infer
        judge.infer = lambda prompt, schema: seen.append(schema) or infer(prompt, schema)
        kinds = {'D1': 'D1', 'D2': 'D4', 'D3': 'D3', 'D4': 'D2', 'D5': 'S1'}
        answer_key = {'defects': [defect(d_id, findingType=kind) for d_id, kind in kinds.items()],
                      'excludedOriginalIssues': [{'id': 'X1', 'quote': 'teh'}]}
        judge.edges = lambda data: {name: [{'defectId': d, 'findingId': f, **dict.fromkeys(ARCHETYPES[name]['slots'], NO)}
                                           for d, f in pairs] for name, pairs in data['pairs'].items()}
        other = Judge(MODELS[1])
        other.edges = judge.edges
        self.assertNotIn('incomplete', grade_findings_dual(answer_key, self.F2, judges=[judge, other]))
        self.assertEqual(set(seen[0]['properties']), set(ARCHETYPES))
        self.assertEqual(len(seen), 2)
        for schema in seen:
            self.assertIsNone(_prepare_schema(schema)[2])
            self.assertEqual(wire_schema(schema), schema)
            self.assertLess(len(json.dumps(schema)), 16384)

    def test_edges_grades_and_metrics(self):
        table = {('D1', 'F1'): 'detected', ('D1', 'F2'): 'detected'}
        grading = self.grade(table, table)
        metrics = compute_run_metrics(self.F2, key('D1', 'D2'), grading)
        self.assertEqual((metrics['detected'], metrics['matchedCount'], metrics['effectivePrecision']), (1, 2, 1.0))
        table = {('D1', 'F1'): 'detected', ('D1', 'F2'): 'partial', ('D2', 'F1'): 'detected'}
        self.assertEqual(verdicts(self.grade(table, table)), {'D1': 'partial', 'D2': 'detected'})

    def test_only_contested_edges_reach_the_blind_tiebreaker(self):
        a, b = {('D1', 'F1'): 'partial?', ('D2', 'F2'): 'detected'}, {('D1', 'F1'): 'partial', ('D2', 'F2'): 'detected'}
        third = Judge(MODELS[2], {('D1', 'F1'): 'detected'})
        grading = grade_findings_dual(key('D1', 'D2'), self.F2, judges=judges(a, b), tiebreaker=third)
        self.assertEqual(third.asked, [('D1', 'F1')])
        self.assertEqual(verdicts(grading), {'D1': 'partial', 'D2': 'detected'})
        self.assertEqual(set(third.prompts[0]), {'defects', 'findings', 'pairs'})
        self.assertEqual(grading['judgeProtocol'], {'mode': 'dual', 'judges': list(MODELS[:2]), 'tiebreaker': MODELS[2], 'contestedEdges': 1})

    def test_unstable_defect(self):
        grading = self.grade({('D1', 'F1'): 'detected'}, {('D1', 'F2'): 'detected'}, {})
        self.assertEqual(grading['items'][0], {'defectId': 'D1', 'verdict': 'missed', 'matchedFindingIds': [], 'reason': '', 'unstable': True})
        self.assertEqual(grading['unstableDefects'], ['D1'])

    def test_incomplete_judging_is_never_scored(self):
        agreed, split = {('D1', 'F1'): 'detected'}, {('D1', 'F1'): 'partial'}
        failing = [Judge(MODELS[0], agreed), Judge(MODELS[1], agreed, status='error')]
        dropped = [Judge(MODELS[0], agreed), Judge(MODELS[1], agreed, drop=('D2', 'F2'))]
        broken_c = Judge(MODELS[2], agreed, status='timeout')
        for pair, third in [(failing, None), (dropped, None), (judges(agreed, split), None), (judges(agreed, split), broken_c)]:
            answer_key = key('D1', 'D2', keyKind='synthetic-complete')
            grading = grade_findings_dual(answer_key, self.F2, judges=pair, tiebreaker=third)
            metrics = compute_run_metrics(self.F2, answer_key, grading)
            self.assertIs(metrics['incomplete'], True)
            self.assertEqual([metrics[name] for name in ('strictRecall', 'weightedRecall', 'effectivePrecision', 'unmatched', 'missed')], [None] * 5)

    def test_exclusions_run_after_assignment(self):
        answer_key = key('D1', excludedOriginalIssues=[{'id': 'X1', 'quote': 'teh'}, {'id': 'X2', 'quote': 'adn'}])
        table = {('D1', 'F1'): 'detected'}
        pair = judges(table, table, issues={'F1': 'X1', 'F2': 'X1'})
        grading = grade_findings_dual(answer_key, self.F2, judges=pair)
        self.assertEqual(grading['excludedMatches'], [{'findingId': 'F2', 'issueId': 'X1', 'reason': ''}])
        self.assertEqual([f['locationLabel'] for f in pair[0].prompts[-1]['findings']], ['F2'])
        pair[1].issues = {'F2': 'X2'}
        for vote, expected in [('X2', ['X2']), (None, [])]:
            third = Judge(MODELS[2], issues={'F2': vote})
            grading = grade_findings_dual(answer_key, self.F2, judges=pair, tiebreaker=third)
            self.assertEqual([m['issueId'] for m in grading['excludedMatches']], expected)
        self.assertTrue(grade_findings_dual(answer_key, self.F2, judges=pair)['incomplete'])

    def test_judges_come_from_different_families(self):
        for models in [('claude-sonnet-5-5', 'claude-opus-5-5'), (*MODELS[:2], 'gpt-6.3-nova'), ('claude-sonnet-5-5', 'llama')]:
            pair, third = [Judge(model) for model in models[:2]], Judge(models[2]) if models[2:] else None
            with self.assertRaises(ServiceError):
                grade_findings_dual(key('D1'), self.F2, judges=pair, tiebreaker=third)

    def test_empty_sides_need_no_calls(self):
        pair = judges({}, {})
        self.assertEqual(verdicts(grade_findings_dual(key('D1'), [], judges=pair)), {'D1': 'missed'})
        self.assertTrue(grade_findings_dual(key(cleanControl=True), self.F2, judges=pair)['cleanControl'])
        self.assertEqual(pair[0].prompts + pair[1].prompts, [])

    def test_backend_router(self):
        created = []
        module = types.ModuleType('cli_broker')
        module.CliBrokerBackend = lambda **options: created.append(options)
        with patch.dict(sys.modules, {'cli_broker': module}):
            for model in MODELS:
                build_judge_backend(model, 'high', 'sock')
            with self.assertRaises(ServiceError):
                build_judge_backend('llama', 'high', 'sock')
        self.assertEqual([(c['provider'], c['model'], c['effort'], c['socket_path']) for c in created],
                         [(p, m, 'high', 'sock') for p, m in zip(('claude-cli', 'codex-cli', 'agy-cli'), MODELS)])


class JsParityTests(unittest.TestCase):
    def random_case(self, rng, index):
        d_ids, f_ids = [f'D{n}' for n in range(1, rng.randint(2, 6))], [f'F{n}' for n in range(1, rng.randint(2, 6))]
        grades = ['missed', 'missed', 'partial', 'detected', 'partial?']
        tables = [{(d, f): rng.choice(grades) for d in d_ids for f in f_ids} for _ in range(3)]
        issues = {f: rng.choice([None, 'X1']) for f in f_ids}
        answer_key = {'defects': [defect(d, **rng.choice([{}, {'sharedRootGroup': 'G'}])) for d in d_ids],
                      'excludedOriginalIssues': [{'id': 'X1', 'quote': 'teh'}]}
        findings = [finding(f) for f in f_ids]
        grading = grade_findings_dual(answer_key, findings, judges=judges(*tables[:2], issues=issues),
                                      tiebreaker=Judge(MODELS[2], tables[2], issues=issues), seed=index)
        return findings, answer_key, grading

    def test_completed_dual_output_scores_the_same_in_js(self):
        rng = random.Random(7)
        cases = [self.random_case(rng, index) for index in range(120)]
        script = """
        const doe = require('./app/dist/w8-doe-core.js');
        console.log(JSON.stringify(JSON.parse(require('fs').readFileSync(0,'utf8')).map(([findings,key,grading]) => {
          const m = doe.computeRunMetrics(findings,key,grading);
          return [m.strictRecall, m.weightedRecall, m.effectivePrecision, m.U_count, m.matchedCount, m.excludedCount,
            m.contradiction, m.incomplete, m.byDefect.map(d => d.verdict)];
        })));
        """
        js = json.loads(subprocess.check_output(['node', '-e', script], cwd=ROOT, input=json.dumps(cases).encode()))
        self.assertTrue(any(row[3] for row in js) and any(row[5] for row in js))
        for (findings, answer_key, grading), expected in zip(cases, js):
            m = compute_run_metrics(findings, answer_key, grading)
            self.assertEqual([m[name] for name in ('strictRecall', 'weightedRecall', 'effectivePrecision', 'unmatched', 'matchedCount',
                                                   'excludedCount', 'contradiction', 'incomplete')] + [list(verdicts(grading).values())], expected)
            self.assertIs(m['incomplete'], False)


class ArchiveTests(unittest.TestCase):
    TABLE = {('D1', 'F1'): 'detected', ('D2', 'F2'): 'partial', ('D2', 'F9'): 'detected'}

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.store = Store(tmp.name)
        self.digest = hashlib.sha256(b'paper').hexdigest()
        upload, _ = self.store.put_upload('atl:owner', 'p.pdf', 'application/pdf', b'paper')
        self.job = str(uuid.uuid4())
        self.store.create_job(owner_id='atl:owner', job_id=self.job, idempotency_key=self.job, request_hash=self.job, role='blue',
                              model='m', effort='high', provider='cli', progress={}, upload_id=upload['id'])
        self.store.transition('atl:owner', self.job, ['queued'], 'running')
        result = dict(findings=[finding('F1'), finding('F2')], status='ok', coverage={'complete': True}, refutedCandidates=[
            finding('F9', refutation={'status': 'auto_refuted_candidate'}), finding('F8', refutation={'status': 'auto_refuted_candidate'})])
        self.store.complete_job('atl:owner', self.job, result=result, result_bytes=b'{}', usage=None, archive_meta={'prompt': 'x'})

    def backfill(self, *flags, answer_key=None, status='ok'):
        path = self.store.state_dir / 'map.json'
        path.write_text(json.dumps({self.digest: answer_key or key('D1', 'D2')}))

        def build(model, cli_socket=None):
            return Judge(model, self.TABLE, status=status)
        with patch('hosted_runtime.backfill_grade.build_judge_backend', build), patch('sys.stdout', new_callable=io.StringIO) as output:
            backfill_grade.main(['--state-dir', str(self.store.state_dir), '--answer-keys', str(path), '--dual-judge',
                                 '--judge-models', ','.join(MODELS), *flags])
        return json.loads(output.getvalue())

    def row(self):
        with self.store._read() as conn:
            row = conn.execute('SELECT grade_json, grade_history_json FROM archive_runs').fetchone()
        return [value and json.loads(value) for value in row]

    def test_audit_fields_stay_private_across_a_regrade(self):
        self.assertEqual(self.backfill('--audit-refuted')['graded'], 1)
        first = self.row()[0]
        self.assertEqual(first['refutedTruePositive'], {
            'refutedCandidates': 2, 'refutedTruePositiveCandidates': {'strict': 1, 'strictPlusPartial': 1}, 'refutedTruePositiveDefects': 1,
            'byRefuteKind': {'auto_refuted_candidate': {'candidates': 2, 'strict': 1, 'strictPlusPartial': 1}}})
        self.assertEqual((first['judgeModel'], first['judgeProtocol']['mode'], len(first['edges'])), ('+'.join(MODELS), 'dual', 2))
        self.assertEqual(self.backfill('--regrade')['graded'], 1)
        second, history = self.row()
        self.assertNotIn('refutedTruePositive', second)
        self.assertEqual(history[0]['grade'], first)
        for run in (self.store.list_archive_runs()['items'][0], self.store.get_public_archive_run(self.job, self.digest)):
            self.assertLessEqual(set(run['grade']), set(PUBLIC_GRADE_FIELDS))
            self.assertEqual((run['grade']['detected'], run['grade']['partial'], run['grade']['incomplete']), (1, 1, False))
            for private in ('refuted', 'unstable', 'judgeProtocol', 'edges', 'history'):
                self.assertNotIn(private, json.dumps(run))

    def test_natural_keys_have_no_refutation_audit(self):
        self.backfill('--audit-refuted', answer_key=key('D1', 'D2', keyKind='natural-partial'))
        self.assertNotIn('refutedTruePositive', self.row()[0])

    def test_incomplete_grading_is_not_recorded(self):
        self.assertEqual(self.backfill(status='error'), dict(total_ungraded=1, matched=1, graded=0, skipped_not_scoreable=0, errors=1))
        self.assertEqual(self.row(), [None, None])

    def test_refuted_candidates_are_read_with_the_callers_owners(self):
        options = dict(job_id=self.job, file_hash=self.digest, dual_backends=judges(self.TABLE, self.TABLE), audit_refuted=True)
        with self.assertRaises(ServiceError) as caught:
            grade_archived_job(self.store, key('D1', 'D2'), caller_owner_id='atl:other', **options)
        self.assertEqual(caught.exception.code, 'job_not_found')
        with patch.object(self.store, 'get_archived_refuted_candidates', return_value=None) as read:
            grade_archived_job(self.store, key('D1', 'D2'), caller_owner_id='atl:owner', **options)
        read.assert_called_once_with(self.job, self.digest, allowed_owners={'atl:owner', 'pub:open'})

    def test_refuted_measure_works_with_single_judge_items(self):
        def grade(answer_key, findings):
            self.assertEqual([f['id'] for f in findings], ['R1', 'R2'])
            return {'items': [{'defectId': 'D1', 'verdict': 'partial', 'matchedFindingIds': ['R2']},
                              {'defectId': 'D2', 'verdict': 'missed', 'matchedFindingIds': []}]}
        out = measure_refuted_true_positives(key('D1', 'D2'), [finding('F1'), finding('F2')], grade_fn=grade)
        self.assertEqual((out['refutedTruePositiveCandidates'], out['refutedTruePositiveDefects']), ({'strict': 0, 'strictPlusPartial': 1}, 1))
        self.assertEqual(measure_refuted_true_positives(key('D1'), None)['refutedCandidates'], 0)
        self.assertEqual(measure_refuted_true_positives(key('D1'), [], grade_fn=lambda *_: {'incomplete': True}), {'incomplete': True})

    def test_judge_flags_are_checked_before_any_grading(self):
        for flags in (['--dual-judge'], ['--judge-models', 'a,b'], ['--dual-judge', '--judge-models', 'claude-a,claude-b']):
            with patch('sys.stderr', new_callable=io.StringIO), self.assertRaises(SystemExit):
                backfill_grade.main(['--state-dir', str(self.store.state_dir), '--answer-keys', 'none.json', *flags])


if __name__ == '__main__':
    unittest.main()
