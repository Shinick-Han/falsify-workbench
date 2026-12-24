"""Operator-only adapter from graded runs to the sealed inputs of promotion_vault.py.

    build-sealed-results    verified grades and leak runs -> sealed results file and its public binding
    build-calibration-rows  judged defects -> observations for calibration_gap.py

Everything here stays inside the operator's sealed boundary, including stderr and exit code 2. The challenger
sees only the one-bit stdout of ``promotion_vault.py evaluate-challenge``.

The run selection (falsify.sealed-selection.v1) is written before any run; the manifest registers its hash:
    {schema, epochId, challengeId,
     expectedBinding: {championModel, challengerModel, judgeModel, rubricHash, syntheticKeyHash, naturalKeyHash,
                       syntheticKeyVersion, naturalKeyVersion[, controlKeyVersion]},
     works: [{workId, fileHash, tier, answerKeyFile[, championJobId, challengerJobId]}],
     leakPairs: [{pairId, workId, fileHash, expectedDefectIds, expectedRunsPerPair,
                  expectedChallengerRuns: {pdf: [path], source: [path]}[, expectedChampionRuns: {...}]}]}

``--answer-keys`` is a directory holding each ``answerKeyFile``, or one JSON object {workId: answer key}.
A grades file is a JSON array of {workId, fileHash, model, judgeModel, rubricHash, answerKeyHash[, keyVersion],
metrics}, where ``metrics`` is the stored result of ``grade_service.compute_run_metrics``. A receipts file is a
JSON array of ``grade_and_record_receipt`` results.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import posixpath
import sqlite3
import sys
import tempfile
from contextlib import closing
from pathlib import Path

_EVAL_DIR = Path(__file__).resolve().parent
for _path in (_EVAL_DIR, _EVAL_DIR.parents[1] / 'app' / 'local'):
    if str(_path) not in sys.path:
        sys.path.insert(0, str(_path))

import leak_dependence as leak  # noqa: E402
import promotion_vault as vault  # noqa: E402
from calibration_gap import _first, _load_rows  # noqa: E402
from promotion_vault import _is_text, canonical_hash  # noqa: E402

__all__ = ['AdapterError', 'build_calibration_rows', 'build_sealed_bundle', 'grade_and_record_receipt',
           'load_answer_keys', 'load_archive_grades', 'write_bundle']

SELECTION_SCHEMA = 'falsify.sealed-selection.v1'
ARMS = ('champion', 'challenger')
CONTROL_TIERS = {'syntheticClean': 'synthetic-clean', 'realOriginal': 'real-original'}
KEY_VERSIONS = {'synthetic': 'syntheticKeyVersion', 'natural': 'naturalKeyVersion',
                **dict.fromkeys(CONTROL_TIERS, 'controlKeyVersion')}
LEAK_SIDES = {leak.ARM_PDF: 'pdf', leak.ARM_SOURCE: 'source'}
_KEY_HASHES = ('syntheticKeyHash', 'naturalKeyHash')
_BINDING_FIELDS = ('championModel', 'challengerModel', 'judgeModel', 'rubricHash', *_KEY_HASHES,
                   'syntheticKeyVersion', 'naturalKeyVersion')
UNVERIFIED = 'unverified_grade_provenance'


class AdapterError(vault.VaultError):
    """A refused operator input; the message is the reason code."""


def _require(condition, code: str) -> None:
    if not condition:
        raise AdapterError(code)


def _index(rows, key: str, code: str) -> dict:
    """{row[key]: row} for a list of objects that each state their own text id."""
    _require(isinstance(rows, list) and all(isinstance(row, dict) and _is_text(row.get(key)) for row in rows), code)
    indexed = {row[key]: row for row in rows}
    _require(len(indexed) == len(rows), code)
    return indexed


def _texts(value, code: str) -> list[str]:
    _require(isinstance(value, list) and value and all(map(_is_text, value)), code)
    return value


# --- grade receipts -----------------------------------------------------------

class _ObservingStore:
    """A store that remembers the metrics handed to ``record_archive_grade`` and whether they were saved."""

    def __init__(self, store):
        self._store = store
        self.attempted_metrics = self.recorded_ok = None

    def __getattr__(self, name):
        return getattr(self._store, name)

    def record_archive_grade(self, job_id, file_hash, grade_metrics, *, allow_regrade=False):
        self.attempted_metrics = grade_metrics
        self.recorded_ok = self._store.record_archive_grade(job_id, file_hash, grade_metrics, allow_regrade=allow_regrade)
        return self.recorded_ok


def _open_archive(db_path):
    return closing(sqlite3.connect(Path(db_path).resolve().as_uri() + '?mode=ro', uri=True))


def _archived_grade(conn, job_id) -> dict | None:
    row = conn.execute('SELECT paper_hash, model, graded_at, grade_json FROM archive_runs '
                       'WHERE job_id=? AND grade_json IS NOT NULL', (job_id,)).fetchone()
    return row and {'fileHash': row[0], 'model': row[1], 'gradedAt': row[2], 'metrics': json.loads(row[3])}


def grade_and_record_receipt(store, answer_key: dict, *, job_id: str, file_hash: str, **options) -> dict:
    """Grade an archived job and return a receipt for the grade that is now stored.

    ``options`` go to ``grade_service.grade_archived_job``, which does not say whether the store kept the grade.
    """
    from hosted_runtime.grade_service import grade_archived_job
    observed = _ObservingStore(store)
    grade_archived_job(observed, answer_key, job_id=job_id, file_hash=file_hash, **options)
    _require(observed.recorded_ok is True, 'grade_not_persisted')
    with _open_archive(store.db_path) as conn:
        stored = _archived_grade(conn, job_id)
    _require(stored and canonical_hash(observed.attempted_metrics) == canonical_hash(stored['metrics']),
             'grade_not_persisted')
    metrics = stored['metrics']
    return {
        'jobId': job_id, 'fileHash': file_hash, 'answerKeyHash': canonical_hash(answer_key),
        'gradedAt': stored['gradedAt'], 'model': stored['model'],
        **{key: metrics[key] for key in ('judgeModel', 'rubricHash', 'keyVersion') if key in metrics},
        'storedMetricsHash': canonical_hash(metrics),
    }


def _receipted_grade(conn, receipts: dict, job_id) -> dict:
    receipt, stored = receipts.get(job_id), _archived_grade(conn, job_id)
    _require(receipt and stored, UNVERIFIED)
    _require(receipt.get('storedMetricsHash') == canonical_hash(stored['metrics']), UNVERIFIED)
    _require(all(receipt.get(key) == stored[key] for key in ('fileHash', 'model', 'gradedAt')), UNVERIFIED)
    return {**receipt, 'metrics': stored['metrics']}


def load_archive_grades(state_dir, receipts: list, selection: dict) -> dict:
    """{arm: {workId: grade}} of the selected jobs, read without write access and matched to their receipts."""
    receipts, works = _index(receipts, 'jobId', UNVERIFIED), selection['works']
    jobs = [work.get(arm + 'JobId') for work in works for arm in ARMS]
    _require(all(map(_is_text, jobs)) and len(set(jobs)) == len(jobs), 'selection_job_invalid')
    with _open_archive(Path(state_dir) / 'state.sqlite3') as conn:
        return {arm: {work['workId']: _receipted_grade(conn, receipts, work[arm + 'JobId']) for work in works}
                for arm in ARMS}


# --- selection and answer keys ------------------------------------------------

def _check_selection(selection: dict, manifest: dict, registry: dict) -> None:
    vault._validate_manifest(manifest)
    bound = selection.get('expectedBinding') or {}
    _require(selection.get('schema') == SELECTION_SCHEMA and all(_is_text(bound.get(key)) for key in _BINDING_FIELDS),
             'selection_invalid')
    _require(manifest.get('selectionHash') == canonical_hash(selection), 'selection_hash_mismatch')
    _require(all(selection.get(key) == manifest[key] for key in ('epochId', 'challengeId')), 'selection_identity_mismatch')
    _require(all(bound[key] == manifest[key] for key in _KEY_HASHES), 'answer_key_hash_mismatch')
    _require(canonical_hash(registry) == manifest['splitHash'], 'split_hash_mismatch')
    _require(vault.check_split_leak(registry)['ok'], 'split_registry_invalid')


def _registered_works(items, registry: dict) -> dict:
    """{workId: registry work}; every selected item must name one sealed work and its file."""
    known, found = {work['workId']: work for work in registry['works']}, {}
    for item in items:
        work = known.get(item.get('workId'))
        _require(work and _is_text(item.get('fileHash')) and work.get('fileHash') == item['fileHash']
                 and vault._is_sealed(work), 'work_not_sealed')
        found[work['workId']] = work
    return found


def _check_tiers(works: dict, registered: dict, manifest: dict) -> None:
    control = manifest['controlSpec']
    expected = {
        'synthetic': manifest['expectedSyntheticComponents'], 'natural': manifest['expectedNaturalComponents'],
        'syntheticClean': control['requiredSyntheticCleanComponents'],
        'realOriginal': control.get('requiredRealOriginalComponents') or [],
    }
    chosen = {tier: set() for tier in expected}
    for work_id, item in works.items():
        _require(item.get('tier') in expected, 'selection_invalid')
        chosen[item['tier']].add(registered[work_id]['componentId'])
    _require(all(chosen[tier] == set(expected[tier]) for tier in expected), 'tier_components_mismatch')


def load_answer_keys(path, selection: dict) -> dict:
    """{workId: answer key} from a directory of ``answerKeyFile`` names or one JSON object."""
    path, works = Path(path), selection['works']
    if path.is_dir():
        return {work['workId']: vault._read_object(leak._relative_file(path, work.get('answerKeyFile'))) for work in works}
    bundle = vault._read_object(path)
    return {work['workId']: bundle.get(work['workId']) for work in works}


def _check_key(key: dict, item: dict, bound: dict) -> None:
    tier, stated = item['tier'], (key.get('paper') or {}).get('fileHash')
    version = bound.get(KEY_VERSIONS[tier])
    _require(stated == item['fileHash'] or (not stated and tier not in CONTROL_TIERS), 'answer_key_work_mismatch')
    _require(version is None or key.get('keyVersion') == version, 'key_version_mismatch')
    if tier in CONTROL_TIERS:
        clean = key.get('cleanControl') is True and not key.get('defects')
        _require(clean and key.get('controlTier') == CONTROL_TIERS[tier], 'control_key_mismatch')
    elif tier == 'natural':
        refusal = vault._natural_key_refusal(key, key['defects'])
        _require(refusal is None, refusal)


def _check_keys(keys: dict, works: dict, bound: dict) -> None:
    _require(all(isinstance(keys.get(work_id), dict) for work_id in works), 'answer_key_missing')
    for tier in ('synthetic', 'natural'):
        bundle = {work_id: keys[work_id] for work_id, item in works.items() if item['tier'] == tier}
        _require(canonical_hash(bundle) == bound[tier + 'KeyHash'], 'answer_key_hash_mismatch')
    for work_id, item in works.items():
        _check_key(keys[work_id], item, bound)


# --- grades -------------------------------------------------------------------

def _check_grade(grade: dict, item: dict, key: dict, bound: dict, arm: str) -> dict:
    """The metrics of a grade made for this work, by this model, with this key and judge."""
    expected = {'fileHash': item['fileHash'], 'answerKeyHash': canonical_hash(key), 'model': bound[arm + 'Model'],
                'judgeModel': bound['judgeModel'], 'rubricHash': bound['rubricHash']}
    if bound.get(KEY_VERSIONS[item['tier']]) is not None:
        expected['keyVersion'] = bound[KEY_VERSIONS[item['tier']]]
    metrics = grade.get('metrics')
    _require(isinstance(metrics, dict), UNVERIFIED)
    _require(all(grade.get(name) == value == metrics.get(name, value) for name, value in expected.items()), UNVERIFIED)
    _require(metrics.get('incomplete') is False and metrics.get('contradiction') is False, 'grade_unusable')
    return metrics


def _synthetic_arm(metrics: dict, guarded: bool) -> dict:
    arm = {'strictRecall': metrics.get('strictRecall')}
    if guarded:
        names = {'precision': 'effectivePrecision', 'findingCount': 'findingCount', 'excludedCount': 'excludedCount'}
        arm.update({name: metrics[stored] for name, stored in names.items() if stored in metrics})
        _require(vault._is_rate(vault._macro_precision(arm)), 'metric_invalid')
    _require(vault._is_rate(arm['strictRecall']), 'metric_invalid')
    return arm


def _natural_arm(metrics: dict, grade: dict, key: dict) -> dict:
    refusal = vault._natural_key_refusal(key, [grade, metrics])
    _require(refusal is None, refusal)
    _require(vault._is_rate(metrics.get('strictRecall')), 'metric_invalid')
    return {'naturalPartial': metrics['strictRecall']}


def _control_arm(metrics: dict, grade: dict, tier: str) -> dict:
    flags = metrics.get('cleanFlagCount')
    stated = {source.get('controlTier', CONTROL_TIERS[tier]) for source in (grade, metrics)}
    _require(metrics.get('cleanControl') is True and stated == {CONTROL_TIERS[tier]}, 'control_grade_mismatch')
    _require(type(flags) is int and flags >= 0, 'metric_invalid')
    return {'cleanFlagCount': flags}


def _graded_rows(selection: dict, works: dict, registered: dict, keys: dict, grades: dict, guarded: bool) -> dict:
    """{tier: rows of both arms}; each arm must grade exactly the selected works."""
    _require(all(set(grades[arm]) == set(works) for arm in ARMS), 'grade_works_mismatch')
    sections = {tier: [] for tier in KEY_VERSIONS}
    for work_id, item in works.items():
        tier, key, row = item['tier'], keys[work_id], {'componentId': registered[work_id]['componentId'], 'workId': work_id}
        for arm in ARMS:
            grade = grades[arm][work_id]
            metrics = _check_grade(grade, item, key, selection['expectedBinding'], arm)
            if tier == 'synthetic':
                row[arm] = _synthetic_arm(metrics, guarded)
            elif tier == 'natural':
                row[arm] = _natural_arm(metrics, grade, key)
                row['provenance'] = registered[work_id]['provenance']
            else:
                row[arm] = _control_arm(metrics, grade, tier)
        sections[tier].append(row)
    return sections


# --- leak observations --------------------------------------------------------

def _normal_path(value: str) -> str:
    return posixpath.normpath(value.strip().replace('\\', '/'))


def _planned_runs(pair: dict, field: str) -> dict:
    """{arm: run paths} fixed before the runs; one run may not serve twice, within an arm or across both."""
    plan, size = pair.get(field) or {}, vault._count(pair.get('expectedRunsPerPair'), 1)
    runs = {arm: [_normal_path(path) for path in _texts(plan.get(side), 'leak_plan_invalid')]
            for arm, side in LEAK_SIDES.items()}
    _require(len({path for paths in runs.values() for path in paths}) == sum(map(len, runs.values())), 'duplicate_leak_run')
    _require(all(len(paths) == size for paths in runs.values()), 'leak_plan_invalid')
    return runs


def _has_violation(node) -> bool:
    if isinstance(node, dict):
        return node.get('firewallViolation') is True or any(map(_has_violation, node.values()))
    return isinstance(node, list) and any(map(_has_violation, node))


def _run_identities(path: Path, run: dict) -> list[tuple]:
    named = [(name, str(run[name]).strip()) for name in ('runId', 'requestId') if run.get(name) not in (None, '')]
    return [('path', str(path)), ('content', hashlib.sha256(path.read_bytes()).hexdigest()),
            ('document', canonical_hash(run)), *named]


def _load_leak_arms(document: dict, root: Path, model: str) -> dict:
    """{pairId: {arm: raw arm}} after every run file is shown to be clean, from the model, and used once per pair."""
    leak._parse_manifest(document)
    files = [[leak._relative_file(root, value) for value in arm['blueRuns']] for arm in document['arms']]
    runs = [[vault._read_object(path) for path in paths] for paths in files]
    _require(not _has_violation([document, runs]), 'firewall_violation')
    _require(all(run.get('model') == model for arm_runs in runs for run in arm_runs), 'leak_arm_model_mismatch')
    arms, seen = {}, {}
    for arm, paths, arm_runs in zip(document['arms'], files, runs):
        pair_id = arm['pairId'].strip()
        arms.setdefault(pair_id, {})[arm['arm']] = arm
        seen.setdefault(pair_id, []).extend(
            identity for path, run in zip(paths, arm_runs) for identity in _run_identities(path, run))
    _require(all(len(set(found)) == len(found) for found in seen.values()), 'duplicate_leak_run')
    return arms


def _check_leak_arms(arms: dict, pairs: dict, plans: dict, registered: dict) -> None:
    _require(set(arms) == set(pairs), 'leak_pairs_mismatch')
    for pair_id, pair in pairs.items():
        work = registered[pair['workId']]
        for arm, planned in plans[pair_id].items():
            raw = arms[pair_id].get(arm) or {}
            _require([_normal_path(path) for path in raw.get('blueRuns', ())] == planned, 'leak_runs_mismatch')
            _require(all((raw.get(key) or work[key]) == work[key] for key in ('workId', 'componentId')), 'leak_work_mismatch')


def _is_aligned(row: dict) -> bool:
    hits = all(type(row.get(key)) is int and row[key] in (0, 1) for key in ('pdfHit', 'sourceHit'))
    return (hits and row.get('pairingMode') == 'aligned-run' and type(row.get('runIndex')) is int
            and _is_text(row.get('method')) and row['method'] != 'mixed')


def _leak_observations(path, arm: str, selection: dict, pairs: dict, registered: dict) -> dict:
    """{(pairId, defectId, runIndex): row} of one leak manifest, exactly the planned trials, so both arms share keys."""
    field, model = f'expected{arm.capitalize()}Runs', selection['expectedBinding'][arm + 'Model']
    plans = {pair_id: _planned_runs(pair, field) for pair_id, pair in pairs.items()}
    document, root = vault._read_object(path), Path(path).resolve().parent
    _check_leak_arms(_load_leak_arms(document, root, model), pairs, plans, registered)
    rows = leak.extract_aligned_observations(document, root)
    _require(all(map(_is_aligned, rows)), 'leak_observation_invalid')
    observed = {(row['pairId'], row['defectId'], row['runIndex']): row for row in rows}
    planned = {(pair_id, defect_id, index) for pair_id, pair in pairs.items()
               for defect_id in _texts(pair.get('expectedDefectIds'), 'leak_plan_invalid')
               for index in range(pair['expectedRunsPerPair'])}
    _require(len(observed) == len(rows) and set(observed) == planned, 'leak_trials_mismatch')
    return observed


def _leak_rows(selection: dict, manifest: dict, registry: dict, leak_manifests: dict) -> list[dict]:
    """Observations for the vault, with the champion's hits joined when its manifest is given."""
    pairs, spec = _index(selection.get('leakPairs'), 'pairId', 'leak_plan_invalid'), manifest['leakSpec']
    registered = _registered_works(pairs.values(), registry)
    _require(spec.get('deltaLeakInc') is None or leak_manifests.get('champion'), 'champion_leak_manifest_required')
    for pair in pairs.values():  # a plan that reuses a champion run is refused even when that arm is not scored
        if pair.get('expectedChampionRuns') is not None:
            _planned_runs(pair, 'expectedChampionRuns')
    observed = {arm: _leak_observations(path, arm, selection, pairs, registered)
                for arm, path in leak_manifests.items() if path}
    challenger, champion = observed['challenger'], observed.get('champion', {})
    _require(len({row['method'] for rows in observed.values() for row in rows.values()}) == 1, 'leak_method_mixed')
    joined = [{
        **{key: row[key] for key in ('pairId', 'defectId', 'runIndex', 'pdfHit', 'sourceHit', 'method', 'pairingMode')},
        'componentId': registered[pairs[key[0]]['workId']]['componentId'],
        **({'championPdfHit': champion[key]['pdfHit'], 'championSourceHit': champion[key]['sourceHit']} if champion else {}),
    } for key, row in sorted(challenger.items())]
    _require({row['componentId'] for row in joined} == set(spec['expectedComponents']), 'leak_components_mismatch')
    return joined


