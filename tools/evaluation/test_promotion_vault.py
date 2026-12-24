"""Statistical, budget and disclosure contracts of the sealed promotion vault."""

from __future__ import annotations

import contextlib
import hashlib
import io
import itertools
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

EVAL_DIR = Path(__file__).resolve().parent
if str(EVAL_DIR) not in sys.path:
    sys.path.insert(0, str(EVAL_DIR))

import promotion_vault as vault  # noqa: E402

CLI_PATH = EVAL_DIR / 'promotion_vault.py'
PY_CCN_PATH = EVAL_DIR.parents[1] / 'tools' / 'quality' / 'python-functions.py'
SYNTHETIC, NATURAL, CONTROL = 400, 150, 175


def work(work_id: str, **fields) -> dict:
    return {'fileHash': 'hash-' + work_id, 'provenance': 'synthetic', 'workId': work_id, **fields}


def component_of(registry: dict, work_id: str) -> dict:
    return next(item for item in registry['components'] if work_id in item['workIds'])


class BoundedMeanTests(unittest.TestCase):
    def test_asymmetric_nulls_are_not_rejected(self):
        cases = (
            ([0.1] * 379 + [-1.0] * 21, 0.0, 'greater', 0.025 / 20),
            ([0.0] * 50, -0.08, 'greater', 0.05 / 211),
            ([0.0] * 29, -0.05, 'greater', 0.025),
            ([0.0] * 29, 0.05, 'less', 0.025),
        )
        for values, null_mean, direction, alpha in cases:
            with self.subTest(null_mean=null_mean, n=len(values)):
                self.assertLess(vault.bounded_mean_e_value(values, null_mean, direction), 1 / alpha)

    def test_real_effects_are_detected(self):
        cases = (
            ([0.05] * 400, 0.0, 0.025 / 20), ([0.0] * 150, -0.08, 0.05 / 211),
            ([0.0] * 120, -0.05, 0.025), ([0.0] * 175, -0.05, 0.025 / 20),
        )
        for values, null_mean, alpha in cases:
            with self.subTest(null_mean=null_mean, n=len(values)):
                self.assertGreaterEqual(vault.bounded_mean_e_value(values, null_mean), 1 / alpha)

    def test_less_direction_negates_both_the_values_and_the_null_mean(self):
        values = [-0.25] * 20
        e_value = vault.bounded_mean_e_value(values, -0.10, 'less')
        self.assertAlmostEqual(e_value, 2.816, places=3)
        self.assertEqual(e_value, vault.bounded_mean_e_value([0.25] * 20, 0.10))
        self.assertAlmostEqual(vault.bounded_mean_e_value([0.25] * 20, -0.10), 84.83, places=2)

    def test_total_loss_removes_only_the_all_in_bet(self):
        expected = sum(1 - 2.0 ** -j for j in range(9)) / 9
        self.assertAlmostEqual(vault.bounded_mean_e_value([-1.0], 0.0), expected, places=14)
        recovered = sum((1 - 2.0 ** -j) * (1 + 2.0 ** -j) ** 40 for j in range(9)) / 9
        self.assertAlmostEqual(vault.bounded_mean_e_value([-1.0] + [1.0] * 40, 0.0) / recovered, 1.0, places=12)

    def test_symmetric_null_stream_has_mean_one_and_order_does_not_matter(self):
        paths = list(itertools.product((0.5, -0.5), repeat=4))
        self.assertAlmostEqual(sum(vault.bounded_mean_e_value(p, 0.0) for p in paths) / len(paths), 1.0, places=14)
        values = [0.3, -0.7, 0.01, 0.9, -0.2]
        self.assertEqual({vault.bounded_mean_e_value(p, 0.1) for p in itertools.permutations(values)},
                         {vault.bounded_mean_e_value(values, 0.1)})

    def test_bounds_invert_the_test(self):
        values = [0.4, 0.1, 0.3, 0.2] * 25
        lower = vault.bounded_mean_bound(values, 0.05)
        self.assertGreaterEqual(vault.bounded_mean_e_value(values, lower), 20)
        self.assertLess(vault.bounded_mean_e_value(values, lower + 1e-9), 20)
        self.assertEqual(vault.bounded_mean_bound([-v for v in values], 0.05, 'less'), -lower)
        self.assertEqual(vault.bounded_mean_bound([-1.0] * 5, 0.05), -1.0)
        self.assertEqual(vault.bounded_mean_bound([1.0] * 5, 0.05, 'less'), 1.0)

    def test_values_outside_the_range_are_errors(self):
        for values, null_mean, direction in (([1.1], 0, 'less'), ([float('nan')], 0, 'less'), ([0], -1, 'greater'),
                                             ([0], 0, 'both')):
            with self.assertRaises(ValueError):
                vault.bounded_mean_e_value(values, null_mean, direction)


class SplitRegistryTests(unittest.TestCase):
    def test_every_identity_field_links_and_blank_fields_do_not(self):
        links = {
            'fileHash': ('same', 'SAME'), 'sourceHash': ('s', 's'), 'workFamily': ('f', 'f'),
            'lineageIds': (['x', 'y'], ['y']), 'authorAliases': (['kim-1'], ['kim-1']),
            'authorOrcids': (['0000-0001'], ['https://orcid.org/0000-0001']),
        }
        for field, (left, right) in links.items():
            with self.subTest(field=field):
                registry = vault.assign_splits([work('a', **{field: left}), work('b', **{field: right}), work('c')])
                self.assertEqual([item['workIds'] for item in registry['components']], [['a', 'b'], ['c']])
        blank = {'fileHash': None, 'sourceHash': '', 'lineageIds': [], 'authorOrcids': [' ']}
        self.assertEqual(len(vault.assign_splits([work('a', **blank), work('b', **blank)])['components']), 2)

    def test_assignment_is_stable_when_works_are_added(self):
        first = vault.assign_splits([work(f'w{index}') for index in range(20)])
        self.assertEqual({item['split'] for item in first['components']}, {'dev', 'sealed'})
        self.assertEqual(vault.assign_splits(first['works']), first)
        grown = vault.assign_splits([*first['works'], work('a-new', fileHash='hash-w3')])
        before, after = component_of(first, 'w3'), component_of(grown, 'a-new')
        self.assertEqual((after['componentId'], after['split']), (before['componentId'], before['split']))
        self.assertEqual(after['workIds'], ['a-new', 'w3'])

    def test_ambiguous_author_holds_the_whole_component_unassigned(self):
        registry = vault.assign_splits([
            work('a', workFamily='f', ambiguousAuthors=['J. Kim']), work('b', workFamily='f'),
        ])
        self.assertTrue(all(item['ambiguousAuthorHold'] and item['split'] is None for item in registry['works']))
        self.assertFalse(vault.check_split_leak(registry)['ok'])

    def test_retroactive_link_across_splits_quarantines_the_whole_component(self):
        for earlier in ('dev', 'retired_to_dev'):
            registry = vault.assign_splits([
                work('a', split=earlier), work('b', split='sealed'), work('c', split='sealed', workFamily='f'),
            ])
            self.assertTrue(vault.check_split_leak(registry)['ok'])
            linked = vault.assign_splits([
                *registry['works'], work('d', fileHash='hash-a', lineageIds=['l'], authorAliases=['x']),
                work('e', fileHash='hash-b', lineageIds=['l'], workFamily='f'),
            ])
            self.assertEqual(len(linked['components']), 1)
            self.assertTrue(all(item['quarantined'] and item['splitContamination'] for item in linked['works']))
            self.assertEqual(len(linked['components'][0]['priorComponentIds']), 2)
            self.assertEqual({item['workId']: item['split'] for item in linked['works']}['d'], None)
            self.assertEqual(vault.assign_splits(linked['works']), linked)

    def test_component_that_falls_apart_gets_distinct_ids(self):
        joined = vault.assign_splits([work('a', workFamily='f'), work('b', workFamily='f')])
        apart = vault.assign_splits([{**item, 'workFamily': None} for item in joined['works']])
        first, second = apart['components']
        self.assertNotEqual(first['componentId'], second['componentId'])
        self.assertEqual(second['priorComponentIds'], [first['componentId']])

    def test_hand_edited_registry_is_stale(self):
        registry = vault.assign_splits([work('a', split='dev'), work('b', split='sealed')])
        registry['works'][0]['fileHash'] = 'hash-b'
        report = vault.check_split_leak(registry)
        self.assertTrue(report['stale'] and report['quarantined'])

    def test_unknown_provenance_and_duplicate_ids_are_errors(self):
        for works in ([work('a', provenance='guess')], [work('a'), work('a')], [work('a', split='test')]):
            with self.assertRaises(vault.VaultError):
                vault.assign_splits(works)


