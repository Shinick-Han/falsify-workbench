"""Operator-side sealed promotion vault: split registry, three-gate 1-bit decision, betting monitor.

    split-assign       works JSON -> falsify.split-registry.v1 (connected components and dev/sealed splits)
    split-check        report quarantined, held or stale components of a registry
    init-vault         create a vault, or start a new synthetic epoch while keeping the natural lifetime counters
    register-manifest  fix a challenge manifest before any sealed result exists
    evaluate-challenge spend one test and print PROMOTE or NOT; reasons go only to --audit-out
    monitor-stream     append post-release observations to an anytime-valid betting monitor

Sealed results are one JSON object. Every row carries ``componentId`` and one object per arm:
    synthetic  {components: [{componentId, champion: {strictRecall[, precision, findingCount, excludedCount]},
                              challenger: {...}}]}
    natural    {keyKind, humanConfirmed, components: [{componentId, champion: {naturalPartial}, challenger: {...}}]}
    controls   {syntheticClean: [{componentId, champion: {cleanFlagCount}, challenger: {...}}], realOriginal: [...]}
    leakObservations  rows of ``leak_dependence.evaluate_leak_equivalence``
"""
from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import sys
from contextlib import contextmanager, suppress
from pathlib import Path

_EVAL_DIR = Path(__file__).resolve().parent
for _path in (_EVAL_DIR, _EVAL_DIR.parents[1] / 'app' / 'local'):
    if str(_path) not in sys.path:
        sys.path.insert(0, str(_path))

from leak_dependence import (  # noqa: E402
    MIN_EQUIV_PAIRS, bounded_mean_bound, bounded_mean_e_value, bounded_mean_test, evaluate_leak_equivalence,
)
from stat_exact_core import clopper_pearson_one_sided  # noqa: E402

__all__ = [
    'assign_splits', 'bounded_mean_bound', 'bounded_mean_e_value', 'canonical_hash', 'check_split_leak',
    'evaluate_sealed_challenge', 'init_vault', 'promotion_paths', 'register_manifest', 'update_betting_monitor',
]

SPLIT_SCHEMA = 'falsify.split-registry.v1'
VAULT_SCHEMA = 'falsify.promotion-vault.v1'
DECISION_SCHEMA = 'falsify.sealed-decision.v1'
STREAM_SCHEMA = 'falsify.betting-monitor.v1'
ALPHA, ALPHA_NAT = 0.025, 0.05
MAX_EPOCH_TESTS = 20
MIN_SYNTHETIC_GROUPS = 400
NATURAL_MARGIN = 0.08
PROVENANCES = frozenset({
    'external_correction', 'independent_review', 'self_discovered', 'synthetic', 'reconstructed_twin',
})
NATURAL_PROVENANCES = PROVENANCES - {'synthetic', 'reconstructed_twin'}
NATURAL_KEY_KIND = 'natural-partial'
_PROVENANCE_KEYS = ('provenance', 'provenances', 'source')
SPLITS = (None, 'dev', 'sealed', 'retired_to_dev')
TWIN_REFUSAL = 'reconstructed_twin_forbidden_in_sealed_natural'
SYNTHETIC_REFUSAL = 'synthetic_forbidden_in_sealed_natural'
_EDGE_FIELDS = ('fileHash', 'sourceHash', 'workFamily', 'lineageIds', 'authorOrcids', 'authorAliases')
_HASH_FIELDS = ('championHash', 'challengerHash', 'judgeHash', 'splitHash', 'syntheticKeyHash', 'naturalKeyHash')
_COMPONENT_FIELDS = ('expectedSyntheticComponents', 'expectedNaturalComponents')
_BOUND_FIELDS = ('epochId', 'challengeId', *_HASH_FIELDS, *_COMPONENT_FIELDS)


class VaultError(ValueError):
    """A refused operation; the message is the operator-facing reason code."""


def _require(condition, code: str) -> None:
    if not condition:
        raise VaultError(code)


def _first_refusal(checks):
    return next((reason for refused, reason in checks if refused), None)


def _is_number(value) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


def canonical_hash(document) -> str:
    """SHA-256 of the canonical JSON form, independent of key order and whitespace."""
    text = json.dumps(document, ensure_ascii=False, sort_keys=True, separators=(',', ':'), allow_nan=False)
    return hashlib.sha256(text.encode('utf-8')).hexdigest()


# --- files --------------------------------------------------------------------

def _read_json(path):
    try:
        return json.loads(Path(path).read_text(encoding='utf-8'))
    except (OSError, ValueError) as exc:
        raise VaultError('unreadable_input') from exc


def _read_object(path) -> dict:
    document = _read_json(path)
    _require(isinstance(document, dict), 'unreadable_input')
    return document


