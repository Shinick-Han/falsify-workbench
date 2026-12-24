"""The operator adapter: verified inputs reach the vault, and every broken input stops before a test is spent."""

from __future__ import annotations

import contextlib
import copy
import hashlib
import io
import json
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

EVAL_DIR = Path(__file__).resolve().parent
LOCAL_DIR = EVAL_DIR.parents[1] / 'app' / 'local'
for _path in (EVAL_DIR, LOCAL_DIR):
    if str(_path) not in sys.path:
        sys.path.insert(0, str(_path))

import calibration_gap  # noqa: E402
import natural_key_builder as natural_keys  # noqa: E402
import promotion_vault as vault  # noqa: E402
import sealed_adapter as adapter  # noqa: E402
from hosted_runtime.grade_service import RUBRIC_HASH, compute_run_metrics, grade_findings  # noqa: E402
from hosted_runtime.store import Store  # noqa: E402

ADAPTER_CLI, VAULT_CLI = EVAL_DIR / 'sealed_adapter.py', EVAL_DIR / 'promotion_vault.py'
PY_CCN_PATH = EVAL_DIR.parents[1] / 'tools' / 'quality' / 'python-functions.py'
JUDGE_MODEL = 'claude-haiku-5-5'
MODELS = {'champion': 'blue-old', 'challenger': 'blue-new'}
TIERS = {'s': 'synthetic', 'n': 'natural', 'c': 'syntheticClean', 'o': 'realOriginal'}
SMALL = {'s': 2, 'n': 1, 'c': 2, 'o': 1}
FULL = {'s': 400, 'n': 30, 'c': 40, 'o': 30}
SIDES = {'pdf': 'pdf-mutation', 'source': 'source-native'}
QUOTES = {'d1': 'alpha mortality endpoint reached fourteen percent', 'd2': 'beta creatinine clearance dropped under thirty'}


def file_hash(work_id: str) -> str:
    return hashlib.sha256(work_id.encode()).hexdigest()


class Judge:
    """Answers the single-judge prompt: a finding named hit-<defectId> detects that defect."""

    def infer(self, prompt, _schema):
        data = json.loads(prompt[prompt.index('{'):])
        reported = {finding['id'] for finding in data['findings']}
        items = []
        for defect in data['defects']:
            matched = [f"hit-{defect['defectId']}"] if f"hit-{defect['defectId']}" in reported else []
            items.append({'defectId': defect['defectId'], 'verdict': 'detected' if matched else 'missed',
                          'matchedFindingIds': matched, 'reason': 'r'})
        return {'status': 'ok', 'response': {'items': items, 'excludedMatches': []}}


def answer_key(kind: str, work_id: str) -> dict:
    digest = file_hash(work_id)
    if kind == 'n':
        candidate = {'defectId': 'N1', 'page': 1, 'before': '0.54', 'after': '0.45', 'findingType': 'D1'}
        key = natural_keys.verify_candidates([candidate], ['recall was 0.54 here'], sensor_signals=[],
                                             paper={'fileHash': digest})['key']
        return {**key, 'humanConfirmed': True}
    if kind == 's':
        return {'keyKind': 'synthetic-complete', 'keyVersion': 'v1', 'paper': {'fileHash': digest},
                'defects': [{'defectId': 'S1', 'findingType': 'D1'}, {'defectId': 'S2', 'findingType': 'D3'}]}
    return natural_keys.make_clean_control_keys([digest], adapter.CONTROL_TIERS[TIERS[kind]])[0]