class VaultCase(unittest.TestCase):
    """A complete challenge that promotes; each test breaks one part of it."""

    @classmethod
    def setUpClass(cls):
        works = [work(f's{index:03d}', split='sealed') for index in range(SYNTHETIC)]
        works += [work(f'n{index:03d}', split='sealed', provenance='external_correction') for index in range(NATURAL)]
        works += [work(f'c{index:03d}', split='sealed') for index in range(CONTROL)]
        cls.registry = vault.assign_splits(works)
        ids = {item['workIds'][0]: item['componentId'] for item in cls.registry['components']}
        cls.synthetic, cls.natural, cls.control = (
            sorted(value for key, value in ids.items() if key[0] == kind) for kind in 'snc')

    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.vault = self.root / 'vault.json'
        self.spec = {
            'epochId': 'e1', 'kLife': 20, 'maxTests': 20, 'naturalComponentIds': self.natural, 'rMax': 2,
            'syntheticComponentIds': self.synthetic,
        }

    def manifest(self, challenge='ch-1', **fields) -> dict:
        document = {
            'challengeId': challenge, 'epochId': 'e1', 'championHash': 'champion', 'challengerHash': 'challenger',
            'judgeHash': 'judge', 'naturalKeyHash': 'natural-key', 'syntheticKeyHash': 'synthetic-key',
            'splitHash': vault.canonical_hash(self.registry),
            'expectedNaturalComponents': self.natural, 'expectedSyntheticComponents': self.synthetic,
            'controlSpec': {'alphaG3Mode': 'epoch', 'bAbs': 0.05, 'deltaCNormalized': 0.1, 'flagCap': 10,
                            'requiredSyntheticCleanComponents': self.control},
            'g1Spec': {}, 'g2Spec': {'humanConfirmed': True, 'keyKind': 'natural-partial'},
            'leakSpec': {'deltaL': 0.05, 'expectedComponents': self.control, 'minPairs': 29},
        }
        return {**document, **fields}

    @staticmethod
    def arms(components, metric, champion, challenger) -> list[dict]:
        return [{'challenger': {metric: challenger}, 'champion': {metric: champion}, 'componentId': key}
                for key in components]

    def sealed(self) -> dict:
        return {
            'controls': {'syntheticClean': self.arms(self.control, 'cleanFlagCount', 0, 0)},
            'leakObservations': [{'componentId': key, 'pdfHit': 1, 'sourceHit': 1} for key in self.control],
            'natural': {'components': self.arms(self.natural, 'naturalPartial', 0.5, 0.5), 'humanConfirmed': True,
                        'keyKind': 'natural-partial'},
            'synthetic': {'components': self.arms(self.synthetic, 'strictRecall', 0.5, 0.6)},
        }

    def binding(self, manifest, sealed) -> dict:
        path = self.root / 'sealed.json'
        path.write_text(json.dumps(sealed), encoding='utf-8')
        bound = {key: manifest[key] for key in vault._BOUND_FIELDS}
        return {**bound, 'sealedResultsHash': hashlib.sha256(path.read_bytes()).hexdigest()}

    def evaluate(self, manifest, sealed=None, registry=None, **binding):
        bound = {**self.binding(manifest, sealed or self.sealed()), **binding}
        return vault.evaluate_sealed_challenge(
            self.vault, manifest, registry or self.registry, bound, self.root / 'sealed.json')

    def register(self, manifest=None) -> dict:
        manifest = manifest or self.manifest()
        vault.register_manifest(self.vault, manifest, self.registry)
        return manifest

    def state(self) -> dict:
        return json.loads(self.vault.read_text(encoding='utf-8'))

    def counters(self) -> tuple:
        state = self.state()
        return state['synthetic']['testsUsed'], state['natural']['testsUsed'], state['natural']['promotionsUsed']

    def assert_code(self, code, function, *args, **options):
        with self.assertRaises(vault.VaultError) as caught:
            function(*args, **options)
        self.assertEqual(str(caught.exception), code)