def _write_json(path, document) -> None:
    path = Path(path).resolve()
    temporary = path.with_name(path.name + '.tmp')
    with open(temporary, 'w', encoding='utf-8', newline='\n') as handle:
        handle.write(json.dumps(document, ensure_ascii=False, indent=2, sort_keys=True, allow_nan=False) + '\n')
        handle.flush()
        os.fsync(handle.fileno())
    os.replace(temporary, path)


@contextmanager
def _exclusive(path):
    """Hold ``<path>.lock``. Only the process that created the lock removes it."""
    path = Path(path).resolve()
    lock = path.with_name(path.name + '.lock')
    try:
        os.close(os.open(lock, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600))
    except FileExistsError as exc:
        raise VaultError('locked') from exc
    try:
        yield
    finally:
        os.unlink(lock)


# --- split registry -----------------------------------------------------------

def _edge_keys(work: dict):
    for field in _EDGE_FIELDS:
        value = work.get(field)
        for item in value if isinstance(value, list) else [value]:
            text = str(item or '').strip().casefold()
            if field == 'authorOrcids':
                text = text.rsplit('/', 1)[-1]  # the same ORCID is written bare or as a URL
            if text:
                yield field, text


def _connected(works: list[dict]) -> list[list[dict]]:
    parent = list(range(len(works)))

    def find(index):
        while parent[index] != index:
            parent[index] = parent[parent[index]]
            index = parent[index]
        return index

    owner = {}
    for index, work in enumerate(works):
        for key in _edge_keys(work):
            low, high = sorted((find(index), find(owner.setdefault(key, index))))
            parent[high] = low
    groups = {}
    for index, work in enumerate(works):
        groups.setdefault(find(index), []).append(work)
    return [groups[root] for root in sorted(groups)]


def _component_id(members: list[dict], used: set) -> tuple[str, list[str]]:
    """Keep an earlier id when a component grows; every other earlier id stays listed as prior."""
    prior = {work['componentId'] for work in members if work.get('componentId')}
    prior.update(*(work.get('priorComponentIds', ()) for work in members))
    fresh = 'cmp-' + canonical_hash([sorted(work['workId'] for work in members), sorted(prior)])[:16]
    component_id = min(prior - used, default=fresh)
    used.add(component_id)
    return component_id, sorted(prior - {component_id})


def _component(members: list[dict], used: set, sealed_fraction: float) -> dict:
    component_id, prior = _component_id(members, used)
    splits = {'dev' if work['split'] == 'retired_to_dev' else work['split'] for work in members if work.get('split')}
    held = any(work.get('ambiguousAuthors') for work in members)
    contaminated = len(splits) > 1
    split = None if contaminated else next(iter(splits), None)
    if not splits and not held:
        draw = int(hashlib.sha256(component_id.encode('utf-8')).hexdigest()[:12], 16) / 16 ** 12
        split = 'sealed' if draw < sealed_fraction else 'dev'
    return {
        'ambiguousAuthorHold': held,
        'componentId': component_id,
        'priorComponentIds': prior,
        'provenances': sorted({work['provenance'] for work in members}),
        'quarantined': contaminated,
        'split': split,
        'splitContamination': contaminated,
        'workIds': [work['workId'] for work in members],
    }


def _assigned_work(work: dict, component: dict) -> dict:
    shared = ('ambiguousAuthorHold', 'componentId', 'priorComponentIds', 'quarantined', 'splitContamination')
    frozen = component['ambiguousAuthorHold'] or component['quarantined']
    split = work.get('split') or (None if frozen else component['split'])
    return {**work, **{key: component[key] for key in shared}, 'split': split}


def assign_splits(works, *, sealed_fraction: float = 0.5) -> dict:
    """Group works into components and give each unassigned component one split.

    Re-running on a registry's works plus new ones keeps every earlier split and component id. A component
    with ambiguous authors is held, and one that spans two splits is quarantined, as a whole.
    """
    works = sorted(works, key=lambda work: work['workId'])
    _require(len({work['workId'] for work in works}) == len(works), 'duplicate_work_id')
    _require(all(work.get('provenance') in PROVENANCES for work in works), 'provenance_invalid')
    _require(all(work.get('split') in SPLITS for work in works), 'split_invalid')
    used = set()
    components, assigned = [], []
    for members in _connected(works):
        component = _component(members, used, sealed_fraction)
        components.append(component)
        assigned.extend(_assigned_work(work, component) for work in members)
    assigned.sort(key=lambda work: work['workId'])
    return {'components': components, 'schema': SPLIT_SCHEMA, 'works': assigned}


def check_split_leak(registry: dict) -> dict:
    """Recompute the components from the works, so an edit made without split-assign shows as stale."""
    fresh = assign_splits(registry['works'])
    quarantined = [item['componentId'] for item in fresh['components'] if item['quarantined']]
    held = [item['componentId'] for item in fresh['components'] if item['ambiguousAuthorHold']]
    stale = fresh != registry
    return {'held': held, 'ok': not (quarantined or held or stale), 'quarantined': quarantined, 'stale': stale}