class World:
    """One complete challenge on disk and in memory; tests damage one part and rebuild."""

    def __init__(self, root: Path, sizes=SMALL, *, gain=True, runs=2):
        self.root, self.gain, self.runs = root, gain, runs
        ids = [f'{kind}{index:03d}' for kind, size in sizes.items() for index in range(size)]
        provenance = {'n': 'external_correction'}
        self.registry = vault.assign_splits([
            {'workId': work_id, 'fileHash': file_hash(work_id), 'split': 'sealed',
             'provenance': provenance.get(work_id[0], 'synthetic' if work_id[0] != 'o' else 'independent_review')}
            for work_id in ids])
        self.component = {work['workId']: work['componentId'] for work in self.registry['works']}
        self.keys = {work_id: answer_key(work_id[0], work_id) for work_id in ids}
        self.selection = {
            'schema': adapter.SELECTION_SCHEMA, 'epochId': 'e1', 'challengeId': 'ch-1',
            'expectedBinding': {'championModel': MODELS['champion'], 'challengerModel': MODELS['challenger'],
                                'judgeModel': JUDGE_MODEL, 'rubricHash': RUBRIC_HASH,
                                'syntheticKeyVersion': 'v1', 'naturalKeyVersion': 'v1'},
            'works': [{'workId': work_id, 'fileHash': file_hash(work_id), 'tier': TIERS[work_id[0]],
                       'championJobId': f'old-{work_id}', 'challengerJobId': f'new-{work_id}',
                       'answerKeyFile': f'{work_id}.json'} for work_id in ids],
            'leakPairs': [self.leak_pair(work_id) for work_id in ids if work_id[0] == 'c'],
        }
        pool = {kind: sorted(self.component[work_id] for work_id in ids if work_id[0] == kind) for kind in TIERS}
        self.manifest = {
            'challengeId': 'ch-1', 'epochId': 'e1', 'championHash': 'old', 'challengerHash': 'new', 'judgeHash': 'judge',
            'expectedNaturalComponents': pool['n'], 'expectedSyntheticComponents': pool['s'],
            'controlSpec': {'alphaG3Mode': 'epoch', 'bAbs': 0.2, 'deltaCNormalized': 0.3, 'flagCap': 10,
                            'requiredSyntheticCleanComponents': pool['c'], 'requiredRealOriginalComponents': pool['o']},
            'g1Spec': {'precisionGuardDelta': 0.3},
            'g2Spec': {'humanConfirmed': True, 'keyKind': 'natural-partial', 'margin': 0.3},
            'leakSpec': {'deltaL': 0.3, 'deltaLeakInc': 0.3, 'expectedComponents': pool['c']},
        }
        self.vault_spec = {'epochId': 'e1', 'kLife': 1, 'rMax': 1, 'maxTests': 1,
                           'syntheticComponentIds': pool['s'], 'naturalComponentIds': pool['n']}
        self.seal()
        self.grades = {arm: {work_id: self.grade(arm, work_id) for work_id in ids} for arm in MODELS}
        self.leaks = {arm: self.write_leaks(arm) for arm in MODELS}

    def seal(self) -> None:
        """Register the current keys, registry and selection."""
        bound = self.selection['expectedBinding']
        for tier in ('synthetic', 'natural'):
            bundle = {work['workId']: self.keys[work['workId']] for work in self.selection['works'] if work['tier'] == tier}
            bound[tier + 'KeyHash'] = self.manifest[tier + 'KeyHash'] = vault.canonical_hash(bundle)
        self.manifest['splitHash'] = vault.canonical_hash(self.registry)
        self.manifest['selectionHash'] = vault.canonical_hash(self.selection)

    # grades
    def findings(self, arm: str, work_id: str) -> list[dict]:
        kind = work_id[0]
        if kind == 's':
            improved = arm == 'challenger' and self.gain
            hits = ['S1', 'S2'] if improved else [] if work_id == 's000' else ['S1']  # s000: a silent champion run
        else:
            hits = {'n': ['N1'], 'c': [], 'o': ['flag']}[kind]
        return [{'id': f'hit-{name}', 'rationale': 'r'} for name in hits]

    def grade(self, arm: str, work_id: str) -> dict:
        key, findings = self.keys[work_id], self.findings(arm, work_id)
        grading = grade_findings(key, findings, backend_factory=Judge)
        stated = {'judgeModel': grading['model'], 'rubricHash': RUBRIC_HASH,
                  **({'keyVersion': key['keyVersion']} if 'keyVersion' in key else {})}
        return {'workId': work_id, 'fileHash': file_hash(work_id), 'model': MODELS[arm], **stated,
                'answerKeyHash': vault.canonical_hash(key),
                'metrics': {**compute_run_metrics(findings, key, grading), **stated}}

    # leak runs
    def run_names(self, arm: str, work_id: str) -> dict:
        return {side: [f'runs/{arm}-{work_id}-{side}-{index}.json' for index in range(self.runs)] for side in SIDES}

    def leak_pair(self, work_id: str) -> dict:
        return {'pairId': 'pair-' + work_id, 'workId': work_id, 'fileHash': file_hash(work_id),
                'expectedDefectIds': ['d1', 'd2'], 'expectedRunsPerPair': self.runs,
                'expectedChallengerRuns': self.run_names('challenger', work_id),
                'expectedChampionRuns': self.run_names('champion', work_id)}

    def write(self, name: str, document) -> Path:
        path = self.root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(document), encoding='utf-8')
        return path

    def edit(self, path, change) -> None:
        document = json.loads(Path(path).read_text(encoding='utf-8'))
        change(document)
        Path(path).write_text(json.dumps(document), encoding='utf-8')

    def write_leaks(self, arm: str) -> Path:
        self.write('gold.json', {'schema': 'falsify.red-gold-ledger.v1', 'defects': [
            {'defectId': name, 'after': quote, 'before': 'x', 'difficulty': 'L1', 'family': 'D1', 'pageIndex': 0,
             'rationale': 'y'} for name, quote in QUOTES.items()]})
        arms = []
        for pair in self.selection['leakPairs']:
            for side, names in self.run_names(arm, pair['workId']).items():
                for index, name in enumerate(names):
                    self.write(name, {
                        'agentId': f'reader-{index}', 'model': MODELS[arm], 'runId': name, 'schema': 'falsify.blue-report.v1',
                        'findings': [{'decision': 'defect', 'id': 'f1', 'pageIndex': 0, 'quote': QUOTES['d1']}]})
                arms.append({'arm': SIDES[side], 'pairId': pair['pairId'], 'gold': 'gold.json', 'blueRuns': names,
                             'workId': pair['workId'], 'componentId': self.component[pair['workId']]})
        return self.write(f'{arm}-leaks.json', {'schema': 'falsify.leak-dependence-input.v1', 'arms': arms})

    # archive
    def fill_archive(self, state_dir: Path) -> tuple[Store, list[dict]]:
        """An archive whose runs were all graded through the receipt wrapper."""
        store = Store(state_dir)
        jobs = [(work[arm + 'JobId'], work['workId'], arm) for work in self.selection['works'] for arm in MODELS]
        with store._write() as conn:
            conn.executemany(
                """INSERT INTO archive_runs (archive_id, job_id, created_at, completed_at, paper_hash, model, effort,
                   scoreable, findings_json) VALUES (?, ?, 't', 't', ?, ?, 'high', 1, ?)""",
                [(job, job, file_hash(work_id), MODELS[arm], json.dumps(self.findings(arm, work_id)))
                 for job, work_id, arm in jobs])
        return store, [self.receipt(store, job, work_id) for job, work_id, _ in jobs]

    def receipt(self, store, job, work_id, key=None, **options) -> dict:
        return adapter.grade_and_record_receipt(store, key or self.keys[work_id], job_id=job,
                                                file_hash=file_hash(work_id), backend_factory=Judge, **options)

    def build(self, **changes) -> dict:
        return adapter.build_sealed_bundle(**{
            'selection': self.selection, 'manifest': self.manifest, 'registry': self.registry, 'answer_keys': self.keys,
            'grades': self.grades, 'challenger_leak_manifest': self.leaks['challenger'],
            'champion_leak_manifest': self.leaks['champion'], **changes})