# --- sealed bundle ------------------------------------------------------------

def build_sealed_bundle(*, selection: dict, manifest: dict, registry: dict, answer_keys: dict, grades: dict,
                        challenger_leak_manifest, champion_leak_manifest=None) -> dict:
    """Sealed results for ``evaluate-challenge``, or AdapterError/ValueError before any test is spent.

    ``answer_keys`` is {workId: key}, ``grades`` {arm: {workId: grade}}, and the leak manifests are file paths.
    """
    _check_selection(selection, manifest, registry)
    works = _index(selection.get('works'), 'workId', 'selection_invalid')
    registered = _registered_works(works.values(), registry)
    _check_tiers(works, registered, manifest)
    _check_keys(answer_keys, works, selection['expectedBinding'])
    guarded = manifest['g1Spec'].get('precisionGuardDelta') is not None
    rows = _graded_rows(selection, works, registered, answer_keys, grades, guarded)
    leaks = {'challenger': challenger_leak_manifest, 'champion': champion_leak_manifest}
    return {
        'synthetic': {'components': rows['synthetic']},
        'natural': {'keyKind': vault.NATURAL_KEY_KIND, 'humanConfirmed': True, 'components': rows['natural']},
        'controls': {tier: rows[tier] for tier in CONTROL_TIERS},
        'leakObservations': _leak_rows(selection, manifest, registry, leaks),
    }