class SealedChallengeTests(VaultCase):
    def setUp(self):
        super().setUp()
        vault.init_vault(self.vault, self.spec)

    def test_promotion_retires_the_epoch_and_counts_once(self):
        manifest = self.register()
        public, audit = self.evaluate(manifest)
        self.assertEqual(audit['reason'], None)
        self.assertEqual({name: gate['reason'] for name, gate in audit['gates'].items()},
                         {'G1': None, 'G2': None, 'G3': None})
        self.assertEqual(public, {'schema': vault.DECISION_SCHEMA, 'epochId': 'e1', 'challengeId': 'ch-1',
                                  'decision': 'PROMOTE'})
        self.assertEqual(self.counters(), (1, 1, 1))
        self.assertEqual(self.state()['synthetic']['status'], 'retired_to_dev')
        self.assertEqual(audit['gates']['G1']['tests']['strictRecall']['threshold'], 800)
        self.assertAlmostEqual(audit['gates']['G2']['tests']['naturalPartial']['threshold'], 211 / 0.05)
        again, audit = self.evaluate(manifest)
        self.assertEqual((again['decision'], audit['reason']), ('NOT', 'manifest_already_consumed'))
        self.assertEqual(self.counters(), (1, 1, 1))

    def test_public_refusals_spend_nothing(self):
        manifest = self.register()
        other = vault.assign_splits([*self.registry['works'], work('late', fileHash='hash-n000', split='dev')])
        attempts = {
            'manifest_not_registered': (self.manifest('unknown'), {}),
            'manifest_hash_mismatch': ({**manifest, 'g2Spec': {**manifest['g2Spec'], 'margin': 0.5}}, {}),
            'evaluation_binding_mismatch': (manifest, {'challengerHash': 'another-model'}),
            'split_hash_mismatch': (manifest, {'registry': other}),
        }
        for reason, (submitted, options) in attempts.items():
            with self.subTest(reason=reason):
                public, audit = self.evaluate(submitted, **options)
                self.assertEqual((public['decision'], audit['reason'], audit['budgetSpent']), ('NOT', reason, False))
        public, audit = vault.evaluate_sealed_challenge(
            self.vault, manifest, self.registry, self.binding(manifest, {}), self.root / 'typo.json')
        self.assertEqual((public['decision'], audit['reason']), ('NOT', 'sealed_results_missing'))
        self.assertEqual(self.counters(), (0, 0, 0))
        self.assertEqual(self.evaluate(manifest)[0]['decision'], 'PROMOTE')

    def test_test_is_spent_on_disk_before_the_results_are_read(self):
        manifest = self.register()
        seen = []

        def read(path, expected_hash):
            seen.append((self.counters(), self.state()['registeredManifests']['ch-1']['consumed']))
            raise RuntimeError('SEALED_CONTENT')

        with mock.patch.object(vault, '_read_sealed', read):
            public, audit = self.evaluate(manifest)
        self.assertEqual(seen, [((1, 1, 0), True)])
        self.assertNotIn('SEALED_CONTENT', json.dumps(public))
        self.assertIn('SEALED_CONTENT', audit['reason'])
        self.assertEqual((public['decision'], self.counters()), ('NOT', (1, 1, 0)))
        self.assertFalse((self.root / 'vault.json.lock').exists())

    def test_failures_found_in_sealed_results_stay_spent(self):
        def firewall(sealed):
            sealed['leakObservations'][0]['firewallViolation'] = True

        def missing_pair(sealed):
            sealed['natural']['components'].pop()

        def twin_row(sealed):
            sealed['natural']['components'][0]['keyKind'] = 'reconstructed_twin'

        def synthetic_key(sealed):
            sealed['natural']['keyKind'] = 'synthetic'

        def unstated_key(sealed):
            del sealed['natural']['keyKind']

        def synthetic_kind_row(sealed):
            sealed['natural']['components'][0]['keyKind'] = 'synthetic'

        def synthetic_row(sealed):
            sealed['natural']['components'][0]['provenance'] = 'synthetic'

        def twin_source(sealed):
            sealed['natural']['provenance'] = 'reconstructed_twin'

        def unpaired(sealed):
            sealed['leakObservations'][0]['pairingMode'] = 'unpaired'

        def unconfirmed(sealed):
            sealed['natural']['humanConfirmed'] = False

        def missing_flag(sealed):
            sealed['controls']['syntheticClean'][0]['challenger']['cleanFlagCount'] = None

        def no_gain(sealed):
            sealed['synthetic']['components'] = self.arms(self.synthetic, 'strictRecall', 0.5, 0.5)

        cases = (
            (firewall, 'G3', 'not_shown:leakEquivalence'), (missing_pair, 'G2', 'incomplete_natural'),
            (twin_row, 'G2', vault.TWIN_REFUSAL), (unconfirmed, 'G2', 'natural_key_unconfirmed'),
            (missing_flag, 'G3', 'incomplete_control'), (no_gain, 'G1', 'not_shown:strictRecall'),
            (synthetic_key, 'G2', 'natural_key_kind_invalid'), (unstated_key, 'G2', 'natural_key_kind_invalid'),
            (synthetic_kind_row, 'G2', 'natural_key_kind_invalid'), (synthetic_row, 'G2', vault.SYNTHETIC_REFUSAL),
            (twin_source, 'G2', vault.TWIN_REFUSAL), (unpaired, 'G3', 'not_shown:leakEquivalence'),
        )
        for spent, (damage, gate, reason) in enumerate(cases, 1):
            with self.subTest(reason=reason):
                sealed = self.sealed()
                damage(sealed)
                public, audit = self.evaluate(self.register(self.manifest(f'ch-{spent}')), sealed)
                self.assertEqual((public['decision'], audit['gates'][gate]['reason']), ('NOT', reason))
                self.assertEqual([name for name, item in audit['gates'].items() if not item['passed']], [gate])
                self.assertEqual(self.counters(), (spent, spent, 0))
        manifest = self.register(self.manifest('ch-hash'))
        _, audit = self.evaluate(manifest, sealedResultsHash='0' * 64)
        self.assertEqual((audit['reason'], audit['budgetSpent']), ('sealed_results_hash_mismatch', True))

    def test_lock_holder_keeps_the_lock_and_the_loser_spends_nothing(self):
        manifest = self.register()
        lock = self.root / 'vault.json.lock'
        lock.write_text('', encoding='utf-8')
        public, audit = self.evaluate(manifest)
        self.assertEqual((public['decision'], audit['reason']), ('NOT', 'locked'))
        self.assertTrue(lock.exists())
        self.assert_code('locked', vault.register_manifest, self.vault, self.manifest('ch-2'), self.registry)
        lock.unlink()
        self.assertEqual(self.counters(), (0, 0, 0))

    def test_natural_counters_survive_epochs_until_promotions_run_out(self):
        self.evaluate(self.register())
        fresh = [f'cmp-next-{index}' for index in range(3)]
        spec = {'epochId': 'e2', 'maxTests': 5, 'syntheticComponentIds': fresh}
        state = vault.init_vault(self.vault, spec)
        self.assertEqual((state['natural']['testsUsed'], state['natural']['promotionsUsed']), (1, 1))
        self.assertEqual((state['synthetic']['testsUsed'], state['synthetic']['status']), (0, 'active'))
        self.assertEqual(set(state['retiredEpochs']['e1']), {*self.synthetic, *self.control})
        for code, change in {
            'epoch_id_reused': {'epochId': 'e1'}, 'natural_lifetime_is_fixed': {'kLife': 40},
            'retired_component_reuse': {'syntheticComponentIds': self.synthetic[:1]},
            'synthetic_natural_overlap': {'syntheticComponentIds': self.natural[:1]},
        }.items():
            self.assert_code(code, vault.init_vault, self.vault, {**spec, **change})
        self.assert_code('retired_component_reuse', vault.init_vault, self.vault,
                         {**spec, 'naturalComponentIds': [self.synthetic[0]]})
        state['natural']['promotionsUsed'] = 2
        self.vault.write_text(json.dumps(state), encoding='utf-8')
        manifest = self.manifest('ch-3', epochId='e2', expectedSyntheticComponents=fresh)
        self.assert_code('natural_promotions_exhausted', vault.register_manifest, self.vault, manifest, self.registry)

    def test_exhausted_budgets_refuse_a_registered_challenge(self):
        manifest = self.register()
        original = self.state()
        for section, key, value, reason in (
            ('synthetic', 'testsUsed', 20, 'synthetic_budget_exhausted'),
            ('natural', 'testsUsed', 20, 'natural_budget_exhausted'),
            ('natural', 'promotionsUsed', 2, 'natural_promotions_exhausted'),
            ('synthetic', 'status', 'retired_to_dev', 'synthetic_epoch_retired'),
        ):
            state = json.loads(json.dumps(original))
            state[section][key] = value
            self.vault.write_text(json.dumps(state), encoding='utf-8')
            _, audit = self.evaluate(manifest)
            self.assertEqual((audit['reason'], self.state()), (reason, state))

    def test_registration_refuses_unusable_manifests(self):
        base = self.manifest()
        cases = {
            vault.TWIN_REFUSAL: {'g2Spec': {'keyKind': 'reconstructed_twin'}},
            'natural_key_unconfirmed': {'g2Spec': {'humanConfirmationRequired': True, 'keyKind': 'natural-partial'}},
            'deltaCNormalized_invalid': {'controlSpec': {**base['controlSpec'], 'deltaCNormalized': 1}},
            'count_invalid': {'leakSpec': {**base['leakSpec'], 'minPairs': 5}},
            'natural_components_mismatch': {'expectedNaturalComponents': self.natural[1:]},
            'component_not_sealed': {'leakSpec': {**base['leakSpec'], 'expectedComponents': ['cmp-unknown']}},
            'synthetic_natural_overlap': {'leakSpec': {**base['leakSpec'], 'expectedComponents': self.natural}},
            'manifest_invalid': {'judgeHash': ''},
        }
        for code, change in cases.items():
            with self.subTest(code=code):
                self.assert_code(code, vault.register_manifest, self.vault, {**base, **change}, self.registry)
        self.register(base)
        self.assert_code('challenge_already_registered', vault.register_manifest, self.vault, base, self.registry)

    def test_registration_refuses_contaminated_or_twin_components(self):
        late = {
            'component_not_sealed': work('late', fileHash='hash-n000', split='dev'),
            vault.TWIN_REFUSAL: work('late', fileHash='hash-n000', provenance='reconstructed_twin'),
            vault.SYNTHETIC_REFUSAL: work('late', fileHash='hash-n000'),
        }
        for code, extra in late.items():
            registry = vault.assign_splits([*self.registry['works'], extra])
            manifest = self.manifest(splitHash=vault.canonical_hash(registry))
            self.assert_code(code, vault.register_manifest, self.vault, manifest, registry)

    def test_registration_refuses_constructed_natural_sources(self):
        for provenance, code in (('synthetic', vault.SYNTHETIC_REFUSAL), ('reconstructed_twin', vault.TWIN_REFUSAL)):
            with self.subTest(provenance=provenance):
                g2 = {'humanConfirmed': True, 'keyKind': 'natural-partial', 'provenance': provenance}
                self.assert_code(code, vault.register_manifest, self.vault, self.manifest(g2Spec=g2), self.registry)
                registry = vault.assign_splits([
                    {**item, 'provenance': provenance} if item['workId'][0] == 'n' else item
                    for item in self.registry['works']])
                manifest = self.manifest(splitHash=vault.canonical_hash(registry))
                self.assert_code(code, vault.register_manifest, self.vault, manifest, registry)

    def g3_mode(self, challenge, mode, registry, controls=None, **fields) -> dict:
        base, controls = self.manifest(), controls or self.control
        return self.manifest(
            challenge, splitHash=vault.canonical_hash(registry),
            controlSpec={**base['controlSpec'], 'alphaG3Mode': mode, 'requiredSyntheticCleanComponents': controls},
            leakSpec={**base['leakSpec'], 'expectedComponents': controls}, **fields)

    def test_lifetime_controls_never_return_at_the_epoch_threshold(self):
        code = 'lifetime_component_epoch_downgrade'
        early = self.register(self.g3_mode('ch-early', 'epoch', self.registry))
        public, audit = self.evaluate(self.register(self.g3_mode('ch-life', 'lifetime', self.registry)))
        leak_test = audit['gates']['G3']['tests']['leakEquivalence']['tests']['aboveLower']
        self.assertEqual((public['decision'], round(leak_test['threshold'])), ('NOT', 8440))
        self.assertTrue(800 < leak_test['eValue'] < 8440)
        self.assertEqual(self.evaluate(early)[1]['reason'], code)

        grown = vault.assign_splits([
            *self.registry['works'], *(work(f't{index:03d}', split='sealed') for index in range(SYNTHETIC)),
            *(work(f'd{index:03d}', split='sealed') for index in range(CONTROL))])
        fresh, unused = ([item['componentId'] for item in grown['components'] if item['workIds'][0][0] == kind]
                         for kind in 'td')
        state = vault.init_vault(self.vault, {'epochId': 'e2', 'maxTests': 20, 'syntheticComponentIds': fresh})
        self.assertEqual(state['lifetimeControlComponentIds'], self.control)
        second = {'epochId': 'e2', 'expectedSyntheticComponents': fresh}
        reused = self.g3_mode('ch-2', 'epoch', grown, **second)
        self.assert_code(code, vault.register_manifest, self.vault, reused, grown)
        # Even a registration forced into the state file is refused at evaluation, and nothing is spent.
        state['registeredManifests']['ch-2'] = {'consumed': False, 'manifestHash': vault.canonical_hash(reused)}
        self.vault.write_text(json.dumps(state), encoding='utf-8')
        public, audit = self.evaluate(reused, registry=grown)
        self.assertEqual((public['decision'], audit['reason'], self.counters()), ('NOT', code, (0, 1, 0)))
        # The same controls stay usable at the lifetime level, and unused controls at the epoch level.
        vault.register_manifest(self.vault, self.g3_mode('ch-3', 'lifetime', grown, **second), grown)
        vault.register_manifest(self.vault, self.g3_mode('ch-4', 'epoch', grown, unused, **second), grown)

    def test_lifetime_natural_components_stay_usable_in_g2(self):
        first = self.g3_mode('ch-life', 'lifetime', self.registry)
        first['leakSpec']['expectedComponents'] = self.natural
        sealed = self.sealed()
        sealed['leakObservations'] = [{'componentId': key, 'pdfHit': 1, 'sourceHit': 1} for key in self.natural]
        self.assertTrue(self.evaluate(self.register(first), sealed)[1]['budgetSpent'])
        self.assertEqual(self.state()['lifetimeControlComponentIds'], sorted([*self.control, *self.natural]))

        grown = vault.assign_splits([
            *self.registry['works'], *(work(f't{index:03d}', split='sealed') for index in range(SYNTHETIC)),
            *(work(f'd{index:03d}', split='sealed') for index in range(CONTROL))])
        fresh, unused = ([item['componentId'] for item in grown['components'] if item['workIds'][0][0] == kind]
                         for kind in 'td')
        vault.init_vault(self.vault, {'epochId': 'e2', 'maxTests': 20, 'syntheticComponentIds': fresh})
        second = {'epochId': 'e2', 'expectedSyntheticComponents': fresh}
        reused = self.g3_mode('ch-2', 'epoch', grown, [*unused, self.control[0]], **second)
        self.assert_code('lifetime_component_epoch_downgrade', vault.register_manifest, self.vault, reused, grown)

        accepted = self.g3_mode('ch-3', 'epoch', grown, unused, **second)
        vault.register_manifest(self.vault, accepted, grown)
        sealed = self.sealed()
        sealed['synthetic']['components'] = self.arms(fresh, 'strictRecall', 0.5, 0.6)
        sealed['controls']['syntheticClean'] = self.arms(unused, 'cleanFlagCount', 0, 0)
        sealed['leakObservations'] = [{'componentId': key, 'pdfHit': 1, 'sourceHit': 1} for key in unused]
        self.assertEqual(self.evaluate(accepted, sealed, grown)[0]['decision'], 'PROMOTE')

    def write_legacy(self, state) -> dict:
        """Store the state as the first v1 release wrote it, without the lifetime exposure list."""
        state = {key: value for key, value in state.items() if key != 'lifetimeControlComponentIds'}
        self.vault.write_text(json.dumps(state), encoding='utf-8')
        return state

    @staticmethod
    def with_specs(state, manifest) -> dict:
        """The state with the manifest's G3 specs stored beside its registration."""
        state = json.loads(json.dumps(state))
        specs = {key: manifest[key] for key in ('controlSpec', 'leakSpec')}
        state['registeredManifests'][manifest['challengeId']].update(specs)
        return state

    def test_unused_legacy_vault_keeps_working(self):
        self.write_legacy(self.state())
        self.assertEqual(vault.init_vault(self.vault, self.spec)['lifetimeControlComponentIds'], [])
        self.write_legacy(self.state())
        manifest = self.register()
        self.write_legacy(self.state())
        self.assertEqual(self.evaluate(manifest)[0]['decision'], 'PROMOTE')

    def test_used_legacy_vault_never_forgets_lifetime_exposure(self):
        code, spec = 'vault_migration_required', {**self.spec, 'epochId': 'e2'}
        later = self.register(self.g3_mode('ch-late', 'epoch', self.registry))
        spent = self.register(self.g3_mode('ch-life', 'lifetime', self.registry))
        self.evaluate(spent)
        used = self.state()
        unrecorded = json.loads(json.dumps(used))
        unrecorded['registeredManifests']['ch-life'].update(consumed=False)
        partial = json.loads(json.dumps(used))
        partial['registeredManifests']['ch-life'].update(controlSpec=spent['controlSpec'], leakSpec={})
        modeless = json.loads(json.dumps(used))
        modeless['registeredManifests']['ch-life'].update(
            controlSpec={**spent['controlSpec'], 'alphaG3Mode': None}, leakSpec=spent['leakSpec'])
        # A complete manifest still lacks the lineage that the lifetime test exposed.
        complete = self.with_specs(used, spent)
        for name, state in (('hash only', used), ('uncounted', unrecorded), ('partial', partial),
                            ('mode', modeless), ('complete', complete)):
            with self.subTest(name=name):
                legacy = self.write_legacy(state)
                self.assert_code(code, vault.init_vault, self.vault, spec)
                self.assert_code(code, vault.register_manifest, self.vault, self.manifest('ch-2'), self.registry)
                public, audit = self.evaluate(later)
                self.assertEqual((public['decision'], audit['reason'], audit['budgetSpent']), ('NOT', code, False))
                self.assertEqual(self.state(), legacy)

    def test_legacy_vault_with_only_epoch_tests_migrates(self):
        sealed = self.sealed()
        sealed['synthetic']['components'] = self.arms(self.synthetic, 'strictRecall', 0.5, 0.5)
        spent = self.register()
        self.assertTrue(self.evaluate(spent, sealed)[1]['budgetSpent'])
        self.write_legacy(self.with_specs(self.state(), spent))
        later = self.register(self.manifest('ch-2'))
        self.assertEqual(self.state()['lifetimeControlComponentIds'], [])
        self.assertEqual(self.evaluate(later)[0]['decision'], 'PROMOTE')

    def test_object_provenance_is_judged_by_its_source(self):
        cases = (('synthetic', vault.SYNTHETIC_REFUSAL), ('reconstructed_twin', vault.TWIN_REFUSAL))
        for source, code in cases:
            marked = {'basis': 'author_statement', 'source': source}
            for fields in ({'provenance': marked}, {'provenances': [marked]}, {'provenances': [source]}):
                with self.subTest(fields=fields):
                    g2 = {'humanConfirmed': True, 'keyKind': 'natural-partial', **fields}
                    self.assert_code(code, vault.register_manifest, self.vault, self.manifest(g2Spec=g2), self.registry)
                    for place in ('document', 'row'):
                        sealed = self.sealed()
                        natural = sealed['natural']
                        (natural if place == 'document' else natural['components'][0]).update(fields)
                        manifest = self.register(self.manifest(f'ch-{self.counters()[0]}'))
                        public, audit = self.evaluate(manifest, sealed)
                        self.assertEqual((public['decision'], audit['gates']['G2']['reason']), ('NOT', code))
        natural = {'provenance': {'basis': 'author_statement', 'source': 'external_correction'}}
        sealed = self.sealed()
        sealed['natural'].update(natural, provenances=['independent_review', natural['provenance']])
        for row in sealed['natural']['components']:
            row.update(natural)
        g2 = {'humanConfirmed': True, 'keyKind': 'natural-partial', **natural}
        manifest = self.register(self.manifest('ch-ok', g2Spec=g2))
        self.assertEqual(self.evaluate(manifest, sealed)[0]['decision'], 'PROMOTE')

    def test_nested_provenance_is_judged_by_its_innermost_source(self):
        def shapes(source):
            handoff = {'basis': 'author_statement', 'source': {'source': source, 'url': 'u'}}
            return ({'provenance': handoff}, {'provenances': ['independent_review', {'source': handoff}]},
                    {'provenance': {'source': 'external_correction', 'provenance': [handoff]}})

        def g2_spec(fields):
            return {'humanConfirmed': True, 'keyKind': 'natural-partial', **fields}

        for source, code in (('synthetic', vault.SYNTHETIC_REFUSAL), ('reconstructed_twin', vault.TWIN_REFUSAL)):
            for fields in shapes(source):
                with self.subTest(fields=fields):
                    manifest = self.manifest(g2Spec=g2_spec(fields))
                    self.assert_code(code, vault.register_manifest, self.vault, manifest, self.registry)
                    for place in ('document', 'row'):
                        sealed = self.sealed()
                        natural = sealed['natural']
                        (natural if place == 'document' else natural['components'][0]).update(fields)
                        manifest = self.register(self.manifest(f'ch-{self.counters()[0]}'))
                        public, audit = self.evaluate(manifest, sealed)
                        self.assertEqual((public['decision'], audit['gates']['G2']['reason']), ('NOT', code))

        fields, sealed = shapes('external_correction')[0], self.sealed()
        for item in (sealed['natural'], *sealed['natural']['components']):
            item.update(fields)
        manifest = self.register(self.manifest('ch-ok', g2Spec=g2_spec(fields)))
        self.assertEqual(self.evaluate(manifest, sealed)[0]['decision'], 'PROMOTE')

        looped = {'provenance': 'synthetic'}
        looped['source'] = looped
        self.assertEqual(vault._natural_key_refusal(g2_spec({'provenance': looped})), vault.SYNTHETIC_REFUSAL)

    def test_nested_provenance_marks_are_refused_in_priority_order(self):
        base = {'humanConfirmed': True, 'keyKind': 'natural-partial'}
        twin, synthetic = {'keyKind': 'reconstructed_twin'}, {'source': 'synthetic'}
        denied, unasked = {'humanConfirmed': False}, {'humanConfirmationRequired': True}
        cases = (
            (twin, vault.TWIN_REFUSAL), ({'sealedNaturalEligible': False}, vault.TWIN_REFUSAL),
            (denied, 'natural_key_unconfirmed'), (unasked, 'natural_key_unconfirmed'),
            ([denied, synthetic], vault.SYNTHETIC_REFUSAL), ([denied, synthetic, twin], vault.TWIN_REFUSAL),
            ({**unasked, 'humanConfirmed': True}, None),
        )
        for mark, code in cases:
            for nested in ({'provenance': mark}, {'provenances': [{'source': {'provenance': [mark]}}]}):
                with self.subTest(nested=nested):
                    self.assertEqual(vault._natural_key_refusal({**base, **nested}), code)
                    self.assertEqual(vault._natural_key_refusal(base, [nested]), code)
        self.assertEqual(vault._natural_key_refusal(twin), vault.TWIN_REFUSAL)
        self.assertEqual(vault._natural_key_refusal({'keyKind': 'natural-partial'}), 'natural_key_unconfirmed')
        self.assertEqual(vault._natural_key_refusal({'keyKind': 'other', 'humanConfirmed': 1}), 'natural_key_unconfirmed')
        self.assertEqual(vault._natural_key_refusal({**base, 'keyKind': 'other'}), 'natural_key_kind_invalid')
        self.assert_code('natural_key_unconfirmed', vault.register_manifest, self.vault,
                         self.manifest(g2Spec={'keyKind': 'natural-partial'}), self.registry)

    def test_selection_hash_is_bound_before_a_test_is_spent(self):
        self.assert_code('manifest_invalid', vault.register_manifest, self.vault,
                         self.manifest(selectionHash=' '), self.registry)
        manifest = self.register(self.manifest(selectionHash='selection'))
        for bound in ({}, {'selectionHash': 'edited'}):
            audit = self.evaluate(manifest, **bound)[1]
            self.assertEqual((audit['reason'], audit['budgetSpent']), ('evaluation_binding_mismatch', False))
        self.assertEqual(self.counters(), (0, 0, 0))
        self.assertEqual(self.evaluate(manifest, selectionHash='selection')[0]['decision'], 'PROMOTE')

    def test_lifetime_controls_stay_out_of_the_synthetic_pool(self):
        code = 'lifetime_control_in_synthetic'
        state = {**self.state(), 'lifetimeControlComponentIds': [self.synthetic[0]]}
        self.vault.write_text(json.dumps(state), encoding='utf-8')
        self.assert_code(code, vault.init_vault, self.vault, {**self.spec, 'epochId': 'e2'})
        self.assert_code(code, vault.register_manifest, self.vault, self.manifest(), self.registry)

        renamed = vault.assign_splits([
            {**item, 'priorComponentIds': ['cmp-old']} if item['workId'] == 's000' else item
            for item in self.registry['works']])
        manifest = self.manifest(splitHash=vault.canonical_hash(renamed))
        state = {**state, 'lifetimeControlComponentIds': ['cmp-old']}
        state['registeredManifests'] = {
            'ch-1': {'consumed': False, 'manifestHash': vault.canonical_hash(manifest)}}
        self.vault.write_text(json.dumps(state), encoding='utf-8')
        self.assert_code(code, vault.register_manifest, self.vault, {**manifest, 'challengeId': 'ch-2'}, renamed)
        audit = self.evaluate(manifest, registry=renamed)[1]
        self.assertEqual((audit['reason'], audit['budgetSpent'], self.counters()), (code, False, (0, 0, 0)))

    def test_one_challenge_cannot_split_a_lineage_between_g1_and_lifetime_g3(self):
        split = vault.assign_splits([
            {**item, 'priorComponentIds': ['cmp-shared']} if item['workId'] in ('s000', 'c000') else item
            for item in self.registry['works']])
        code = 'lifetime_control_in_synthetic'
        lifetime = self.g3_mode('ch-life', 'lifetime', split)
        self.assert_code(code, vault.register_manifest, self.vault, lifetime, split)
        direct = self.g3_mode('ch-direct', 'lifetime', self.registry, self.synthetic[:80])
        self.assert_code(code, vault.register_manifest, self.vault, direct, self.registry)
        self.assertEqual(self.counters(), (0, 0, 0))
        # Controls charged to the epoch retire together with the synthetic pool.
        vault.register_manifest(self.vault, self.g3_mode('ch-epoch', 'epoch', split), split)

    def test_lineage_carries_lifetime_exposure(self):
        renamed = vault.assign_splits([
            {**item, 'priorComponentIds': ['cmp-old']} if item['workId'] == 'c000' else item
            for item in self.registry['works']])
        manifest = self.g3_mode('ch-life', 'lifetime', renamed)
        vault.register_manifest(self.vault, manifest, renamed)
        self.evaluate(manifest, registry=renamed)
        self.assertEqual(self.state()['lifetimeControlComponentIds'], sorted([*self.control, 'cmp-old']))
        state = {**self.state(), 'lifetimeControlComponentIds': ['cmp-old']}
        self.vault.write_text(json.dumps(state), encoding='utf-8')
        self.assert_code('lifetime_component_epoch_downgrade', vault.register_manifest, self.vault,
                         self.g3_mode('ch-2', 'epoch', renamed), renamed)

    def test_lineage_to_a_retired_component_blocks_the_natural_pool(self):
        state = self.state()
        state['retiredEpochs'] = {'e0': ['cmp-old']}
        self.vault.write_text(json.dumps(state), encoding='utf-8')
        works = [{**item, 'priorComponentIds': ['cmp-old']} if item['workId'] == 'n000' else item
                 for item in self.registry['works']]
        registry = vault.assign_splits(works)
        self.assertEqual(component_of(registry, 'n000')['priorComponentIds'], ['cmp-old'])
        manifest = self.manifest(splitHash=vault.canonical_hash(registry))
        self.assert_code('retired_component_reuse', vault.register_manifest, self.vault, manifest, registry)