class AdapterCase(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)

    def assert_code(self, code, function, *args, **options):
        with self.assertRaises(ValueError) as caught:
            function(*args, **options)
        self.assertEqual(str(caught.exception), code)

    def assert_cases(self, cases, *, reseal=False):
        """Each case damages its own small world and must be refused with its code."""
        for index, (code, damage) in enumerate(cases):
            with self.subTest(code=code, index=index):
                world = World(self.root / f'case-{code}-{index}')
                damage(world)
                if reseal:
                    world.seal()
                self.assert_code(code, world.build)


class EndToEndTests(AdapterCase):
    def cli(self, path, *argv) -> subprocess.CompletedProcess:
        return subprocess.run([sys.executable, str(path), *map(str, argv)], capture_output=True, check=False)

    def files(self, world) -> list:
        for work in world.selection['works']:
            world.write('keys/' + work['answerKeyFile'], world.keys[work['workId']])
        vault_path = world.root / 'vault.json'
        vault.init_vault(vault_path, world.vault_spec)
        vault.register_manifest(vault_path, world.manifest, world.registry)
        return ['--split', world.write('split.json', world.registry),
                '--manifest', world.write('manifest.json', world.manifest)]

    def grade_files(self, world) -> list:
        return [item for arm in MODELS for item in (
            f'--{arm}-grades', world.write(f'{arm}-grades.json', list(world.grades[arm].values())))]

    def decide(self, world, grade_args) -> tuple[dict, dict]:
        """Run both command lines and return the public decision and the operator audit."""
        shared, out, binding = self.files(world), world.root / 'sealed.json', world.root / 'binding.json'
        built = self.cli(
            ADAPTER_CLI, 'build-sealed-results', *shared,
            '--run-selection', world.write('selection.json', world.selection), '--answer-keys', world.root / 'keys',
            *grade_args, '--challenger-leak-manifest', world.leaks['challenger'],
            '--champion-leak-manifest', world.leaks['champion'], '--out-sealed', out, '--out-binding', binding)
        self.assertEqual((built.returncode, built.stderr), (0, b''))
        if os.name == 'posix':
            self.assertEqual(stat.S_IMODE(out.stat().st_mode), 0o600)
        bound = json.loads(binding.read_text(encoding='utf-8'))
        self.assertEqual(bound['sealedResultsHash'], hashlib.sha256(out.read_bytes()).hexdigest())
        self.assertEqual(bound['selectionHash'], world.manifest['selectionHash'])
        audit = world.root / 'audit.jsonl'
        judged = self.cli(VAULT_CLI, 'evaluate-challenge', '--vault', world.root / 'vault.json', *shared,
                          '--binding', binding, '--sealed-results', out, '--audit-out', audit)
        self.assertEqual((judged.returncode, judged.stderr), (0, b''))
        public = json.loads(judged.stdout)
        self.assertEqual(set(public), {'schema', 'epochId', 'challengeId', 'decision'})
        return public, json.loads(audit.read_text(encoding='utf-8'))

    def assert_promoted(self, world, decision):
        public, audit = decision
        self.assertEqual({name: gate['reason'] for name, gate in audit['gates'].items()}, dict.fromkeys(('G1', 'G2', 'G3')))
        self.assertEqual(public['decision'], 'PROMOTE')
        self.assertIn('increase', audit['gates']['G3']['tests']['leakEquivalence']['tests'])
        sealed = json.loads((world.root / 'sealed.json').read_text(encoding='utf-8'))
        natural = sealed['natural']['components'][0]
        self.assertEqual((natural['challenger'], natural['provenance']), ({'naturalPartial': 1.0}, 'external_correction'))
        silent = next(row for row in sealed['synthetic']['components'] if row['workId'] == 's000')['champion']
        self.assertEqual(silent, {'strictRecall': 0.0, 'precision': None, 'findingCount': 0, 'excludedCount': 0})

    def assert_not_shown(self, decision):
        public, audit = decision
        self.assertEqual((public['decision'], audit['gates']['G1']['reason']), ('NOT', 'not_shown:strictRecall'))
        self.assertTrue(audit['budgetSpent'] and audit['gates']['G2']['passed'] and audit['gates']['G3']['passed'])

    def test_json_grades_reach_both_decisions(self):
        better = World(self.root / 'better', FULL)
        self.assert_promoted(better, self.decide(better, self.grade_files(better)))
        same = World(self.root / 'same', FULL, gain=False)
        self.assert_not_shown(self.decide(same, self.grade_files(same)))

    def test_archived_grades_with_receipts_reach_both_decisions(self):
        for name, gain in (('better', True), ('same', False)):
            world = World(self.root / name, FULL, gain=gain)
            store, receipts = world.fill_archive(world.root / 'state')
            grades = ['--state-dir', store.state_dir, '--grade-receipts', world.write('receipts.json', receipts)]
            decision = self.decide(world, grades)
            self.assert_promoted(world, decision) if gain else self.assert_not_shown(decision)

    def test_a_refused_input_exits_2_and_writes_nothing(self):
        world = World(self.root / 'world')
        world.grades['champion']['s000']['model'] = 'other'
        shared, out = self.files(world), world.root / 'sealed.json'
        argv = ['build-sealed-results', *shared, '--run-selection', world.write('selection.json', world.selection),
                '--answer-keys', world.write('bundle.json', world.keys), '--out-sealed', out,
                '--out-binding', world.root / 'binding.json', '--challenger-leak-manifest', world.leaks['challenger'],
                '--champion-leak-manifest', world.leaks['champion']]
        for grades, code in ((self.grade_files(world), 'unverified_grade_provenance'), ([], 'grade_source_invalid'),
                             ([*self.grade_files(world), '--state-dir', world.root], 'grade_source_invalid')):
            process = self.cli(ADAPTER_CLI, *argv, *grades)
            self.assertEqual((process.returncode, process.stdout), (2, b''))
            self.assertIn(code, process.stderr.decode())
        self.assertFalse(out.exists() or (world.root / 'binding.json').exists())