# --- vault state --------------------------------------------------------------

def promotion_paths(k_life: int, r_max: int) -> int:
    """Number of adaptive histories with at most r_max promotions in k_life tests."""
    return sum(math.comb(k_life, i) for i in range(r_max + 1))


def _legacy_lifetime_controls(state: dict) -> list[str]:
    """Lifetime exposure of a vault written before it was recorded: none, or the vault is refused.

    Every spent test must be shown to be per-epoch. The lineage a lifetime test exposed was never stored, so
    its exposure cannot be rebuilt from the manifest.
    """
    consumed = [entry for entry in state['registeredManifests'].values() if entry['consumed']]
    spent = max(state['natural']['testsUsed'], state['synthetic']['testsUsed'])
    _require(len(consumed) == spent, 'vault_migration_required')
    for entry in consumed:
        try:
            _validate_control(entry['controlSpec'])
            _validate_leak(entry['leakSpec'])
        except (AttributeError, KeyError, TypeError, VaultError) as exc:
            raise VaultError('vault_migration_required') from exc
        _require(entry['controlSpec']['alphaG3Mode'] == 'epoch', 'vault_migration_required')
    return []


def _load_state(vault_path) -> dict:
    state = _read_object(vault_path)
    _require(state.get('schema') == VAULT_SCHEMA, 'vault_invalid')
    if 'lifetimeControlComponentIds' not in state:
        state['lifetimeControlComponentIds'] = _legacy_lifetime_controls(state)
    return state


def _is_text(value) -> bool:
    return isinstance(value, str) and bool(value.strip())


def _component_list(value) -> list[str]:
    valid = isinstance(value, list) and value and all(_is_text(item) for item in value)
    _require(valid and len(set(value)) == len(value), 'component_list_invalid')
    return sorted(value)


def _count(value, low: int, high: float = math.inf) -> int:
    _require(isinstance(value, int) and not isinstance(value, bool) and low <= value <= high, 'count_invalid')
    return value


def _natural_state(old: dict | None, spec: dict) -> dict:
    """Lifetime counters survive every epoch; only the component pool may be restated."""
    if old is None:
        k_life = _count(spec.get('kLife'), 1)
        natural = {'kLife': k_life, 'promotionsUsed': 0, 'rMax': _count(spec.get('rMax'), 1, k_life), 'testsUsed': 0}
    else:
        natural = dict(old['natural'])
        fixed = all(spec.get(key, natural[key]) == natural[key] for key in ('kLife', 'rMax'))
        _require(fixed, 'natural_lifetime_is_fixed')
    natural['componentIds'] = _component_list(spec.get('naturalComponentIds', natural.get('componentIds')))
    return natural


def _retired_epochs(old: dict | None) -> dict:
    """Components exposed by earlier epochs, including the replaced one if it spent any test."""
    if old is None:
        return {}
    retired, previous = dict(old['retiredEpochs']), old['synthetic']
    if previous['testsUsed']:
        retired[previous['epochId']] = sorted({*previous['componentIds'], *previous['controlComponentIds']})
    return retired


def _new_state(old: dict | None, spec: dict) -> dict:
    natural, retired = _natural_state(old, spec), _retired_epochs(old)
    synthetic = {
        'componentIds': _component_list(spec.get('syntheticComponentIds')),
        'controlComponentIds': [],
        'epochId': spec.get('epochId'),
        'maxTests': _count(spec.get('maxTests'), 1, MAX_EPOCH_TESTS),
        'status': 'active',
        'testsUsed': 0,
    }
    pool = {*synthetic['componentIds'], *natural['componentIds']}
    lifetime_controls = old['lifetimeControlComponentIds'] if old else []
    _require(_is_text(synthetic['epochId']), 'epoch_id_invalid')
    _require(synthetic['epochId'] not in retired, 'epoch_id_reused')
    _require(len(pool) == len(synthetic['componentIds']) + len(natural['componentIds']), 'synthetic_natural_overlap')
    _require(not pool & set().union(*retired.values()), 'retired_component_reuse')
    _require(not set(synthetic['componentIds']) & set(lifetime_controls), 'lifetime_control_in_synthetic')
    return {
        'lifetimeControlComponentIds': lifetime_controls,
        'natural': natural,
        'registeredManifests': old['registeredManifests'] if old else {},
        'retiredEpochs': retired,
        'schema': VAULT_SCHEMA,
        'synthetic': synthetic,
    }


def init_vault(vault_path, spec: dict) -> dict:
    """Create the vault, or replace its synthetic epoch and carry the natural counters over."""
    with _exclusive(vault_path):
        old = _load_state(vault_path) if Path(vault_path).exists() else None
        state = _new_state(old, spec)
        _write_json(vault_path, state)
    return state


# --- manifest -----------------------------------------------------------------

def _unit(spec: dict, key: str) -> None:
    _require(_is_number(spec.get(key)) and 0 < spec[key] < 1, key + '_invalid')