class GateTests(VaultCase):
    def test_g1_needs_400_components_and_the_registered_precision_guard(self):
        few = self.manifest(expectedSyntheticComponents=self.synthetic[:399])
        self.assert_code('too_few_synthetic_groups', vault._gate_g1, {}, few, 0.00125)
        guarded = self.manifest(g1Spec={'precisionGuardDelta': 0.05})
        rows = [{'challenger': {'precision': 0.7, 'strictRecall': 0.9}, 'champion': {'precision': 0.9, 'strictRecall': 0.5},
                 'componentId': key} for key in self.synthetic]
        self.assertEqual(vault._gate_g1({'components': rows}, guarded, 0.00125)['reason'], 'not_shown:precisionGuard')
        self.assertTrue(vault._gate_g1({'components': rows}, self.manifest(), 0.00125)['passed'])
        del rows[0]['challenger']['precision']
        self.assert_code('incomplete_synthetic', vault._gate_g1, {'components': rows}, guarded, 0.00125)

    def guarded_gate(self, champion, challenger):
        rows = [{'champion': {'strictRecall': 0, **champion}, 'challenger': {'strictRecall': 0.5, **challenger},
                 'componentId': key} for key in self.synthetic]
        return vault._gate_g1({'components': rows}, self.manifest(g1Spec={'precisionGuardDelta': 0.05}), 0.00125)

    def test_precision_guard_scores_a_silent_run_as_no_false_discovery(self):
        silent = {'precision': None, 'findingCount': 0}
        for champion in (silent, {**silent, 'excludedCount': 0}):
            self.assertTrue(self.guarded_gate(champion, {'precision': 1.0})['passed'])
            self.assertEqual(self.guarded_gate(champion, {'precision': 0.9})['reason'], 'not_shown:precisionGuard')

    def test_precision_guard_refuses_every_other_undefined_precision(self):
        silent = {'precision': None, 'findingCount': 0}
        cases = (
            {'precision': None}, {**silent, 'findingCount': 3}, {'precision': None, 'findingCount': 2, 'excludedCount': 2},
            {**silent, 'excludedCount': 1}, {**silent, 'excludedCount': None}, {**silent, 'excludedCount': False},
            {**silent, 'findingCount': False}, {**silent, 'findingCount': 0.0}, {**silent, 'strictRecall': 0.5},
            {**silent, 'contradiction': True}, {**silent, 'incomplete': True}, {'precision': True}, {'findingCount': 0},
        )
        for champion in cases:
            with self.subTest(champion=champion):
                self.assert_code('incomplete_synthetic', self.guarded_gate, champion, {'precision': 1.0})

    def test_g1_averages_rows_within_a_component(self):
        rows = self.arms(self.synthetic, 'strictRecall', 0.5, 0.6)
        rows += self.arms(self.synthetic[:1] * 9, 'strictRecall', 0.6, 0.5)
        test = vault._gate_g1({'components': rows}, self.manifest(), 0.00125)['tests']['strictRecall']
        self.assertEqual(test['groups'], 400)

    def test_natural_error_is_split_over_promotion_paths(self):
        self.assertEqual(vault.promotion_paths(20, 2), 211)
        manifest = self.manifest()
        state = {'natural': {'kLife': 20, 'rMax': 2}, 'synthetic': {'maxTests': 20}}
        manifest['controlSpec'] = {**manifest['controlSpec'], 'alphaG3Mode': 'lifetime'}
        gate = vault._evaluate_gates(self.sealed(), manifest, state)['G3']
        self.assertAlmostEqual(gate['tests']['syntheticCleanRelative']['threshold'], 211 / 0.025)

    def natural_gate(self, damage=lambda section: None) -> dict:
        ids = [f'cmp-{index:03d}' for index in range(500)]
        section = {'components': self.arms(ids, 'naturalPartial', 0.5, 0.5), 'humanConfirmed': True,
                   'keyKind': 'natural-partial'}
        damage(section)
        return vault._gate_g2(section, self.manifest(expectedNaturalComponents=ids), 0.00125)

    def test_g2_refuses_marks_at_any_depth_of_a_row(self):
        self.assertTrue(self.natural_gate()['passed'])
        twin, synthetic = {'keyKind': 'reconstructed_twin'}, {'keyKind': 'synthetic-complete'}
        denied = {'basis': {'provenance': {'humanConfirmed': False}}}
        kind, unconfirmed = 'natural_key_kind_invalid', 'natural_key_unconfirmed'
        cases = [(arm, mark, code) for arm in ('champion', 'challenger') for mark, code in (
            ({'provenance': twin}, vault.TWIN_REFUSAL), ({'metrics': [{'sealedNaturalEligible': False}]}, vault.TWIN_REFUSAL),
            ({'provenance': {'basis': ['synthetic']}}, vault.SYNTHETIC_REFUSAL), ({'provenance': synthetic}, kind),
            ({'grade': {'humanConfirmationRequired': True}}, unconfirmed))]
        cases += [(None, {'provenance': synthetic}, kind), (None, {'provenance': denied}, unconfirmed),
                  (None, {'provenance': {'basis': {'source': 'reconstructed_twin'}}}, vault.TWIN_REFUSAL)]
        for place, mark, code in cases:
            def damage(section):
                row = section['components'][0]
                (row[place] if place else row).update(mark)

            with self.subTest(place=place, mark=mark):
                self.assert_code(code, self.natural_gate, damage)

    def test_marks_at_any_depth_keep_the_priority_order(self):
        base = {'humanConfirmed': True, 'keyKind': 'natural-partial'}
        marks = [  # each one is refused before all that follow it
            ({'champion': {'provenance': {'keyKind': 'reconstructed_twin'}}}, vault.TWIN_REFUSAL),
            ({'provenance': {'basis': {'provenance': 'synthetic'}}}, vault.SYNTHETIC_REFUSAL),
            ({'defects': [{'grade': {'humanConfirmed': False}}]}, 'natural_key_unconfirmed'),
            ({'metrics': {'keyKind': 'other'}}, 'natural_key_kind_invalid'),
        ]
        for first, (_, code) in enumerate(marks):
            rows = [mark for mark, _ in marks[first:]]
            for ordered in (rows, rows[::-1]):
                with self.subTest(code=code, ordered=ordered):
                    self.assertEqual(vault._natural_key_refusal(base, ordered), code)
                    self.assertEqual(vault._natural_key_refusal({**base, 'nested': ordered}), code)

    def test_only_provenance_text_names_a_source(self):
        base = {'humanConfirmed': True, 'keyKind': 'natural-partial'}
        quoted = {'quote': 'synthetic', 'tags': ['reconstructed_twin']}
        self.assertIsNone(vault._natural_key_refusal(base, [{'defects': [quoted]}]))
        for shared in ({'quote': quoted, 'provenance': quoted}, {'provenance': quoted, 'quote': quoted}):
            self.assertEqual(vault._natural_key_refusal(base, [shared]), vault.TWIN_REFUSAL)
        looped = {'quote': 'synthetic'}
        looped['self'] = [looped]
        self.assertIsNone(vault._natural_key_refusal(base, [looped]))

    def g3(self, count, sealed=None, alpha=0.025, **control):
        manifest = self.manifest()
        manifest['controlSpec'] = {**manifest['controlSpec'], 'requiredSyntheticCleanComponents': self.control[:count],
                                   **control}
        sealed = sealed or self.sealed()
        sealed['controls']['syntheticClean'] = sealed['controls']['syntheticClean'][:count]
        return vault._gate_g3(sealed, manifest, alpha)

    def test_clean_controls_use_the_exact_upper_limit(self):
        passed = self.g3(72)
        self.assertTrue(passed['passed'])
        self.assertAlmostEqual(passed['tests']['syntheticCleanAbsolute']['upperBound'], 0.04994, places=5)
        self.assertFalse(self.g3(29)['tests']['syntheticCleanAbsolute']['passed'])

    def test_missing_or_non_finite_flag_counts_never_become_zero(self):
        for value in (None, float('nan'), float('inf'), -1, 'absent'):
            for arm in ('champion', 'challenger'):
                sealed = self.sealed()
                sealed['controls']['syntheticClean'][0][arm] = {} if value == 'absent' else {'cleanFlagCount': value}
                with self.subTest(value=value, arm=arm):
                    self.assert_code('incomplete_control', self.g3, 72, sealed)

    def test_real_original_controls_are_judged_separately(self):
        required = {'requiredRealOriginalComponents': self.control[:100]}
        self.assert_code('incomplete_control', self.g3, 72, None, 0.025, **required)
        sealed = self.sealed()
        sealed['controls']['realOriginal'] = self.arms(self.control[:100], 'cleanFlagCount', 3, 3)
        self.assertTrue(self.g3(72, sealed, **required)['passed'])
        sealed = self.sealed()
        sealed['controls']['realOriginal'] = self.arms(self.control[:100], 'cleanFlagCount', 3, 4)
        self.assertEqual(self.g3(72, sealed, **required)['reason'], 'not_shown:realOriginalRelative')