class ReceiptTests(AdapterCase):
    def setUp(self):
        super().setUp()
        self.world = World(self.root / 'world')
        self.store, self.receipts = self.world.fill_archive(self.root / 'state')

    def build(self, receipts=None):
        grades = adapter.load_archive_grades(self.store.state_dir, receipts or self.receipts, self.world.selection)
        return self.world.build(grades=grades)

    def test_archive_and_json_grades_give_the_same_sealed_results(self):
        self.assertEqual(self.build(), self.world.build())
        control = next(item for item in self.receipts if item['jobId'] == 'old-c000')
        self.assertNotIn('keyVersion', control)
        self.assertEqual(set(self.receipts[0]), {'jobId', 'fileHash', 'answerKeyHash', 'gradedAt', 'model', 'judgeModel',
                                                 'rubricHash', 'keyVersion', 'storedMetricsHash'})

    def test_a_grade_the_store_did_not_keep_gets_no_receipt(self):
        other = copy.deepcopy(self.world.keys['s001'])
        other['defects'][1]['defectId'] = 'S9'  # another two-defect key under the same keyVersion
        self.assert_code('grade_not_persisted', self.world.receipt, self.store, 'new-s001', 's001', other)
        # The same key gives the same metrics, but this grading was still not the one that was stored.
        self.assert_code('grade_not_persisted', self.world.receipt, self.store, 'new-s001', 's001')
        self.build()
        self.world.keys['s001'] = other
        self.world.seal()
        self.assert_code('unverified_grade_provenance', self.build)

    def test_a_store_that_saved_other_metrics_gets_no_receipt(self):
        class Altering:
            db_path = self.store.db_path

            def __init__(self, store):
                self.get_grade_source = store.get_grade_source
                self.save = store.record_archive_grade

            def record_archive_grade(self, job_id, digest, metrics, **options):
                return self.save(job_id, digest, {**metrics, 'strictRecall': 1.0}, **options)

        self.assert_code('grade_not_persisted', self.world.receipt, Altering(self.store), 'old-s001', 's001',
                         allow_regrade=True)

    def test_regrading_invalidates_the_earlier_receipt(self):
        with self.store._write() as conn:
            conn.execute("UPDATE archive_runs SET graded_at='earlier' WHERE job_id='old-s001'")
        self.assert_code('unverified_grade_provenance', self.build)
        fresh = self.world.receipt(self.store, 'old-s001', 's001', allow_regrade=True)
        self.build([fresh if item['jobId'] == 'old-s001' else item for item in self.receipts])
        with self.store._write() as conn:
            conn.execute("UPDATE archive_runs SET grade_json=json_set(grade_json, '$.strictRecall', 1) "
                         "WHERE job_id='old-s001'")
        self.assert_code('unverified_grade_provenance', self.build)

    def test_missing_repeated_or_edited_receipts_are_refused(self):
        code = 'unverified_grade_provenance'
        self.assert_code(code, self.build, self.receipts[1:])
        self.assert_code(code, self.build, [*self.receipts, self.receipts[0]])
        for field in ('fileHash', 'answerKeyHash', 'gradedAt', 'model', 'judgeModel', 'rubricHash', 'keyVersion',
                      'storedMetricsHash'):
            with self.subTest(field=field):
                self.assert_code(code, self.build, [{**self.receipts[0], field: 'other'}, *self.receipts[1:]])

    def test_one_job_cannot_serve_both_arms(self):
        self.world.selection['works'][0]['championJobId'] = 'new-s000'
        self.assert_code('selection_job_invalid', self.build)