def _validate_control(spec: dict) -> None:
    _component_list(spec.get('requiredSyntheticCleanComponents'))
    if spec.get('requiredRealOriginalComponents'):
        _component_list(spec['requiredRealOriginalComponents'])
    _unit(spec, 'bAbs')
    _unit(spec, 'deltaCNormalized')
    _require(_is_number(spec.get('flagCap')) and spec['flagCap'] > 0, 'flagCap_invalid')
    _require(spec.get('alphaG3Mode') in ('epoch', 'lifetime'), 'alphaG3Mode_invalid')


def _validate_leak(spec: dict) -> None:
    _component_list(spec.get('expectedComponents'))
    _count(spec.get('minPairs', MIN_EQUIV_PAIRS), MIN_EQUIV_PAIRS)
    _unit(spec, 'deltaL')
    if spec.get('deltaLeakInc') is not None:
        _unit(spec, 'deltaLeakInc')


def _validate_manifest(manifest: dict) -> None:
    _require(all(_is_text(manifest.get(key)) for key in ('epochId', 'challengeId', *_HASH_FIELDS)), 'manifest_invalid')
    _require('selectionHash' not in manifest or _is_text(manifest['selectionHash']), 'manifest_invalid')
    specs = [manifest.get(key) for key in ('g1Spec', 'g2Spec', 'controlSpec', 'leakSpec')]
    _require(all(isinstance(spec, dict) for spec in specs), 'manifest_invalid')
    for key in _COMPONENT_FIELDS:
        _component_list(manifest.get(key))
    g1, g2, control, leak = specs
    _count(g1.get('minSyntheticGroups', MIN_SYNTHETIC_GROUPS), MIN_SYNTHETIC_GROUPS)
    if g1.get('precisionGuardDelta') is not None:
        _unit(g1, 'precisionGuardDelta')
    _unit({'margin': NATURAL_MARGIN, **g2}, 'margin')
    _require(_natural_key_refusal(g2) is None, _natural_key_refusal(g2))
    _validate_control(control)
    _validate_leak(leak)


def _nested_provenance(items) -> tuple[list, list]:
    """(objects, plain names): every object in the items, and every plain value that provenance or a source holds."""
    pending, seen, objects, names = [(item, False) for item in items], set(), [], []
    while pending:
        value, inside = pending.pop()
        if not isinstance(value, (dict, list)):
            if inside:
                names.append(value)
        elif (id(value), inside) not in seen:  # an object shared with a provenance field is read again for its names
            seen.add((id(value), inside))
            if isinstance(value, dict):
                objects.append(value)
                pending.extend((child, inside or key in _PROVENANCE_KEYS) for key, child in value.items())
            else:
                pending.extend((child, inside) for child in value)
    return objects, names


def _is_unconfirmed(item: dict) -> bool:
    confirmed = item.get('humanConfirmed')
    return confirmed is False or bool(item.get('humanConfirmationRequired') and confirmed is not True)


def _natural_key_refusal(document: dict, rows=()):
    """Refuse constructed or unconfirmed keys, whether marked on the document, on a row or on any object inside them.

    The document must state the natural key kind and its human confirmation; everything else may leave both out.
    """
    objects, names = _nested_provenance((document, *rows))
    twin = 'reconstructed_twin' in names or any(
        item.get('keyKind') == 'reconstructed_twin' or item.get('sealedNaturalEligible') is False for item in objects)
    unconfirmed = document.get('humanConfirmed') is not True or any(map(_is_unconfirmed, objects))
    kinds = [document.get('keyKind'), *(item['keyKind'] for item in objects if 'keyKind' in item)]
    return _first_refusal((
        (twin, TWIN_REFUSAL),
        ('synthetic' in names, SYNTHETIC_REFUSAL),
        (unconfirmed, 'natural_key_unconfirmed'),
        (any(kind != NATURAL_KEY_KIND for kind in kinds), 'natural_key_kind_invalid'),
    ))


def _g3_components(manifest: dict) -> set:
    control = manifest['controlSpec']
    return {
        *control['requiredSyntheticCleanComponents'], *(control.get('requiredRealOriginalComponents') or ()),
        *manifest['leakSpec']['expectedComponents'],
    }


def _lineage(component_ids: set, registry: dict) -> set:
    """The components together with every earlier id they absorbed or split from."""
    return component_ids.union(*(
        item['priorComponentIds'] for item in registry['components'] if item['componentId'] in component_ids))


def _is_sealed(record: dict) -> bool:
    return record.get('split') == 'sealed' and not record['quarantined'] and not record['ambiguousAuthorHold']