def _write_private(path, document) -> str:
    """Replace the file in one step with mode 0600 and return the SHA-256 of the bytes on disk."""
    path = Path(path).resolve()
    descriptor, temporary = tempfile.mkstemp(dir=path.parent, prefix=path.name + '.')  # mkstemp creates 0600
    try:
        with os.fdopen(descriptor, 'w', encoding='utf-8', newline='\n') as handle:
            handle.write(json.dumps(document, ensure_ascii=False, indent=2, sort_keys=True, allow_nan=False) + '\n')
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
    except BaseException:
        os.unlink(temporary)
        raise
    return hashlib.sha256(path.read_bytes()).hexdigest()


def write_bundle(sealed: dict, manifest: dict, out_sealed, out_binding) -> dict:
    """Write the sealed results, then the binding that names their hash."""
    binding = {key: manifest[key] for key in (*vault._BOUND_FIELDS, 'selectionHash')}
    binding['sealedResultsHash'] = _write_private(out_sealed, sealed)
    _write_private(out_binding, binding)
    return binding


# --- calibration rows ---------------------------------------------------------

def _defects_by_id(rows) -> dict:
    _require(isinstance(rows, list) and rows and all(isinstance(row, dict) for row in rows), 'calibration_input_invalid')
    return _index([{**row, 'defectId': row.get('defectId') or row.get('id')} for row in rows], 'defectId', 'defect_id_invalid')