class SelectionTests(AdapterCase):
    def test_everything_must_match_the_registered_selection(self):
        def edited_selection(world):
            world.selection['works'].pop()

        def swapped_key(world):  # keyVersion stays v1
            world.keys['s000']['defects'].pop()

        def model_swap(world):
            world.grades['challenger']['n000']['model'] = MODELS['champion']

        def stated_judge(world):
            world.grades['champion']['s000']['metrics']['judgeModel'] = 'other-judge'

        def dropped_in_both_arms(world):
            for arm in MODELS:
                del world.grades[arm]['s001']

        def other_file(world):
            world.grades['champion']['s000']['fileHash'] = file_hash('s001')

        def contradiction(world):
            world.grades['champion']['s000']['metrics']['contradiction'] = True

        def incomplete(world):
            world.grades['champion']['s000']['metrics']['incomplete'] = True

        def undefined_precision(world):
            world.grades['champion']['s001']['metrics']['effectivePrecision'] = None

        def absent_precision(world):
            del world.grades['champion']['s000']['metrics']['effectivePrecision']

        def no_metrics(world):
            world.grades['champion']['s000']['metrics'] = None

        def undefined_recall(kind):
            return lambda world: world.grades['champion'][kind + '000']['metrics'].update(
                strictRecall=None, effectivePrecision=1.0)

        def lost_key(world):
            world.keys['c000'] = None

        def twin_grade(world):
            world.grades['champion']['n000']['provenance'] = [{'source': {'keyKind': 'reconstructed_twin'}}]

        self.assert_cases((
            ('selection_hash_mismatch', edited_selection), ('answer_key_hash_mismatch', swapped_key),
            ('unverified_grade_provenance', model_swap), ('unverified_grade_provenance', stated_judge),
            ('unverified_grade_provenance', other_file), ('grade_works_mismatch', dropped_in_both_arms),
            ('grade_unusable', contradiction), ('grade_unusable', incomplete),
            ('incomplete_synthetic', undefined_precision), ('incomplete_synthetic', absent_precision),
            (vault.TWIN_REFUSAL, twin_grade), ('unverified_grade_provenance', no_metrics),
            ('metric_invalid', undefined_recall('s')), ('metric_invalid', undefined_recall('n')),
            ('answer_key_missing', lost_key),
        ))

    def test_a_consistently_registered_but_wrong_selection_is_refused(self):
        def missing_work(world):
            world.selection['works'].pop(0)

        def unknown_work(world):
            world.selection['works'][0]['workId'] = 's999'
            world.keys['s999'] = world.keys['s000']

        def other_file(world):
            world.selection['works'][0]['fileHash'] = file_hash('s001')

        def dev_work(world):
            world.registry = vault.assign_splits([
                {**work, 'split': 'dev'} if work['workId'] == 's000' else work for work in world.registry['works']])

        def stale(world):
            world.registry['works'][0]['lineageIds'] = ['l']
            world.registry['works'][1]['lineageIds'] = ['l']

        def unconfirmed(world):
            del world.keys['n000']['humanConfirmed']  # as verify_candidates returns it

        def unconfirmed_defect(world):
            world.keys['n000']['defects'][0]['provenance'] = [{'humanConfirmed': False}]

        def twin_defect(world):
            world.keys['n000']['defects'][0]['provenance'] = {'source': 'reconstructed_twin'}

        def control_tier(world):
            world.keys['c000']['controlTier'] = 'real-original'

        def control_of_another_paper(world):
            world.keys['c000']['paper']['fileHash'] = file_hash('c001')

        def key_version(world):
            world.selection['expectedBinding']['syntheticKeyVersion'] = 'v2'

        def control_version(world):
            world.selection['expectedBinding']['controlKeyVersion'] = 'v1'

        def expected_judge(world):
            world.selection['expectedBinding']['judgeModel'] = 'other-judge'

        def challenge(world):
            world.selection['challengeId'] = 'ch-2'

        def unknown_tier(world):
            world.selection['works'][0]['tier'] = 'other'

        def no_rubric(world):
            world.selection['expectedBinding']['rubricHash'] = ''

        def other_schema(world):
            world.selection['schema'] = 'other'

        self.assert_cases((
            ('selection_invalid', unknown_tier), ('selection_invalid', no_rubric), ('selection_invalid', other_schema),
            ('tier_components_mismatch', missing_work), ('work_not_sealed', unknown_work), ('work_not_sealed', other_file),
            ('work_not_sealed', dev_work), ('split_registry_invalid', stale), ('natural_key_unconfirmed', unconfirmed),
            ('natural_key_unconfirmed', unconfirmed_defect), (vault.TWIN_REFUSAL, twin_defect),
            ('control_key_mismatch', control_tier), ('answer_key_work_mismatch', control_of_another_paper),
            ('key_version_mismatch', key_version), ('key_version_mismatch', control_version),
            ('unverified_grade_provenance', expected_judge), ('selection_identity_mismatch', challenge),
        ), reseal=True)

    def test_marks_nested_in_a_natural_defect_are_refused_by_keys_and_grades(self):
        world = World(self.root)
        works = {work['workId']: work for work in world.selection['works']}
        registered = {work['workId']: work for work in world.registry['works']}
        cases = (
            ({'basis': {'keyKind': 'reconstructed_twin'}}, vault.TWIN_REFUSAL),
            ({'nested': {'source': 'reconstructed_twin'}}, vault.TWIN_REFUSAL),
            ({'basis': {'provenance': 'reconstructed_twin'}}, vault.TWIN_REFUSAL),
            ({'basis': {'provenance': 'synthetic'}}, vault.SYNTHETIC_REFUSAL),
            ({'basis': {'humanConfirmed': False}}, 'natural_key_unconfirmed'),
            ({'basis': 'author_statement'}, None),
        )
        for provenance, code in cases:
            world.keys['n000']['defects'][0]['provenance'] = provenance
            world.seal()
            for arm in MODELS:
                world.grades[arm]['n000'] = world.grade(arm, 'n000')
            checks = ((adapter._check_keys, (world.keys, works, world.selection['expectedBinding'])),
                      (adapter._graded_rows, (world.selection, works, registered, world.keys, world.grades, True)),
                      (world.build, ()))
            for check, args in checks:
                with self.subTest(provenance=provenance, check=check.__name__):
                    self.assert_code(code, check, *args) if code else check(*args)

    def test_hashes_of_the_manifest_and_binding_are_compared(self):
        world = World(self.root)
        self.assert_code('split_hash_mismatch', world.build, manifest={**world.manifest, 'splitHash': 'old'})
        self.assert_code('answer_key_hash_mismatch', world.build, manifest={**world.manifest, 'naturalKeyHash': 'old'})
        unregistered = {key: value for key, value in world.manifest.items() if key != 'selectionHash'}
        self.assert_code('selection_hash_mismatch', world.build, manifest=unregistered)

    def test_control_grades_must_come_from_the_same_tier(self):
        for change, code in (({'controlTier': 'real-original'}, 'control_grade_mismatch'),
                             ({'cleanControl': False}, 'control_grade_mismatch'), ({'cleanFlagCount': True}, 'metric_invalid')):
            world = World(self.root / next(iter(change)))
            world.grades['champion']['c000']['metrics'].update(change)
            self.assert_code(code, world.build)

    def test_precision_is_left_out_without_a_guard(self):
        world = World(self.root)
        world.manifest['g1Spec'] = {}
        self.assertEqual(world.build()['synthetic']['components'][1]['champion'], {'strictRecall': 0.5})