def _component_refusal(state: dict, manifest: dict, registry: dict):
    synthetic, natural = (set(manifest[key]) for key in _COMPONENT_FIELDS)
    g3 = _g3_components(manifest)
    # Controls charged to the epoch retire with it, so they cannot also belong to the lifetime pool.
    per_epoch = manifest['controlSpec']['alphaG3Mode'] == 'epoch'
    retiring = synthetic | (g3 if per_epoch else set())
    used = synthetic | natural | g3
    records = {item['componentId']: item for item in registry['components']}
    lineage, g3_lineage, g1_lineage = (_lineage(ids, registry) for ids in (used, g3, synthetic))
    lifetime_controls = set(state['lifetimeControlComponentIds']) | (set() if per_epoch else g3_lineage)
    sources = set().union(*(records.get(key, {}).get('provenances', ()) for key in natural))
    return _first_refusal((
        (canonical_hash(registry) != manifest['splitHash'], 'split_hash_mismatch'),
        (check_split_leak(registry)['stale'], 'split_registry_stale'),
        (synthetic != set(state['synthetic']['componentIds']), 'synthetic_components_mismatch'),
        (natural != set(state['natural']['componentIds']), 'natural_components_mismatch'),
        (retiring & natural, 'synthetic_natural_overlap'),
        (lineage & set().union(*state['retiredEpochs'].values()), 'retired_component_reuse'),
        # A control tested at the lifetime level never returns to G3 at the easier per-epoch threshold.
        (per_epoch and g3_lineage & set(state['lifetimeControlComponentIds']), 'lifetime_component_epoch_downgrade'),
        # A lifetime control outlives the epoch, so its paper may not also be spent as G1 evidence.
        (g1_lineage & lifetime_controls, 'lifetime_control_in_synthetic'),
        (not all(_is_sealed(records.get(key, {})) for key in used), 'component_not_sealed'),
        ('reconstructed_twin' in sources, TWIN_REFUSAL),
        (sources - NATURAL_PROVENANCES, SYNTHETIC_REFUSAL),
    ))


def _budget_refusal(state: dict, manifest: dict):
    synthetic, natural = state['synthetic'], state['natural']
    return _first_refusal((
        (manifest['epochId'] != synthetic['epochId'], 'epoch_mismatch'),
        (synthetic['status'] != 'active', 'synthetic_epoch_retired'),
        (synthetic['testsUsed'] >= synthetic['maxTests'], 'synthetic_budget_exhausted'),
        (natural['testsUsed'] >= natural['kLife'], 'natural_budget_exhausted'),
        (natural['promotionsUsed'] >= natural['rMax'], 'natural_promotions_exhausted'),
    ))


def register_manifest(vault_path, manifest: dict, registry: dict) -> str:
    """Fix a manifest under its challengeId and return its hash. A registration is never replaced."""
    _validate_manifest(manifest)
    with _exclusive(vault_path):
        state = _load_state(vault_path)
        _require(manifest['challengeId'] not in state['registeredManifests'], 'challenge_already_registered')
        reason = _budget_refusal(state, manifest) or _component_refusal(state, manifest, registry)
        _require(reason is None, reason)
        manifest_hash = canonical_hash(manifest)
        state['registeredManifests'][manifest['challengeId']] = {'consumed': False, 'manifestHash': manifest_hash}
        _write_json(vault_path, state)
    return manifest_hash


# --- gates --------------------------------------------------------------------

def _is_rate(value) -> bool:
    return _is_number(value) and 0 <= value <= 1


def _is_flag_count(value) -> bool:
    return _is_number(value) and value >= 0


def _cluster_arms(rows, metric: str, expected, valid, code: str) -> dict:
    """{componentId: [(champion, challenger), ...]}; a missing value or component fails the gate."""
    clusters = {}
    for row in rows or ():
        pair = tuple((row.get(arm) or {}).get(metric) for arm in ('champion', 'challenger'))
        _require(all(valid(value) for value in pair), code)
        clusters.setdefault(row.get('componentId'), []).append(pair)
    _require(set(clusters) == set(expected), code)
    return clusters


def _mean_differences(clusters: dict) -> list[float]:
    return [sum(new - old for old, new in pairs) / len(pairs) for pairs in clusters.values()]


def _gate(tests: dict) -> dict:
    failed = [name for name, test in tests.items() if not test['passed']]
    return {'passed': not failed, 'reason': 'not_shown:' + ','.join(failed) if failed else None, 'tests': tests}


def _macro_precision(arm: dict):
    """1 - FDP of one run; a finished run that reported nothing and found nothing made no false discovery."""
    _require('precision' in arm, 'incomplete_synthetic')
    if arm['precision'] is not None:
        return arm['precision']
    counts = (arm.get('findingCount'), arm.get('excludedCount', 0))
    silent = all(type(count) is int and count == 0 for count in counts) and arm.get('strictRecall') == 0
    _require(silent and not arm.get('contradiction') and not arm.get('incomplete'), 'incomplete_synthetic')
    return 1.0