class MonitorTests(unittest.TestCase):
    def test_full_history_is_kept_and_split_batches_agree(self):
        settings = {'alpha': 0.05, 'null_mean': -0.10}
        state = None
        for _ in range(60):
            state = vault.update_betting_monitor(state, [-0.25] * 20, **settings)
        self.assertEqual(state['observations'], [-0.25] * 1200)
        self.assertTrue(state['alarmed'])
        self.assertEqual(state, vault.update_betting_monitor(None, [-0.25] * 1200, **settings))
        self.assertLess(state['anytimeUpperBound'], -0.10)

    def test_direction_selects_the_bound_and_early_streams_do_not_alarm(self):
        decline = vault.update_betting_monitor(None, [-0.25] * 20, null_mean=-0.10, alpha=0.05)
        self.assertAlmostEqual(decline['eValue'], 2.816, places=3)
        self.assertFalse(decline['alarmed'])
        self.assertNotIn('anytimeLowerBound', decline)
        gain = vault.update_betting_monitor(None, [-1.0], null_mean=0.0, alpha=0.05, direction='greater')
        self.assertEqual(gain['anytimeLowerBound'], -1.0)
        empty = vault.update_betting_monitor(None, [], null_mean=0.0, alpha=0.05)
        self.assertEqual((empty['eValue'], empty['anytimeUpperBound']), (1.0, 1.0))

    def test_settings_cannot_change_mid_stream(self):
        state = vault.update_betting_monitor(None, [0.1], null_mean=0.0, alpha=0.05)
        with self.assertRaises(vault.VaultError):
            vault.update_betting_monitor(state, [0.1], null_mean=0.0, alpha=0.2)