class LeakTests(AdapterCase):
    def edit_arm(self, side, change, arm='challenger'):
        """Damage the first raw leak arm of that side."""
        def damage(world):
            world.edit(world.leaks[arm], lambda document: change(
                next(item for item in document['arms'] if item['arm'] == SIDES[side])))
        return damage

    def edit_run(self, name, **fields):
        return lambda world: world.edit(world.root / 'runs' / name, lambda run: run.update(fields))

    def test_a_run_used_twice_in_the_input_is_refused(self):
        first, other = 'runs/challenger-c000-pdf-0.json', 'runs/challenger-c000-source-0.json'

        def copied(target):
            return lambda world: shutil.copy(world.root / first, world.root / target)

        def reformatted(world):
            run = json.loads((world.root / first).read_text(encoding='utf-8'))
            (world.root / other).write_text(json.dumps(run, indent=4), encoding='utf-8')

        def link(world):
            (world.root / other).unlink()
            try:
                (world.root / other).symlink_to(world.root / first)
            except OSError:
                os.link(world.root / first, world.root / other)

        self.assert_cases([('duplicate_leak_run', damage) for damage in (
            self.edit_arm('pdf', lambda arm: arm.update(blueRuns=[first, first])),
            self.edit_arm('pdf', lambda arm: arm.update(blueRuns=[first, './runs/../' + first])),
            self.edit_arm('source', lambda arm: arm['blueRuns'].__setitem__(0, first)),
            copied('runs/challenger-c000-pdf-1.json'), copied(other), reformatted, link,
            self.edit_run('challenger-c000-source-0.json', runId=first),
            self.edit_arm('source', lambda arm: arm['blueRuns'].__setitem__(0, 'runs/champion-c000-pdf-0.json'), 'champion'),
        )])
        world = World(self.root / 'request')
        for name in ('challenger-c000-pdf-0.json', 'challenger-c000-source-1.json'):
            self.edit_run(name, requestId='req-1')(world)
        self.assert_code('duplicate_leak_run', world.build)

    def test_a_run_planned_twice_is_refused(self):
        def plan(field, change):
            return lambda world: change(world.selection['leakPairs'][0][field])

        def within(runs):
            runs['pdf'][1] = runs['pdf'][0]

        def across(runs):
            runs['source'][0] = './' + runs['pdf'][0]

        self.assert_cases([('duplicate_leak_run', plan(field, change)) for change in (within, across)
                           for field in ('expectedChallengerRuns', 'expectedChampionRuns')], reseal=True)

        def unscored_champion(world):
            world.manifest['leakSpec']['deltaLeakInc'] = None
            across(world.selection['leakPairs'][0]['expectedChampionRuns'])
            world.leaks['champion'] = None

        self.assert_cases([('duplicate_leak_run', unscored_champion)], reseal=True)

    def test_raw_marks_are_read_before_the_rows_are_extracted(self):
        def whole_document(world):
            world.edit(world.leaks['champion'], lambda document: document.update(firewallViolation=True))

        self.assert_cases((
            ('firewall_violation', whole_document),
            ('firewall_violation', self.edit_arm('source', lambda arm: arm.update(firewallViolation=True))),
            ('firewall_violation', self.edit_run('challenger-c001-pdf-1.json', firewallViolation=True)),
            ('leak_arm_model_mismatch', self.edit_run('champion-c001-pdf-1.json', model=MODELS['challenger'])),
            ('leak_arm_model_mismatch', self.edit_run('challenger-c001-source-0.json', model=None)),
            ('leak_work_mismatch', self.edit_arm('pdf', lambda arm: arm.update(workId='c001'))),
            ('leak_work_mismatch', lambda world: world.edit(world.leaks['challenger'], lambda document: [
                arm.update(componentId='cmp-other') for arm in document['arms']])),
        ))

    def test_missing_pairs_runs_and_defects_are_refused(self):
        def missing_pair(world):
            world.edit(world.leaks['challenger'], lambda document: document.update(arms=document['arms'][2:]))

        def missing_defect(world):
            world.edit(world.root / 'gold.json', lambda gold: gold['defects'].pop())

        def missing_run(world):
            world.edit(world.leaks['challenger'], lambda document: [arm['blueRuns'].pop() for arm in document['arms']])

        def missing_champion(world):
            world.leaks['champion'] = None

        def reordered(arm):
            arm['blueRuns'].reverse()

        self.assert_cases((
            ('leak_pairs_mismatch', missing_pair), ('leak_trials_mismatch', missing_defect),
            ('leak_runs_mismatch', missing_run), ('leak_runs_mismatch', self.edit_arm('pdf', reordered)),
            ('champion_leak_manifest_required', missing_champion),
        ))

        def fewer_planned(world):
            world.selection['leakPairs'][0]['expectedRunsPerPair'] = 1

        def dropped_component(world):
            world.selection['leakPairs'].pop()
            for path in world.leaks.values():
                world.edit(path, lambda document: document.update(arms=document['arms'][:2]))

        self.assert_cases((('leak_plan_invalid', fewer_planned), ('leak_components_mismatch', dropped_component)), reseal=True)

    def test_unpaired_union_and_mixed_observations_are_refused(self):
        def one_sided_gold(world):
            gold = json.loads((world.root / 'gold.json').read_text(encoding='utf-8'))
            world.write('short.json', {**gold, 'defects': gold['defects'][:1]})
            self.edit_arm('source', lambda arm: arm.update(gold='short.json'))(world)

        self.assert_cases((
            ('leak_observation_invalid', one_sided_gold),
            ('leak_observation_invalid', self.edit_run('challenger-c000-pdf-0.json', agentId='someone-else')),
        ))
        world = World(self.root / 'rows')
        rows = adapter.leak.extract_aligned_observations(
            json.loads(world.leaks['challenger'].read_text(encoding='utf-8')), world.root)
        self.assertTrue(all(map(adapter._is_aligned, rows)))
        for change in ({'pairingMode': 'unpaired'}, {'pairingMode': 'union-per-defect'}, {'method': 'mixed'}, {'method': None},
                       {'pdfHit': True}, {'sourceHit': None}, {'sourceHit': 2}, {'runIndex': '0'}, {'runIndex': True}):
            self.assertFalse(adapter._is_aligned({**rows[0], **change}), change)

    def test_both_arms_use_one_scoring_method(self):
        world = World(self.root)
        extract = adapter.leak.extract_aligned_observations

        def relabelled(document, root):
            rows = extract(document, root)
            champion = 'champion' in document['arms'][0]['blueRuns'][0]
            return [{**row, 'method': 'run-id-lists'} for row in rows] if champion else rows

        with mock.patch.object(adapter.leak, 'extract_aligned_observations', relabelled):
            self.assert_code('leak_method_mixed', world.build)
        with mock.patch.object(adapter.leak, 'extract_aligned_observations', lambda *args: extract(*args) * 2):
            self.assert_code('leak_trials_mismatch', world.build)

    def test_hits_of_both_arms_are_joined_on_the_same_trial(self):
        world = World(self.root)
        self.edit_run('champion-c000-source-1.json', findings=[])(world)
        rows = world.build()['leakObservations']
        self.assertEqual(len(rows), 8)
        self.assertEqual([(row['pairId'], row['defectId'], row['runIndex']) for row in rows
                          if row['championPdfHit'] != row['championSourceHit']], [('pair-c000', 'd1', 1)])
        self.assertTrue(all(row['pdfHit'] == row['sourceHit'] == int(row['defectId'] == 'd1') for row in rows))
        self.assertEqual({row['componentId'] for row in rows}, {world.component['c000'], world.component['c001']})