def _gate_g1(section: dict, manifest: dict, alpha: float) -> dict:
    """Synthetic strict-recall superiority, with an optional precision guard.

    The ``precisionGuard`` tests the component-averaged macro 1 - FDP, not pooled micro-precision.
    """
    spec, expected = manifest['g1Spec'], manifest['expectedSyntheticComponents']
    _require(len(expected) >= spec.get('minSyntheticGroups', MIN_SYNTHETIC_GROUPS), 'too_few_synthetic_groups')

    def differences(metric, rows):
        return _mean_differences(_cluster_arms(rows, metric, expected, _is_rate, 'incomplete_synthetic'))

    rows = section.get('components') or []
    tests = {'strictRecall': bounded_mean_test(differences('strictRecall', rows), 0.0, 'greater', alpha)}
    guard = spec.get('precisionGuardDelta')
    if guard is not None:
        scored = [{'componentId': row.get('componentId'), **{
            arm: {'precision': _macro_precision(row.get(arm) or {})} for arm in ('champion', 'challenger')}} for row in rows]
        tests['precisionGuard'] = bounded_mean_test(differences('precision', scored), -guard, 'greater', alpha)
    return _gate(tests)


def _gate_g2(section: dict, manifest: dict, alpha: float) -> dict:
    """Natural non-inferiority on partial-key recall; precision is undefined on an incomplete key."""
    rows = section.get('components') or []
    refusal = _natural_key_refusal(section, rows)
    _require(refusal is None, refusal)
    expected = manifest['expectedNaturalComponents']
    clusters = _cluster_arms(rows, 'naturalPartial', expected, _is_rate, 'incomplete_natural')
    margin = manifest['g2Spec'].get('margin', NATURAL_MARGIN)
    return _gate({'naturalPartial': bounded_mean_test(_mean_differences(clusters), -margin, 'greater', alpha)})


def _flag_burden(clusters: dict, spec: dict, alpha: float) -> dict:
    cap = spec['flagCap']
    capped = {key: [tuple(min(value, cap) / cap for value in pair) for pair in pairs]
              for key, pairs in clusters.items()}
    return bounded_mean_test(_mean_differences(capped), spec['deltaCNormalized'], 'less', alpha)


def _gate_g3(sealed: dict, manifest: dict, alpha: float) -> dict:
    """Clean-paper flags stay rare and do not rise, and detection does not depend on PDF-edit traces."""
    spec, leak, controls = manifest['controlSpec'], manifest['leakSpec'], sealed.get('controls') or {}

    def clusters(name, expected):
        return _cluster_arms(controls.get(name), 'cleanFlagCount', expected, _is_flag_count, 'incomplete_control')

    clean = clusters('syntheticClean', spec['requiredSyntheticCleanComponents'])
    flagged = sum(any(new > 0 for _, new in pairs) for pairs in clean.values())
    upper = clopper_pearson_one_sided(flagged, len(clean), alpha=alpha, side='upper')
    tests = {
        'syntheticCleanAbsolute': {
            'flagged': flagged, 'groups': len(clean), 'limit': spec['bAbs'], 'passed': upper <= spec['bAbs'],
            'upperBound': upper,
        },
        'syntheticCleanRelative': _flag_burden(clean, spec, alpha),
    }
    if spec.get('requiredRealOriginalComponents'):
        original = clusters('realOriginal', spec['requiredRealOriginalComponents'])
        tests['realOriginalRelative'] = _flag_burden(original, spec, alpha)
    tests['leakEquivalence'] = evaluate_leak_equivalence(
        sealed.get('leakObservations') or [], alpha=alpha, delta_l=leak['deltaL'],
        min_pairs=leak.get('minPairs', MIN_EQUIV_PAIRS), delta_leak_inc=leak.get('deltaLeakInc'),
        expected_components=leak['expectedComponents'], require_component_id=True,
    )
    return _gate(tests)


def _run_gate(gate, *args) -> dict:
    try:
        return gate(*args)
    except VaultError as exc:
        return {'passed': False, 'reason': str(exc), 'tests': {}}


def _evaluate_gates(sealed: dict, manifest: dict, state: dict) -> dict:
    natural = state['natural']
    paths = promotion_paths(natural['kLife'], natural['rMax'])
    alpha_epoch = ALPHA / state['synthetic']['maxTests']
    alpha_g3 = alpha_epoch if manifest['controlSpec']['alphaG3Mode'] == 'epoch' else ALPHA / paths
    return {
        'G1': _run_gate(_gate_g1, sealed.get('synthetic') or {}, manifest, alpha_epoch),
        'G2': _run_gate(_gate_g2, sealed.get('natural') or {}, manifest, ALPHA_NAT / paths),
        'G3': _run_gate(_gate_g3, sealed, manifest, alpha_g3),
    }


# --- sealed evaluation --------------------------------------------------------