def _detected(item: dict) -> int:
    verdict, matched = item.get('verdict'), item.get('matchedFindingIds')
    _require(verdict in ('detected', 'partial', 'missed'), 'verdict_invalid')
    _require(not item.get('invalidMatch'), 'grading_contradiction')
    if verdict == 'missed':
        _require(matched is None or matched == [], 'grading_contradiction')
    else:
        _texts(matched, 'grading_contradiction')
    return int(verdict == 'detected')


def build_calibration_rows(papers: list[dict]) -> list[dict]:
    """One ``calibration_gap`` observation per defect.

    Each paper is {paperId|paperHash, defects: [answer-key defect], items: [judged item]}, with the grading's
    ``incomplete``, ``contradiction`` and ``invalidMatch`` flags kept where it set them.
    """
    rows = []
    for paper in papers:
        paper_id = _first(paper, 'paperId', 'paperHash')
        _require(paper_id, 'paper_id_missing')
        _require(not paper.get('incomplete'), 'grading_incomplete')
        _require(not paper.get('contradiction') and not paper.get('invalidMatch'), 'grading_contradiction')
        defects, items = _defects_by_id(paper.get('defects')), _defects_by_id(paper.get('items'))
        _require(set(defects) == set(items), 'defect_set_mismatch')
        rows.extend({
            'paperId': paper_id, 'defectId': defect_id, 'findingType': _first(defect, 'findingType', 'family'),
            'surface': _first(defect, 'surface'), 'difficulty': _first(defect, 'difficulty', 'level'),
            'detected': _detected(items[defect_id]),
        } for defect_id, defect in defects.items())
    return rows