class CommandLineTests(VaultCase):
    def write(self, name, document) -> str:
        path = self.root / name
        path.write_text(json.dumps(document), encoding='utf-8')
        return str(path)

    def run_cli(self, *argv) -> tuple[int, str, str]:
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = vault.main([str(item) for item in argv])
        return code, out.getvalue(), err.getvalue()

    def challenge(self, name, sealed):
        manifest = self.manifest(name)
        files = [
            '--vault', self.vault, '--manifest', self.write(f'{name}.json', manifest),
            '--split', self.root / 'split.json',
        ]
        code, out, _ = self.run_cli('register-manifest', *files)
        self.assertEqual((code, json.loads(out)['manifestHash']), (0, vault.canonical_hash(manifest)))
        binding = self.write('binding.json', self.binding(manifest, sealed))
        return ['evaluate-challenge', *map(str, files), '--binding', binding,
                '--sealed-results', str(self.root / 'sealed.json')]

    def test_operator_flow_prints_one_bit(self):
        works = self.write('works.json', self.registry['works'])
        self.assertEqual(self.run_cli('split-assign', '--works', works, '--out', self.root / 'split.json')[0], 0)
        self.assertEqual(self.run_cli('split-check', '--registry', self.root / 'split.json')[0], 0)
        self.assertEqual(
            self.run_cli('init-vault', '--vault', self.vault, '--spec', self.write('spec.json', self.spec))[0], 0)
        failing = self.sealed()
        failing['synthetic']['components'].pop()
        audit_path = self.root / 'audit.jsonl'
        outputs = []
        for name, sealed in (('ch-1', failing), ('ch-2', self.sealed())):
            argv = [*self.challenge(name, sealed), '--audit-out', str(audit_path)]
            process = subprocess.run([sys.executable, str(CLI_PATH), *argv], capture_output=True, check=False)
            self.assertEqual((process.returncode, process.stderr), (0, b''))
            outputs.append(json.loads(process.stdout))
        self.assertEqual([set(item) for item in outputs], [{'schema', 'epochId', 'challengeId', 'decision'}] * 2)
        self.assertEqual([item['decision'] for item in outputs], ['NOT', 'PROMOTE'])
        audits = [json.loads(line) for line in audit_path.read_text(encoding='utf-8').splitlines()]
        self.assertEqual(audits[0]['gates']['G1']['reason'], 'incomplete_synthetic')
        self.assertEqual(audits[1]['decision'], 'PROMOTE')

    def test_unreadable_input_is_a_plain_not_and_a_bad_audit_path_spends_nothing(self):
        vault.init_vault(self.vault, self.spec)
        self.write('split.json', self.registry)
        argv = self.challenge('ch-1', self.sealed())
        refused = {'schema': vault.DECISION_SCHEMA, 'epochId': 'e1', 'challengeId': 'ch-1', 'decision': 'NOT'}
        bad_audit = [*argv, '--audit-out', str(self.root / 'missing' / 'audit.jsonl')]
        code, out, err = self.run_cli(*bad_audit)
        self.assertEqual((code, json.loads(out), err), (0, refused, ''))
        process = subprocess.run([sys.executable, str(CLI_PATH), *bad_audit], capture_output=True, check=False)
        self.assertEqual((process.returncode, json.loads(process.stdout), process.stderr), (0, refused, b''))
        self.assertEqual((self.counters(), self.state()['registeredManifests']['ch-1']['consumed']), ((0, 0, 0), False))
        absent = str(self.root / 'absent.json')
        bad_audit[bad_audit.index('--manifest') + 1] = absent
        self.assertEqual(json.loads(self.run_cli(*bad_audit)[1]), refused)
        bad_audit[bad_audit.index('--binding') + 1] = absent
        self.assertEqual(json.loads(self.run_cli(*bad_audit)[1]), {**refused, 'epochId': None, 'challengeId': None})
        argv[argv.index('--binding') + 1] = str(self.root / 'absent.json')
        code, out, err = self.run_cli(*argv)
        self.assertEqual((code, json.loads(out)['decision'], err), (0, 'NOT', ''))
        with self.assertRaises(SystemExit) as caught:
            self.run_cli('evaluate-challenge')
        self.assertEqual(caught.exception.code, 2)

    def test_a_failed_audit_write_keeps_the_public_contract(self):
        vault.init_vault(self.vault, self.spec)
        self.write('split.json', self.registry)
        argv = self.challenge('ch-1', self.sealed())

        def full_disk(descriptor, *_, **__):
            os.close(descriptor)
            raise OSError('SECRET_PATH')

        with mock.patch.object(vault.os, 'fdopen', full_disk):
            code, out, err = self.run_cli(*argv, '--audit-out', self.root / 'audit.jsonl')
        self.assertEqual((code, json.loads(out)['decision'], err), (0, 'PROMOTE', ''))

    def test_monitor_stream_appends_to_its_state_file(self):
        observations, state = self.write('obs.json', [-0.25] * 20), self.root / 'monitor.json'
        argv = ['monitor-stream', '--state', state, '--observations', observations, '--null-mean', '-0.1', '--alpha', '0.05']
        self.assertEqual(self.run_cli(*argv)[0], 0)
        code, out, _ = self.run_cli(*argv)
        self.assertEqual((code, json.loads(out)['observations']), (0, 40))
        self.write('obs.json', [2])
        self.assertEqual(self.run_cli(*argv)[0], 2)
        self.assertEqual(len(json.loads(state.read_text(encoding='utf-8'))['observations']), 40)

    def test_functions_stay_within_ccn_15(self):
        for path in (CLI_PATH, Path(__file__)):
            process = subprocess.run([sys.executable, str(PY_CCN_PATH)], capture_output=True, check=True,
                                     input=path.read_bytes())
            self.assertEqual([item['id'] for item in json.loads(process.stdout) if item['ccn'] > 15], [])


if __name__ == '__main__':
    unittest.main()