def _public_refusal(state: dict, manifest: dict, registry: dict, binding: dict):
    """Everything that can be refused from public metadata, before a test is spent."""
    entry = state['registeredManifests'].get(manifest.get('challengeId'))
    reason = _first_refusal((
        (entry is None, 'manifest_not_registered'),
        (entry and entry['manifestHash'] != canonical_hash(manifest), 'manifest_hash_mismatch'),
        (entry and entry['consumed'], 'manifest_already_consumed'),
        (any(binding.get(key) != manifest.get(key) for key in _BOUND_FIELDS), 'evaluation_binding_mismatch'),
        ('selectionHash' in manifest and binding.get('selectionHash') != manifest['selectionHash'],
         'evaluation_binding_mismatch'),
        (not _is_text(binding.get('sealedResultsHash')), 'evaluation_binding_mismatch'),
    ))
    return reason or _budget_refusal(state, manifest) or _component_refusal(state, manifest, registry)


def _spend(state: dict, manifest: dict, registry: dict) -> None:
    synthetic = state['synthetic']
    synthetic['testsUsed'] += 1
    state['natural']['testsUsed'] += 1
    state['registeredManifests'][manifest['challengeId']]['consumed'] = True
    if manifest['controlSpec']['alphaG3Mode'] == 'epoch':
        synthetic['controlComponentIds'] = sorted({*synthetic['controlComponentIds'], *_g3_components(manifest)})
    else:
        exposed = _lineage(_g3_components(manifest), registry)
        state['lifetimeControlComponentIds'] = sorted(exposed.union(state['lifetimeControlComponentIds']))


def _read_sealed(path, expected_hash: str) -> dict:
    content = Path(path).read_bytes()
    _require(hashlib.sha256(content).hexdigest() == expected_hash, 'sealed_results_hash_mismatch')
    return json.loads(content)


def _run_challenge(vault_path, manifest, registry, binding, sealed_path, audit: dict) -> None:
    reason = _public_refusal(_load_state(vault_path), manifest, registry, binding)
    _require(reason is None, reason)
    _require(Path(sealed_path).is_file(), 'sealed_results_missing')
    with _exclusive(vault_path):
        state = _load_state(vault_path)
        reason = _public_refusal(state, manifest, registry, binding)
        _require(reason is None, reason)
        _spend(state, manifest, registry)
        _write_json(vault_path, state)
        audit['budgetSpent'] = True
        audit['gates'] = _evaluate_gates(_read_sealed(sealed_path, binding['sealedResultsHash']), manifest, state)
        if all(gate['passed'] for gate in audit['gates'].values()):
            state['synthetic']['status'] = 'retired_to_dev'
            state['natural']['promotionsUsed'] += 1
            _write_json(vault_path, state)
            audit['decision'] = 'PROMOTE'


def evaluate_sealed_challenge(vault_path, manifest: dict, registry: dict, binding: dict, sealed_path):
    """Return (public decision, operator audit) for one registered challenge.

    ``binding`` is the evaluation run's public description: the manifest's identity, hash and component
    fields as actually used, plus ``sealedResultsHash``, the SHA-256 of the sealed results file. The test is
    spent before that file is read and is never refunded.
    """
    audit = {
        'budgetSpent': False, 'challengeId': manifest.get('challengeId'), 'decision': 'NOT',
        'epochId': manifest.get('epochId'), 'gates': {}, 'reason': None,
    }
    try:
        _run_challenge(vault_path, manifest, registry, binding, sealed_path, audit)
    except VaultError as exc:
        audit['reason'] = str(exc)
    except Exception as exc:  # a traceback would carry sealed content past the 1-bit boundary
        audit['reason'] = f'evaluation_error: {exc!r}'
    return _decision(audit), audit


def _decision(audit: dict) -> dict:
    return {'schema': DECISION_SCHEMA, **{key: audit[key] for key in ('epochId', 'challengeId', 'decision')}}


# --- post-release monitor -----------------------------------------------------

def update_betting_monitor(state, new_observations, *, null_mean: float, alpha: float, direction='less') -> dict:
    """Append observations in [-1, 1] and re-evaluate; the full history is kept so any mean can be re-tested."""
    settings = {'alpha': alpha, 'direction': direction, 'nullMean': null_mean}
    state = state or {**settings, 'observations': []}
    _require(all(state[key] == value for key, value in settings.items()), 'monitor_settings_are_fixed')
    observations = [*state['observations'], *new_observations]
    test = bounded_mean_test(observations, null_mean, direction, alpha)
    return {
        **settings,
        'alarmed': test['passed'],
        'anytimeLowerBound' if direction == 'greater' else 'anytimeUpperBound': test['bound'],
        'eValue': test['eValue'],
        'observations': observations,
        'schema': STREAM_SCHEMA,
    }


# --- command line -------------------------------------------------------------

def _emit(document) -> None:
    sys.stdout.write(json.dumps(document, ensure_ascii=True, sort_keys=True) + '\n')


def _cmd_split_assign(args) -> int:
    document = _read_json(args.works)
    works = document['works'] if isinstance(document, dict) else document
    registry = assign_splits(works, sealed_fraction=args.sealed_fraction)
    _write_json(args.out, registry)
    _emit({'components': len(registry['components']), 'splitHash': canonical_hash(registry)})
    return 0