# --- command line -------------------------------------------------------------

def _load_grades(args, selection: dict) -> dict:
    files, archive = (args.champion_grades, args.challenger_grades), (args.state_dir, args.grade_receipts)
    if all(files) and not any(archive):
        return {arm: _index(vault._read_json(path), 'workId', 'grade_rows_invalid') for arm, path in zip(ARMS, files)}
    _require(all(archive) and not any(files), 'grade_source_invalid')
    return load_archive_grades(args.state_dir, vault._read_json(args.grade_receipts), selection)


def _cmd_sealed(args) -> dict:
    selection, manifest = vault._read_object(args.run_selection), vault._read_object(args.manifest)
    sealed = build_sealed_bundle(
        selection=selection, manifest=manifest, registry=vault._read_object(args.split),
        answer_keys=load_answer_keys(args.answer_keys, selection), grades=_load_grades(args, selection),
        challenger_leak_manifest=args.challenger_leak_manifest, champion_leak_manifest=args.champion_leak_manifest)
    binding = write_bundle(sealed, manifest, args.out_sealed, args.out_binding)
    return {key: binding[key] for key in ('challengeId', 'sealedResultsHash')}


def _cmd_calibration(args) -> dict:
    pairs = {'natural': (args.natural_in, args.natural_out), 'synthetic': (args.synthetic_in, args.synthetic_out),
             'rows': (args.input, args.out)}
    chosen = {name: paths for name, paths in pairs.items() if any(paths)}
    _require(chosen and all(all(paths) for paths in chosen.values()), 'input_output_pair_required')
    built = {name: build_calibration_rows(_load_rows(source)) for name, (source, _) in chosen.items()}
    for name, rows in built.items():
        _write_private(chosen[name][1], rows)
    return {name: len(rows) for name, rows in built.items()}


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description='Operator-only adapter for sealed promotion inputs.')
    commands = parser.add_subparsers(dest='command', required=True)
    sealed = commands.add_parser('build-sealed-results', help='write sealed results and their public binding')
    sealed.set_defaults(handler=_cmd_sealed)
    for flag in ('--split', '--manifest', '--run-selection', '--answer-keys', '--challenger-leak-manifest',
                 '--out-sealed', '--out-binding'):
        sealed.add_argument(flag, type=Path, required=True)
    for flag in ('--champion-leak-manifest', '--champion-grades', '--challenger-grades', '--state-dir', '--grade-receipts'):
        sealed.add_argument(flag, type=Path)
    rows = commands.add_parser('build-calibration-rows', help='write calibration_gap.py observations')
    rows.set_defaults(handler=_cmd_calibration)
    rows.add_argument('--in', dest='input', type=Path, help='JSON array or JSONL of judged papers')
    for flag in ('--out', '--natural-in', '--natural-out', '--synthetic-in', '--synthetic-out'):
        rows.add_argument(flag, type=Path)
    return parser


def main(argv: list[str] | None = None) -> int:
    args = _build_parser().parse_args(argv)
    try:
        report = args.handler(args)
    except (AttributeError, KeyError, OSError, TypeError, ValueError, sqlite3.Error) as exc:
        sys.stderr.write(f'{args.command}: {exc!r}\n')
        return 2
    sys.stdout.write(json.dumps(report, sort_keys=True) + '\n')
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