def judged_paper(name: str, verdicts: str, **fields) -> dict:
    """One paper; d, p and m stand for detected, partial and missed."""
    verdict = {'d': 'detected', 'p': 'partial', 'm': 'missed'}
    return {
        'paperId': name,
        'defects': [{'id': f'E{index}', 'family': 'D1', 'surface': 'table', 'level': 'L2'} for index in range(len(verdicts))],
        'items': [{'defectId': f'E{index}', 'verdict': verdict[mark], 'matchedFindingIds': [] if mark == 'm' else ['f1']}
                  for index, mark in enumerate(verdicts)], **fields}


class CalibrationRowTests(AdapterCase):
    def run_cli(self, *argv) -> tuple[int, str]:
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = adapter.main(['build-calibration-rows', *map(str, argv)])
        return code, err.getvalue()

    def write(self, name, document) -> Path:
        path = self.root / name
        path.write_text(json.dumps(document), encoding='utf-8')
        return path

    def test_rows_feed_the_calibration_gap(self):
        natural = self.write('natural.json', [judged_paper('n1', 'dp'), judged_paper('n2', 'dmm')])
        synthetic = self.write('synthetic.json', [judged_paper('s1', 'ddm'), judged_paper('s2', 'dm')])
        outs = self.root / 'n.json', self.root / 's.json'
        self.assertEqual(self.run_cli('--natural-in', natural, '--synthetic-in', synthetic,
                                      '--natural-out', outs[0], '--synthetic-out', outs[1]), (0, ''))
        rows = [json.loads(path.read_text(encoding='utf-8')) for path in outs]
        self.assertEqual(rows[0][1], {'paperId': 'n1', 'defectId': 'E1', 'findingType': 'D1', 'surface': 'table',
                                      'difficulty': 'L2', 'detected': 0})
        report = calibration_gap.estimate_calibration_gap(*rows, resamples=20)
        self.assertEqual((report['nNat'], report['nSyn'], report['rHatNat']), (5, 5, 2 / 5))
        self.assertEqual(report['unknownCount'], {'natural': 0, 'synthetic': 0})
        self.assertEqual(report['excludedUnknownMass'], {'natural': 0.0, 'synthetic': 0.0})
        single = self.root / 'single.json'
        self.assertEqual(self.run_cli('--in', natural, '--out', single)[0], 0)
        self.assertEqual(json.loads(single.read_text(encoding='utf-8')), rows[0])

    def test_matched_finding_ids_must_support_the_verdict(self):
        code = 'grading_contradiction'
        for mark in 'dp':
            for matched in (None, [], 'f1', [1], ['f1', None], [' '], {'f1': 1}):
                paper = judged_paper('p', mark)
                paper['items'][0]['matchedFindingIds'] = matched
                with self.subTest(mark=mark, matched=matched):
                    self.assert_code(code, adapter.build_calibration_rows, [paper])
            paper = judged_paper('p', mark)
            del paper['items'][0]['matchedFindingIds']
            self.assert_code(code, adapter.build_calibration_rows, [paper])
        for matched in (['f1'], 'f1', '', 0, {}):
            paper = judged_paper('p', 'm')
            paper['items'][0]['matchedFindingIds'] = matched
            self.assert_code(code, adapter.build_calibration_rows, [paper])
        for change in ({'matchedFindingIds': None}, {}):
            paper = judged_paper('p', 'm')
            del paper['items'][0]['matchedFindingIds']
            paper['items'][0].update(change)
            self.assertEqual(adapter.build_calibration_rows([paper])[0]['detected'], 0)

    def test_unusable_gradings_and_defect_sets_are_refused(self):
        good = judged_paper('p', 'dm')
        items, defects = good['items'], good['defects']
        cases = (
            ({'incomplete': True}, 'grading_incomplete'), ({'contradiction': True}, 'grading_contradiction'),
            ({'items': [{**items[0], 'invalidMatch': True}, items[1]]}, 'grading_contradiction'),
            ({'items': [{**items[0], 'verdict': 'uncertain'}, items[1]]}, 'verdict_invalid'),
            ({'items': items[:1]}, 'defect_set_mismatch'), ({'defects': defects[:1]}, 'defect_set_mismatch'),
            ({'items': [*items, items[0]]}, 'defect_id_invalid'), ({'defects': [defects[0]] * 2}, 'defect_id_invalid'),
            ({'items': [{'verdict': 'missed'}]}, 'defect_id_invalid'), ({'items': []}, 'calibration_input_invalid'),
            ({'paperId': ' '}, 'paper_id_missing'),
        )
        for change, code in cases:
            with self.subTest(code=code, change=change):
                self.assert_code(code, adapter.build_calibration_rows, [{**good, **change}])

    def test_a_refused_file_leaves_no_output(self):
        good, bad = self.write('good.json', [judged_paper('p', 'd')]), self.write('bad.json', [judged_paper('p', 'd', incomplete=True)])
        outs = self.root / 'n.json', self.root / 's.json'
        code, err = self.run_cli('--natural-in', good, '--synthetic-in', bad, '--natural-out', outs[0], '--synthetic-out', outs[1])
        self.assertEqual((code, any(path.exists() for path in outs)), (2, False))
        self.assertIn('grading_incomplete', err)
        for argv in ((), ('--in', good), ('--natural-in', good, '--synthetic-out', outs[1])):
            self.assertEqual(self.run_cli(*argv)[0], 2)


class ComplexityTests(unittest.TestCase):
    def test_functions_stay_within_ccn_15(self):
        for path in (ADAPTER_CLI, Path(__file__)):
            process = subprocess.run([sys.executable, str(PY_CCN_PATH)], capture_output=True, check=True,
                                     input=path.read_bytes())
            self.assertEqual([item['id'] for item in json.loads(process.stdout) if item['ccn'] > 15], [])


if __name__ == '__main__':
    unittest.main()