def _cmd_split_check(args) -> int:
    report = check_split_leak(_read_object(args.registry))
    _emit(report)
    return 0 if report['ok'] else 1


def _cmd_init_vault(args) -> int:
    state = init_vault(args.vault, _read_object(args.spec))
    _emit({key: state[key] for key in ('natural', 'synthetic')})
    return 0


def _cmd_register(args) -> int:
    manifest = _read_object(args.manifest)
    manifest_hash = register_manifest(args.vault, manifest, _read_object(args.split))
    _emit({'challengeId': manifest['challengeId'], 'manifestHash': manifest_hash})
    return 0


def _public_ids(args) -> dict:
    """Challenge identity from the public inputs, for a refusal made before they are evaluated."""
    for path in (args.manifest, args.binding):
        with suppress(VaultError):
            document = _read_object(path)
            return {key: document.get(key) for key in ('challengeId', 'epochId')}
    return {'challengeId': None, 'epochId': None}


def _cmd_evaluate(args) -> int:
    audit_fd = None
    try:
        # Opened first: an unwritable audit path must not cost a sealed test.
        if args.audit_out:
            audit_fd = os.open(args.audit_out, os.O_CREAT | os.O_APPEND | os.O_WRONLY, 0o600)
        documents = [_read_object(path) for path in (args.manifest, args.split, args.binding)]
        public, audit = evaluate_sealed_challenge(args.vault, *documents, args.sealed_results)
    except (OSError, VaultError) as exc:
        audit = {'budgetSpent': False, 'decision': 'NOT', 'reason': str(exc), **_public_ids(args)}
        public = _decision(audit)
    _emit(public)
    if audit_fd is not None:
        # The decision is already public, so a failed audit write must not change the exit code or stderr.
        with suppress(OSError), os.fdopen(audit_fd, 'a', encoding='utf-8') as handle:
            handle.write(json.dumps(audit, sort_keys=True) + '\n')
    return 0


def _cmd_monitor(args) -> int:
    with _exclusive(args.state):
        previous = _read_object(args.state) if args.state.exists() else None
        state = update_betting_monitor(
            previous, _read_json(args.observations),
            null_mean=args.null_mean, alpha=args.alpha, direction=args.direction,
        )
        _write_json(args.state, state)
    _emit({**state, 'observations': len(state['observations'])})
    return 0


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description='Sealed promotion vault (operator side only).')
    commands = parser.add_subparsers(dest='command', required=True)

    def command(name, handler, summary, *paths):
        sub = commands.add_parser(name, help=summary)
        sub.set_defaults(handler=handler)
        for flag, text in paths:
            sub.add_argument(flag, type=Path, required=True, help=text)
        return sub

    vault = ('--vault', 'vault state file')
    split = ('--split', 'split registry file')
    manifest = ('--manifest', 'challenge manifest file')
    assign = command(
        'split-assign', _cmd_split_assign, 'group works into components and assign splits',
        ('--works', 'JSON array of works, or an earlier registry with works added'), ('--out', 'registry file to write'))
    assign.add_argument('--sealed-fraction', type=float, default=0.5, help='share of new components to seal')
    command('split-check', _cmd_split_check, 'exit 1 when a component is held, quarantined or stale',
            ('--registry', 'split registry file'))
    command('init-vault', _cmd_init_vault, 'create a vault or start a new synthetic epoch', vault,
            ('--spec', 'JSON: epochId, maxTests, syntheticComponentIds, naturalComponentIds, kLife, rMax'))
    command('register-manifest', _cmd_register, 'fix a challenge manifest', vault, manifest, split)
    evaluate = command(
        'evaluate-challenge', _cmd_evaluate, 'print PROMOTE or NOT for a registered challenge', vault, manifest, split,
        ('--binding', 'public description of the evaluation run'), ('--sealed-results', 'sealed results file'))
    evaluate.add_argument('--audit-out', type=Path, help='operator-only file; one JSON line is appended')
    monitor = command('monitor-stream', _cmd_monitor, 'append observations to a betting monitor',
                      ('--state', 'monitor state file'), ('--observations', 'JSON array of values in [-1, 1]'))
    monitor.add_argument('--null-mean', type=float, required=True, help='mean under the null hypothesis')
    monitor.add_argument('--alpha', type=float, required=True, help='lifetime false-alarm probability')
    monitor.add_argument('--direction', choices=('greater', 'less'), default='less', help='less watches for decline')
    return parser


def main(argv: list[str] | None = None) -> int:
    args = _build_parser().parse_args(argv)
    try:
        return args.handler(args)
    except (KeyError, OSError, TypeError, ValueError) as exc:
        sys.stderr.write(f'{args.command}: {exc}\n')
        return 2


if __name__ == '__main__':
    raise SystemExit(main())
