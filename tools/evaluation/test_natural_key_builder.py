"""Offline checks for natural answer keys, clean controls and pair scoring."""
from __future__ import annotations

import contextlib
import hashlib
import io
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

EVAL_DIR = Path(__file__).resolve().parent
if str(EVAL_DIR) not in sys.path:
    sys.path.insert(0, str(EVAL_DIR))

import natural_key_builder as nk  # noqa: E402
from hosted_runtime.grade_service import _validate_inputs  # noqa: E402
from leak_dependence import mcnemar_exact, wilson_interval  # noqa: E402

SHA_A, SHA_B, SHA_C = 'a' * 64, 'b' * 64, 'c' * 64
PAGES = ['Abstract. We report recall.', 'Table 2 Ablation. Baseline recall was 0.54 on the test set. n = 10.54']


def candidate(**extra):
    return {'defectId': 'E1', 'page': 2, 'locationLabel': 'Table 2', 'before': '0.54', 'after': '0.45',
            'quote': 'Baseline recall was 0.54 on the test set', 'findingType': 'D1', **extra}


def spot_row(**extra):
    return {'title': 'Paper One', 'paper_category': 'Physics', 'error_category': 'Equation / proof',
            'error_location': 'Equation 6', 'error_severity': 'errata',
            'error_annotation': 'Equation 6 uses real arithmetic.', **extra}


def signal(page, excerpt, kind='p_value_mismatch', family='D1'):
    return {'family': family, 'kind': kind, 'pageIndex': page, 'excerpt': excerpt}


def finding(quote, **extra):
    return {'id': 'F-1', 'page': 2, 'quote': quote, 'verdictLabel': '아님', **extra}


class FromSpotTests(unittest.TestCase):
    def test_published_rows_group_into_one_key_per_paper(self):
        report = nk.convert_spot([spot_row(), spot_row(error_category='Figure duplication', error_location='Fig 3')])
        key = report['keys']['Paper One']
        self.assertEqual([d['defectId'] for d in key['defects']], ['N1', 'N2'])
        self.assertEqual([d['findingType'] for d in key['defects']], ['MATH', 'D4-2'])
        self.assertEqual([d['surface'] for d in key['defects']], ['prose', 'figure'])
        self.assertEqual((key['keyKind'], key['keyVersion']), ('natural-partial', 'v1'))
        self.assertEqual(key['source'], {'dataset': 'SPOT', 'confirmedBy': 'SPOT errata'})
        self.assertIn('Equation 6', key['defects'][0]['hitCriteria'])
        self.assertIn('real arithmetic', key['defects'][0]['hitCriteria'])
        self.assertIn('sensor_not_run', key['defects'][0]['difficultyReasons'])
        _validate_inputs(key, [])

    def test_criteria_name_value_and_direction_and_keep_supplied_text(self):
        key = nk.convert_spot_record({'title': 'P', 'errors': [
            candidate(), candidate(defectId='E2', hitCriteria='given')]})
        criteria = key['defects'][0]['hitCriteria']
        for part in ('Table 2', "'0.54'", "'0.45'", '크게'):
            self.assertIn(part, criteria)
        self.assertEqual(key['defects'][1]['hitCriteria'], 'given')

    def test_undetectable_errors_leave_the_defects(self):
        rows = [spot_row(), spot_row(detectability='none'), spot_row(title='Paper Two', detectability='none')]
        report = nk.convert_spot(rows)
        self.assertEqual(report['skippedNoPositiveDefects'], ['Paper Two'])
        key = report['keys']['Paper One']
        self.assertEqual(len(key['defects']), 1)
        self.assertEqual(key['excludedOriginalIssues'], [{
            'id': 'N2', 'page': None, 'location': 'Equation 6', 'quote': '',
            'detail': 'Equation 6 uses real arithmetic.'}])

    def test_repeated_defect_ids_and_unknown_detectability_are_errors(self):
        with self.assertRaisesRegex(ValueError, 'duplicate defectId'):
            nk.convert_spot([spot_row(id='x'), spot_row(id='x')])
        with self.assertRaisesRegex(ValueError, 'detectability'):
            nk.convert_spot([spot_row(detectability='maybe')])


class VerifyCandidateTests(unittest.TestCase):
    def verify(self, *items, pages=PAGES, signals=()):
        return nk.verify_candidates(list(items), pages, sensor_signals=list(signals), paper={'fileHash': SHA_A})

    def test_unique_value_survives_and_is_not_confused_with_longer_numbers(self):
        report = self.verify(candidate())
        self.assertEqual(report['key']['defects'][0]['page'], 2)
        self.assertEqual(report['rejected'], [])
        self.assertEqual(report['key']['paper'], {'fileHash': SHA_A, 'dataset': 'erratum'})

    def test_page_is_located_when_omitted(self):
        report = self.verify(candidate(page=None))
        self.assertEqual(report['key']['defects'][0]['page'], 2)

    def test_rejections(self):
        cases = [
            (candidate(), ['', 'recall 0.54 and 0.54'], 'before_ambiguous'),
            (candidate(page=None), ['0.54', '0.54'], 'before_ambiguous'),
            (candidate(), ['0.54', 'nothing here'], 'before_missing'),
            (candidate(page=9), PAGES, 'before_missing'),
            (candidate(before=''), ['', 'nothing here'], 'before_missing'),
        ]
        for item, pages, reason in cases:
            with self.subTest(reason=reason, pages=pages):
                report = self.verify(item, pages=pages)
                self.assertIsNone(report['key'])
                self.assertEqual(report['rejected'][0]['reason'], reason)
                self.assertEqual(report['skippedNoPositiveDefects'], [SHA_A])

    def test_already_corrected(self):
        report = self.verify(candidate(), pages=['', 'recall was 0.45'])
        self.assertEqual(report['alreadyCorrected'][0]['reason'], 'already_corrected')
        self.assertEqual(report['rejected'], [])

    def test_before_inside_after_is_recognised_as_corrected(self):
        item = candidate(before='improved', after='not improved')
        self.assertTrue(self.verify(item, pages=['', 'It was not improved.'])['alreadyCorrected'])
        self.assertTrue(self.verify(item, pages=['', 'It was improved.'])['key'])

    def test_line_breaks_and_typographic_minus_match(self):
        item = candidate(before='slope of -0.3 units')
        for text in ('a slope of\n−0.3 units', 'a slope of − 0.3 units'):
            self.assertTrue(self.verify(item, pages=['', text])['key'], text)

    def test_a_positive_value_is_not_found_in_a_negative_one(self):
        for text in ('the effect was −0.23 here', 'the effect was − 0.23 here', 'β = - 0.23'):
            report = self.verify(candidate(before='0.23'), pages=['', text])
            self.assertEqual(report['rejected'][0]['reason'], 'before_missing', text)
        self.assertTrue(self.verify(candidate(before='0.23'), pages=['', 'the effect was 0.23 here'])['key'])

    def test_direction_compares_percent_and_fraction_exactly(self):
        for before, after, word in (('54%', '0.54', ''), ('0.7%', '0.007', ''), ('0.007', '0.7%', ''), ('54%', '45%', '크게'),
                                    ('0.4', '54%', '작게'), ('1,200', '1,100', '크게'), ('n = 4', '5', '')):
            self.assertEqual(word in nk._direction(before, after) if word else nk._direction(before, after),
                             True if word else '', (before, after))

    def test_item_id_and_paper_hash_are_kept_when_given(self):
        first, second = self.verify(candidate(itemId='tbl-2', paperHash=SHA_A),
                                    candidate(defectId='E2'))['key']['defects']
        self.assertEqual((first['itemId'], first['paperHash']), ('tbl-2', SHA_A))
        self.assertFalse({'itemId', 'paperHash'} & set(second))

    def test_detectability_routing(self):
        report = self.verify(candidate(detectability='external'),
                             candidate(defectId='E2', detectability='none'),
                             candidate(defectId='E3', before='', detectability='none', rationale='raw data lost'))
        self.assertEqual([d['defectId'] for d in report['key']['defects']], ['E1'])
        self.assertEqual([d['id'] for d in report['key']['excludedOriginalIssues']], ['E2', 'E3'])

    def test_surface(self):
        for label, surface in (('표 3', 'table'), ('Fig2d', 'figure'), ('그림 1', 'figure'), ('참고문헌 4', 'citation'),
                               ('Appendix B', 'supplement'), ('보충 자료', 'supplement'), ('Methods', 'prose')):
            self.assertEqual(nk.infer_surface('', label), surface, label)
        self.assertEqual(nk.infer_surface('prose', 'Table 1'), 'prose')

    def test_distance_levels(self):
        prose = {'locationLabel': 'Results'}
        quoted = 'Baseline recall was 0.54 on the test set'
        arithmetic = {**signal(1, 'Total: total=9 vs sum=8', kind='table_sum_mismatch'), 'itemId': 'tbl-2'}
        table = {'itemId': 'tbl-2'}
        cases = [
            (prose, [signal(1, quoted)], 'L1', 'single_oracle_hit'),
            (prose, [signal(None, 'recall was 0.54')], 'L1', 'single_oracle_hit'),
            (table, [arithmetic], 'L2', 'numeric_recomputation_across_rows_columns'),
            ({'itemId': 'tbl-3'}, [arithmetic], 'L3', 'cross_surface_no_static_signal'),
            ({}, [{**arithmetic, 'itemId': ''}], 'L3', 'cross_surface_no_static_signal'),
            (table, [{**arithmetic, 'pageIndex': 0}], 'L3', 'cross_surface_no_static_signal'),
            (prose, [signal(1, quoted), signal(1, '0.54')], 'L2', 'multiple_layer0_signals'),
            ({}, [signal(1, quoted)], 'L3', 'cross_surface_reasoning_required'),
            (prose, [signal(1, 'unrelated on this page'), signal(1, 'was')], 'L4', 'no_layer0_signal_fired'),
            (prose, [signal(0, quoted)], 'L4', 'no_layer0_signal_fired'),
            ({'findingType': 'D3'}, [signal(1, quoted)], 'L4', 'no_layer0_detector_for_D3'),
        ]
        for extra, signals, level, reason in cases:
            with self.subTest(level=level, reason=reason):
                defect = self.verify(candidate(**extra), signals=signals)['key']['defects'][0]
                self.assertEqual((defect['difficulty'], defect['difficultyReasons']), (level, [reason]))

    def test_error_pdf_runs_the_sensor_and_binds_the_hash(self):
        import pymupdf
        doc = pymupdf.open()
        doc.new_page().insert_text((72, 72), 'Introduction')
        doc.new_page().insert_text((72, 72), 'The paired contrast was t(38) = 1.10, p = 0.004 in the primary analysis.')
        raw = doc.tobytes()
        item = candidate(locationLabel='Results', before='p = 0.004', after='p = 0.278', quote='')
        report = nk.verify_candidates_pdf([item], raw)
        self.assertEqual(report['key']['paper']['fileHash'], hashlib.sha256(raw).hexdigest())
        defect = report['key']['defects'][0]
        self.assertEqual((defect['difficulty'], defect['difficultyReasons']), ('L1', ['single_oracle_hit']))
        with self.assertRaisesRegex(ValueError, 'candidates name paper'):
            nk.verify_candidates_pdf({'paper': {'fileHash': SHA_A}, 'candidates': [item]}, raw)


def text_pdf(*items, table=()):
    import pymupdf
    doc = pymupdf.open()
    page = doc.new_page(width=595, height=842)
    for x, y, text in items:
        page.insert_text((x, y), text, fontsize=11)
    for row, cells in enumerate(table):
        for column, text in enumerate(cells):
            box = pymupdf.Rect(60 + 100 * column, 300 + 20 * row, 160 + 100 * column, 320 + 20 * row)
            page.draw_rect(box)
            page.insert_text((box.x0 + 5, box.y1 - 6), text, fontsize=10)
    raw = doc.tobytes()
    doc.close()
    return raw


class PageSegmentTests(unittest.TestCase):
    COLUMNS = ((48, 100, 'The primary value'), (320, 100, 'Other group 2'), (48, 114, 'was 0.23.'), (320, 114, 'was 0.25.'))

    def status(self, raw, before, after=''):
        report = nk.verify_candidates_pdf([candidate(page=1, before=before, after=after, quote='')], raw, sensor_signals=[])
        return 'kept' if report['key'] else (report['rejected'] or report['alreadyCorrected'])[0]['reason']

    def test_columns_are_read_one_at_a_time(self):
        raw = text_pdf(*self.COLUMNS)
        self.assertEqual(nk.pdf_page_segments(raw), [['The primary value\nwas 0.23.', 'Other group 2\nwas 0.25.']])
        self.assertEqual(self.status(raw, 'The primary value was 0.23.'), 'kept')
        self.assertEqual(self.status(raw, 'Other group 2 was 0.25.'), 'kept')
        for crossed in ('Other group 2 was 0.23.', 'The primary value Other group 2'):
            self.assertEqual(self.status(raw, crossed), 'before_missing')

    def test_one_line_with_spans_of_both_columns_is_cut(self):
        line = {'bbox': (48, 100, 400, 112), 'spans': [{'text': 'left text', 'bbox': (48, 100, 280, 112)}, {'text': 'right text', 'bbox': (320, 100, 400, 112)}]}
        self.assertEqual([text for _box, text in nk._column_pieces(line, 595)], ['left text', 'right text'])
        line['spans'][1]['bbox'] = (290, 100, 400, 112)
        self.assertEqual(len(nk._column_pieces(line, 595)), 1)

    def test_single_column_text_stays_whole(self):
        raw = text_pdf((48, 60, 'A paragraph line that is long enough to cross the middle of this page and'), (48, 74, 'ends with an inter-'), (48, 88, 'action of 0.77.'))
        self.assertEqual(self.status(raw, 'page and ends with an interaction of 0.77'), 'kept')

    def test_table_cells_are_separate_and_counted_once(self):
        raw = text_pdf((60, 100, 'Table 1 reports recall.'), table=(('Model', 'Recall', 'N'), ('Base', '0.54', '120'), ('New', '0.61', '118')))
        self.assertEqual(nk.pdf_page_segments(raw)[0][1:], ['Model', 'Recall', 'N', 'Base', '0.54', '120', 'New', '0.61', '118'])
        self.assertEqual(self.status(raw, '0.54', '0.45'), 'kept')
        self.assertEqual(self.status(raw, 'Base 0.54'), 'before_missing')

    def test_segments_are_independent_in_every_status(self):
        pages = [['recall was', '0.54'], ['0.45 here']]
        for before, after, expected in (('0.54', '0.45', ('kept', 1)), ('was 0.54', '', ('before_missing', None)), ('0.99', '0.45', ('already_corrected', None))):
            self.assertEqual(nk.locate_before({'before': before, 'after': after, 'page': None}, pages), expected)

    def test_a_pdf_with_its_own_notice_gives_no_key(self):
        own = {'normTitles': ['A study of recall'], 'authorSurnames': ['Lee'], 'noticeDois': ['10.1234/notice']}
        body = ((48, 60, 'A study of recall'), (48, 80, 'Lee K'), (48, 100, 'Recall was 0.54.'))
        cited = (*body, (48, 200, 'References'), (48, 220, '1. Lee K. Erratum: Another paper. J Test. 2019.'))
        for lines, contaminated in ((cited, False), ((*cited, (48, 400, 'Correction'), (48, 420, 'Recall of 0.54 should read 0.45.')), True),
                                    ((*body, (48, 300, 'https://doi.org/10.1234/notice')), True)):
            report = nk.verify_candidates_pdf([candidate(page=1, quote='')], text_pdf(*lines), sensor_signals=[], self_identity=own)
            self.assertEqual((report.get('contaminatedInput', False), report['key'] is None), (contaminated, contaminated))


class CleanControlTests(unittest.TestCase):
    def test_key_shape_is_accepted_by_the_grader(self):
        keys = nk.make_clean_control_keys([SHA_A.upper(), SHA_A, SHA_B], 'real-original', [SHA_C])
        self.assertEqual(keys[0], {'cleanControl': True, 'controlTier': 'real-original',
                                   'paper': {'fileHash': SHA_A}, 'defects': []})
        self.assertEqual(len(keys), 2)
        _validate_inputs(keys[0], [])

    def test_rejections(self):
        for tier in ('corrected-pair', 'other'):
            with self.assertRaisesRegex(ValueError, 'pair-diff' if tier == 'corrected-pair' else 'controlTier'):
                nk.make_clean_control_keys([SHA_A], tier)
        with self.assertRaisesRegex(ValueError, SHA_B):
            nk.make_clean_control_keys([SHA_A, SHA_B], 'synthetic-clean', {SHA_B.upper()})
        with self.assertRaisesRegex(ValueError, 'SHA-256'):
            nk.make_clean_control_keys(['abc'], 'real-original')

    def test_red_manifest_keeps_the_unedited_source_usable(self):
        ledger = {'sourceSha256': SHA_A, 'fileHash': SHA_A, 'blindPdfSha256': SHA_B, 'defects': []}
        self.assertEqual(nk.red_manifest_hashes(ledger), {SHA_B})
        self.assertEqual(nk.red_manifest_hashes([SHA_B, SHA_C]), {SHA_B, SHA_C})
        with self.assertRaisesRegex(ValueError, 'no edited PDF hash'):
            nk.red_manifest_hashes({'sourceSha256': SHA_A})


class PairDiffTests(unittest.TestCase):
    KEY = {'defects': [candidate()]}
    HIT = finding('Baseline recall was 0.54 on the test set')

    def outcome(self, errors, corrections, key=None):
        row = nk.score_pair_diff(key or self.KEY, errors, corrections)['defects'][0]
        return row['errorFlagged'], row['correctedFlagged']

    def test_error_only_detection(self):
        report = nk.score_pair_diff(self.KEY, [self.HIT], [])
        self.assertTrue(report['defects'][0]['pairDetected'])
        self.assertEqual(report['error_only'], 1)
        self.assertEqual(report['mcnemar'], mcnemar_exact(1, 0))
        self.assertEqual(report['wilson95'], wilson_interval(1, 1))

    def test_shared_run_ids_do_not_link_unrelated_findings(self):
        self.assertEqual(self.outcome([self.HIT], [finding('Funding statement is absent')]), (True, False))
        self.assertEqual(self.outcome([finding('Funding statement is absent')], []), (False, False))

    def test_shotgun_finding_on_the_corrected_pdf_cancels(self):
        cases = {
            'after': finding('0.45'),
            'sentence': finding('Baseline recall was 0.45 on the test set'),
            'anchor': finding('recall on the test set'),
        }
        for name, item in cases.items():
            with self.subTest(name):
                report = nk.score_pair_diff(self.KEY, [self.HIT], [item])
                self.assertTrue(report['defects'][0]['cancelledOut'])
                self.assertEqual((report['error_only'], report['both']), (0, 1))

    def test_labels_short_quotes_and_longer_numbers_match_neither_side(self):
        for item in (finding('Every value here looks off', locationLabel='Table 2'), finding('Table 2 Ablation'),
                     finding('was'), finding('Baseline recall was'), finding('10.45'), finding('10.54')):
            with self.subTest(item['quote']):
                self.assertEqual(self.outcome([item], [item]), (False, False))

    def test_both_sides_use_the_same_rule(self):
        item = finding('recall on the test set')
        self.assertEqual(self.outcome([item], [item]), (True, True))
        self.assertEqual(self.outcome([finding('it was 0.54')], [finding('it was 0.45')]), (True, True))
        self.assertEqual(self.outcome([finding('it was 0.45')], [finding('it was 0.54')]), (False, False))
        no_value = {'defects': [candidate(before='', after='', quote='p = 0.004')]}
        self.assertEqual(self.outcome([finding('p = 0.004')], [finding('so p = 0.004')], no_value), (True, True))

    def test_short_values_match_literally(self):
        key = {'defects': [candidate(before='p = 0.004', after='p = 0.278', quote='')]}
        self.assertEqual(self.outcome([finding('p = 0.04')], [], key), (False, False))
        self.assertEqual(self.outcome([finding('was p = 0.004.')], [finding('p = 0.0278')], key), (True, False))

    def test_pages_are_compared_zero_based(self):
        quote = self.HIT['quote']
        self.assertEqual(self.outcome([{'pageIndex': 1, 'quote': quote}], []), (True, False))
        self.assertEqual(self.outcome([{'pageIndex': 2, 'quote': quote}], []), (False, False))
        self.assertEqual(self.outcome([{'page': 1, 'quote': quote}], []), (False, False))
        self.assertEqual(self.outcome([{'quote': quote}], []), (True, False))

    def test_findings_that_confirm_the_text_are_not_flags(self):
        self.assertEqual(self.outcome([finding(self.HIT['quote'], verdictLabel='맞음')], []), (False, False))

    def test_aggregate_counts(self):
        words = ('alpha', 'bravo', 'delta', 'gamma')
        key = {'defects': [{'defectId': word, 'page': None, 'before': f'{word} mortality 11', 'after': f'{word} mortality 12'}
                           for word in words]}
        report = nk.score_pair_diff(
            key, [{'quote': 'alpha mortality 11'}, {'quote': 'bravo mortality 11'}],
            [{'quote': 'bravo mortality 12'}, {'quote': 'delta mortality 12'}])
        self.assertEqual([report[name] for name in ('error_only', 'corrected_only', 'both', 'neither')], [1, 1, 1, 1])
        self.assertEqual(report['mcnemar'], mcnemar_exact(1, 1))
        self.assertEqual(report['wilson95'], wilson_interval(1, 4))

    def test_findings_known_only_from_newer_registry_records_are_split_off(self):
        newer, paper = {'postPublicationSource': True, 'quote': 'registry'}, {'quote': 'Baseline recall was 0.54'}
        cases = [({}, 1), ({'postPublicationSource': True}, 0), ({'evidence': [newer]}, 0), ({'evidence': [newer, paper]}, 1),
                 ({'postPublicationSource': True, 'evidence': [paper]}, 1)]
        for extra, kept in cases:
            with self.subTest(extra=extra):
                report = nk.score_pair_diff({**self.KEY, 'paperHash': SHA_A}, [{**self.HIT, **extra}], [])
                self.assertEqual((report['error_only'], report['withoutPostPublication']['error_only']), (1, kept))
                corpus = nk.score_pair_diff_corpus([report])
                self.assertEqual((corpus['pairDetectedRate'], corpus['excludingPostPublicationRegistry']['pairDetectedRate']), (1.0, float(kept)))

    def test_empty_key_and_unmatchable_defect(self):
        self.assertIsNone(nk.score_pair_diff({'defects': []}, [], [])['wilson95'])
        with self.assertRaisesRegex(ValueError, 'verify-candidates'):
            nk.score_pair_diff({'defects': [{'defectId': 'N1'}]}, [], [])


class PairDiffCorpusTests(unittest.TestCase):
    @staticmethod
    def report(paper_hash, hits, total):
        key = {'paper': {'fileHash': paper_hash}, 'defects': [
            candidate(defectId=f'E{n}', before=f'{n}.54', after=f'{n}.45', quote='') for n in range(1, total + 1)]}
        return nk.score_pair_diff(key, [finding(f'{n}.54') for n in range(1, hits + 1)], [])

    def test_papers_are_the_resampling_unit(self):
        reports = [self.report(SHA_A, 4, 4), self.report(SHA_B, 0, 4), self.report(SHA_C, 1, 2)]
        self.assertEqual([report['paperHash'] for report in reports], [SHA_A, SHA_B, SHA_C])
        corpus = nk.score_pair_diff_corpus(reports)
        self.assertEqual((corpus['paperCount'], corpus['total'], corpus['error_only'], corpus['pairDetectedRate']), (3, 10, 5, 0.5))
        low, high = corpus['paperClusterCi95']
        self.assertEqual((low, high), (0.0, 1.0))
        self.assertEqual(nk.score_pair_diff_corpus(reports[::-1]), corpus)
        wrapped = [{'paperHash': report['paperHash'], 'report': {**report, 'paperHash': None}} for report in reports]
        self.assertEqual(nk.score_pair_diff_corpus(wrapped), corpus)

    def test_one_paper_has_no_interval_and_a_report_needs_its_paper(self):
        one = nk.score_pair_diff_corpus([self.report(SHA_A, 1, 2), self.report(SHA_A, 2, 2)])
        self.assertEqual((one['paperCount'], one['total'], one['paperClusterCi95']), (1, 4, None))
        self.assertIsNone(nk.score_pair_diff_corpus([])['pairDetectedRate'])
        with self.assertRaisesRegex(ValueError, 'paperHash'):
            nk.score_pair_diff_corpus([nk.score_pair_diff(PairDiffTests.KEY, [], [])])
        self.assertEqual(nk.score_pair_diff({'paperHash': SHA_B, 'defects': []}, [], [])['paperHash'], SHA_B)


class HandoffTests(unittest.TestCase):
    GOOD = {'admitted': True, 'keyKind': 'natural-partial', 'sealedNaturalEligible': True, 'humanConfirmationRequired': True,
            'humanConfirmed': True, 'sharedRootGroup': 'g1', 'provenance': {'arxiv': 'v1->v2'}}

    def verify(self, document, *items):
        document = {'paper': {'fileHash': SHA_A}, **document, 'candidates': list(items)}
        return nk.verify_candidates(document, PAGES, sensor_signals=[])

    def test_blocked_hunks_never_enter_the_key(self):
        cases = [({'admitted': False}, 'purity_gate_rejected'), ({'keyKind': 'reconstructed_twin'}, 'reconstructed_twin_excluded'),
                 ({'sealedNaturalEligible': False}, 'reconstructed_twin_excluded'),
                 ({'humanConfirmationRequired': True, 'humanConfirmed': False}, 'unconfirmed_candidate')]
        for fields, reason in cases:
            contradiction = {**self.GOOD, 'humanConfirmed': fields.get('humanConfirmed', True)}
            for name, report in (('row', self.verify({}, candidate(**{**self.GOOD, **fields}))),
                                 ('document', self.verify(fields, candidate())),
                                 ('document over row', self.verify(fields, candidate(**contradiction)))):
                with self.subTest(reason=reason, level=name):
                    self.assertIsNone(report['key'])
                    self.assertEqual(report['rejectedHunks'], [{'defectId': 'E1', 'page': 2, 'reason': reason}])
                    self.assertEqual(report['rejected'], [])

    def test_missing_confirmation_blocks(self):
        report = self.verify({'humanConfirmationRequired': True}, candidate())
        self.assertEqual(report['rejectedHunks'][0]['reason'], 'unconfirmed_candidate')
        self.assertTrue(self.verify({'humanConfirmationRequired': True, 'humanConfirmed': True}, candidate())['key'])

    def test_an_explicit_no_on_either_level_wins(self):
        needed = {'humanConfirmationRequired': True}
        cases = [({**needed, 'humanConfirmed': False}, {'humanConfirmed': True}), ({**needed, 'humanConfirmed': True}, {'humanConfirmed': False}),
                 ({'humanConfirmed': True}, {**needed, 'humanConfirmed': False}), ({'humanConfirmed': False}, {'humanConfirmed': True}),
                 ({}, {'humanConfirmed': False}), ({**needed, 'humanConfirmed': None}, {'humanConfirmed': True})]
        for document, row in cases:
            with self.subTest(document=document, row=row):
                report = self.verify(document, candidate(**row))
                self.assertIsNone(report['key'])
                self.assertEqual([item['reason'] for item in report['rejectedHunks']], ['unconfirmed_candidate'])
        self.assertTrue(self.verify({**needed, 'humanConfirmed': True}, candidate(humanConfirmed=True))['key'])

    def test_admitted_hunks_keep_their_origin(self):
        report = self.verify({}, candidate(**self.GOOD), candidate(defectId='E2', admitted=False))
        defect, = report['key']['defects']
        self.assertEqual([defect[name] for name in ('sharedRootGroup', 'provenance', 'humanConfirmed')], ['g1', {'arxiv': 'v1->v2'}, True])
        self.assertEqual([row['defectId'] for row in report['rejectedHunks']], ['E2'])

    def test_plain_errata_are_unchanged(self):
        report = self.verify({}, candidate())
        self.assertNotIn('rejectedHunks', report)
        self.assertFalse({'sharedRootGroup', 'provenance', 'humanConfirmed'} & set(report['key']['defects'][0]))


class BlindedTextTests(unittest.TestCase):
    IDENTITY = {'normTitles': ['power and field effects in efficient sleep'], 'authorSurnames': ['power', 'müller', 'van der berg'],
                'journalNames': ['Nature'], 'dois': ['10.1234/abc.5']}
    FIRST = ('Power and Field Effects\nin Efficient Sleep\nJ. Power, K. Müller and L. van der Berg\nNature, doi:10.1234/abc.5\n'
             'arXiv:2101.00001v2 [q-bio]\nAbstract\nPower was 0.80 in 12345678 trials (PMID: 12345678), NCT01234567.\n'
             'Nature and power matter; Power (80%) fell.')
    LAST = ('As shown by Power et al. and (Power and Kim, 2019), recall was 0.54.\nReferences\n'
            '1. Power J. Sleep. Nature 2019;5:10-12. PMC7654321\nAppendix A\nPower rose by 3.1%.')

    def test_identity_is_masked_and_prose_and_numbers_are_kept(self):
        report = nk.build_blinded_text([self.FIRST, self.LAST], self.IDENTITY)
        self.assertEqual(report['pages'][0], (
            '[REDACTED_TITLE]\nJ. [REDACTED_AUTHOR], K. [REDACTED_AUTHOR] and L. [REDACTED_AUTHOR]\n'
            '[REDACTED_JOURNAL], doi:[REDACTED_ID]\n[REDACTED_ID] [q-bio]\nAbstract\n'
            'Power was 0.80 in 12345678 trials ([REDACTED_ID]), [REDACTED_ID].\nNature and power matter; Power (80%) fell.'))
        self.assertEqual(report['pages'][1], (
            'As shown by [REDACTED_AUTHOR] et al. and ([REDACTED_AUTHOR] and Kim, 2019), recall was 0.54.\nReferences\n'
            '1. [REDACTED_AUTHOR] J. Sleep. [REDACTED_JOURNAL] 2019;5:10-12. [REDACTED_ID]\nAppendix A\nPower rose by 3.1%.'))
        self.assertEqual(report['redactions'], {'TITLE': 1, 'ID': 5, 'AUTHOR': 6, 'JOURNAL': 2})

    def test_segments_keep_their_shape_and_ligatures_match(self):
        pages = [['Power and \ufb01eld effects in e\ufb03cient sleep', 'K. Mu\u0308ller', 'Abstract', 'Mu\u0308ller cells: 0.54'], ['0.45']]
        report = nk.build_blinded_text(pages, self.IDENTITY)
        self.assertEqual(report['pages'], [['[REDACTED_TITLE]', 'K. [REDACTED_AUTHOR]', 'Abstract', 'Mu\u0308ller cells: 0.54'], ['0.45']])

    def test_a_one_word_title_is_masked_only_where_it_is_a_title(self):
        pages = ['Sleep\nJ. Power\nAbstract\nSleep improved recall.']
        self.assertEqual(nk.build_blinded_text(pages, {'normTitles': ['sleep']})['pages'],
                         ['[REDACTED_TITLE]\nJ. Power\nAbstract\nSleep improved recall.'])

    def test_the_author_block_ends_where_the_body_begins(self):
        head = 'Sleep trial\nJ. Power, K. Kim\n1 Department of Physics, Power Institute, Berlin.\nCorrespondence is welcome. Power@example.org'
        masked = ('Sleep trial\nJ. [REDACTED_AUTHOR], K. Kim\n1 Department of Physics, [REDACTED_AUTHOR] Institute, Berlin.\n'
                  'Correspondence is welcome. [REDACTED_AUTHOR]@example.org')
        bodies = [f'{heading}\nPower was 0.80.' for heading in (
            'Methods', 'RESULTS', '1 Methods', '2. Results', '1.Introduction', 'II. EXPERIMENTAL', 'Materials and Methods', 'Experimental Section',
            'Results and Discussion', 'Discussion', 'Conclusion', 'Conclusions:', 'Abstract', 'Summary', 'Background')]
        bodies += ['Results: Power was high', 'Power was 0.80.', 'Power (80%) fell', 'Power = 0.80', 'Power improved in both arms.',
                   'Statistical Power was computed for all trials and the\nmean. Power was 0.80.']
        for body in bodies:
            with self.subTest(body=body):
                pages = [f'{head}\n{body}', '\n'.join([head, body]).splitlines()]
                self.assertEqual(nk.build_blinded_text(pages[:1], self.IDENTITY)['pages'], [f'{masked}\n{body}'])
                self.assertEqual(nk.build_blinded_text(pages[1:], self.IDENTITY)['pages'], [f'{masked}\n{body}'.splitlines()])

    def test_any_numbered_section_heading_ends_the_author_block(self):
        body = 'Power calculations followed the protocol.'
        for heading in ('1. Statistical analysis', '2. Study design', '2. Data', '1.1 Study Design', '1 Statistical analysis', 'II. STUDY DESIGN',
                        'I. Statistical analysis', '1. Clinical characteristics', '1. Study Design, Setting, and Participants'):
            with self.subTest(heading=heading):
                pages = [f'Sleep trial\nJ. Power\n{heading}\n{body}']
                self.assertEqual(nk.build_blinded_text(pages, self.IDENTITY)['pages'], [f'Sleep trial\nJ. [REDACTED_AUTHOR]\n{heading}\n{body}'])

    def test_a_numbered_heading_in_a_pdf_ends_the_author_block(self):
        lines = ['Sleep trial', 'J. Power', '1. Statistical analysis', 'Power calculations followed the protocol.']
        pages = nk.pdf_page_segments(text_pdf(*[(72, 72 + 30 * row, line) for row, line in enumerate(lines)]))
        text = '\n'.join(nk.build_blinded_text(pages, self.IDENTITY)['pages'][0])
        self.assertIn('J. [REDACTED_AUTHOR]', text)
        self.assertIn(lines[-1], text)

    def test_numbered_authors_and_affiliations_in_a_pdf_are_masked(self):
        masked_author = '1. Jane [REDACTED_AUTHOR]'
        cases = [
            (['1. Jane Power', '2. Department of Statistics', 'Abstract', 'Power was 0.80.'],
             [masked_author, '2. Department of Statistics', 'Abstract', 'Power was 0.80.']),
            (['1. Google Research', '2. Power Institute', 'Abstract', 'Power was 0.80.'],
             ['1. Google Research', '2. [REDACTED_AUTHOR] Institute', 'Abstract', 'Power was 0.80.']),
            (['1. Google Research', '2. Mountain View', 'K. Power', 'Abstract', 'Power was 0.80.'],
             ['1. Google Research', '2. Mountain View', 'K. [REDACTED_AUTHOR]', 'Abstract', 'Power was 0.80.'])]
        for lines, expected in cases:
            with self.subTest(lines=lines):
                pages = nk.pdf_page_segments(text_pdf(*[(72, 72 + 30 * row, line) for row, line in enumerate(['Sleep trial', *lines])]))
                text = '\n'.join(nk.build_blinded_text(pages, self.IDENTITY)['pages'][0])
                self.assertEqual(text.split('\n'), ['Sleep trial', *expected])

    def test_numbered_authors_without_an_abstract_do_not_end_the_author_block(self):
        body = '3. Statistical analysis\nPower calculations followed the protocol.'
        for block in ('1. Jane Power\n2. Department of Statistics', '1. Jane POWER\n2. Kim Lee', '1. Google Research\n\n2. Power Institute',
                      '1. Google Research\n2. Mountain View\n3. Power Institute', '1. Google Research\nDepartment of Power, Berlin'):
            with self.subTest(block=block):
                masked = block.replace('Power', '[REDACTED_AUTHOR]').replace('POWER', '[REDACTED_AUTHOR]')
                pages = nk.build_blinded_text([f'Sleep trial\n{block}\n{body}'], self.IDENTITY)['pages']
                self.assertEqual(pages, [f'Sleep trial\n{masked}\n{body}'])
        for text in ('Power calculations followed the medical protocol', 'Power calculations followed the protocol.\n2. Department of Statistics'):
            with self.subTest(text=text):
                page = f'Sleep trial\n1. Statistical analysis\n{text}'
                self.assertEqual(nk.build_blinded_text([page], self.IDENTITY)['pages'], [page])

    def test_a_section_heading_with_a_surname_word_ends_the_author_block(self):
        body = 'Power calculations followed the protocol.'
        for heading in ('1. Power analysis', '2. Power calculations', '1 Power analysis', 'I. Power analysis', '1. Power Analysis', 'II. POWER ANALYSIS',
                        '1. Statistical power', '1. Statistical Power', '1. Sample size and Power', '1. Statistical analysis\n2. Power analysis'):
            for tail in ('', '\n2. Summary of results', '\nSummary'):
                with self.subTest(heading=heading, tail=tail):
                    page = f'Sleep trial\nJ. Power\n{heading}\n{body}{tail}'
                    self.assertEqual(nk.build_blinded_text([page], self.IDENTITY)['pages'], [page.replace('J. Power', 'J. [REDACTED_AUTHOR]')])

    def assert_masked_lines(self, masked):
        """The lines without their masks give the masked lines back, from plain text and from a PDF."""
        lines = [line.replace('[REDACTED_AUTHOR]', 'Power') for line in masked]
        pdf = nk.pdf_page_segments(text_pdf(*[(72, 72 + 30 * row, line) for row, line in enumerate(lines)]))
        for pages in (['\n'.join(lines)], pdf):
            page = nk.build_blinded_text(pages, self.IDENTITY)['pages'][0]
            self.assertEqual((page if isinstance(page, str) else '\n'.join(page)).split('\n'), masked)

    def test_a_title_case_heading_with_a_surname_word_ends_the_author_block(self):
        for heading in ('1. Power and Precision', '1. Power to Detect an Effect', '1. Power of the Test', '1. Power Law', 'II. Power Law',
                        '1. Precision and Power', '1. Effect Sizes\n2. Power and Precision'):
            for body in ('Power calculations followed the protocol.', 'Power calculations followed the protocol that was registered before'):
                for tail in ([], ['2. Summary of results'], ['Summary'], ['Abstract']):
                    with self.subTest(heading=heading, body=body, tail=tail):
                        self.assert_masked_lines(['Sleep trial', 'J. [REDACTED_AUTHOR]', *heading.split('\n'), body, *tail])

    def test_a_numbered_byline_right_above_prose_is_masked(self):
        for line in ('1. Jane Power', '1. J. Power', '1. Power, J.', '1. J. Power and K. Smith'):
            with self.subTest(line=line):
                masked = line.replace('Power', '[REDACTED_AUTHOR]')
                self.assert_masked_lines(['Sleep trial', masked, 'We studied how adults sleep.', '2. Statistical analysis', 'Power calculations followed.'])

    def test_a_numbered_byline_of_several_authors_above_prose_is_masked(self):
        rest = ['We studied how adults sleep.', '2. Statistical analysis', 'Power calculations followed.']
        identity = {**self.IDENTITY, 'authorSurnames': ['Power', 'Smith']}
        masked = ['Sleep trial', '1. Jane [REDACTED_AUTHOR] and Ken [REDACTED_AUTHOR]', *rest]
        lines = ['Sleep trial', '1. Jane Power and Ken Smith', *rest]
        pdf = nk.pdf_page_segments(text_pdf(*[(72, 72 + 30 * row, line) for row, line in enumerate(lines)]))
        self.assertEqual(nk.build_blinded_text(['\n'.join(lines)], identity)['pages'], ['\n'.join(masked)])
        self.assertEqual('\n'.join(nk.build_blinded_text(pdf, identity)['pages'][0]).split('\n'), masked)
        for line in ('1. Jane Power and Ken Smith', '1. Ken Smith and Jane Power', '1. Jane Power & Ken Smith', '1. Jane Power, J. Smith and K. Lee',
                     '1. Jane Power, Ken Smith, and Lee Park', '1. Smith, K. and Power, J.', '1. Ken Smith and V. Power',
                     '1. Jane Power and Lee de la Cruz*'):
            with self.subTest(line=line):
                self.assert_masked_lines(['Sleep trial', line.replace('Power', '[REDACTED_AUTHOR]'), *rest])
        for heading in ('1. Power and Precision', '1. Effect Size and Power', '1. Effect Size and Power Law', '1. Study Design and Test Power',
                        '1. Power to Detect an Effect'):
            with self.subTest(heading=heading):
                self.assert_masked_lines(['Sleep trial', 'J. [REDACTED_AUTHOR]', heading, *rest])

    def test_a_compound_heading_with_a_surname_word_is_no_byline(self):
        rest = ['Power calculations followed the protocol.', '2. Summary of results']
        for heading in ('1. Test Power and Effect Size', '1. Predictive Power and Model Performance', '1. Effect Size and Test Power'):
            for authors in (['J. [REDACTED_AUTHOR]'], ['Jane [REDACTED_AUTHOR]'], []):
                with self.subTest(heading=heading, authors=authors):
                    masked = ['Sleep trial', *authors, heading, *rest]
                    self.assert_masked_lines(masked)
                    page = '\n'.join(masked).replace('[REDACTED_AUTHOR]', 'Power')
                    self.assertEqual(nk.build_blinded_text([page], self.IDENTITY)['redactions']['AUTHOR'], len(authors))

    def test_a_numbered_heading_over_prose_after_the_authors_is_no_byline(self):
        rest = ['Power calculations followed', 'the protocol.', '2. Summary of results']
        for heading in ('1. Explosive Power and Grip Strength', '1. Muscle Power', '1. Effect Sizes\n2. Explosive Power and Grip Strength'):
            with self.subTest(heading=heading):
                self.assert_masked_lines(['Sleep trial', 'J. [REDACTED_AUTHOR]', *heading.split('\n'), *rest])
        # A title that holds the surname lists no author, and neither does a numbered author.
        for above in ('Sleep [REDACTED_AUTHOR]', 'Sleep trial\n1. J. [REDACTED_AUTHOR]'):
            with self.subTest(above=above):
                self.assert_masked_lines([*above.split('\n'), '2. Jane [REDACTED_AUTHOR] and Ken Smith', 'We studied how adults sleep.',
                                          '3. Statistical analysis', *rest[:2]])

    def test_a_known_title_under_the_journal_is_no_author_line(self):
        authors, rest = '1. Jane Power and Ken Smith', ['We studied how adults sleep.', '2. Statistical analysis', 'Power calculations followed.']
        masked = ['1. Jane [REDACTED_AUTHOR] and Ken [REDACTED_AUTHOR]', *rest]

        def blinded(front, line, title, journal='Journal of Sleep Research'):
            identity = {'authorSurnames': ['Power', 'Smith'], 'journalNames': [journal], 'normTitles': [title]}
            lines = [*front, line, *rest]
            pdf = nk.pdf_page_segments(text_pdf(*[(72, 72 + 30 * row, text) for row, text in enumerate(lines)]))
            for pages in (['\n'.join(lines)], pdf):
                report = nk.build_blinded_text(pages, identity)
                page = report['pages'][0]
                yield (page if isinstance(page, str) else '\n'.join(page)).split('\n')[-4:], report['redactions']['AUTHOR']

        for title in ('Sleep Power', 'Muscle Power', 'Measuring Muscle Power', 'Measuring Muscle\nPower', 'Measuring\nMuscle Power',
                      'Measuring Adult\nMuscle Power', 'Sleep Power: a randomized trial'):
            for known in {title, title.partition(':')[0]}:
                with self.subTest(title=title, known=known):
                    front = ['Journal of Sleep Research', *title.split('\n')]
                    self.assertEqual([*blinded(front, authors, known)], [(masked, 2)] * 2)
        with self.subTest('a journal under the title'):
            self.assertEqual([*blinded(['Sleep trial', 'Muscle Power'], authors, 'Sleep trial', 'Muscle Power')], [(masked, 2)] * 2)
        # An author line stays one under a known title, also when the title is a surname or stands in the line.
        heading = '1. Test Power and Effect Size'
        for front, title in ((['Sleep Power', 'J. Power'], 'Sleep Power'), (['Power', 'J. Power'], 'Power'),
                             (['Sleep trial', 'Sleep Power, Jane Power'], 'Sleep Power')):
            with self.subTest(front=front, title=title):
                self.assertEqual([lines for lines, _count in blinded(front, heading, title)], [[heading, *rest]] * 2)

    def test_wrapped_prose_under_a_heading_ends_the_author_block(self):
        for heading in ('1. Power and Precision', '1. Power to Detect an Effect', '1. Precision and Power', '1. Effect Sizes\n2. Power and Precision'):
            for body in ('Power calculations followed\nthe protocol.', 'Power calculations\nfollowed the\nprotocol.'):
                for tail in ('2. Summary of results', 'Abstract', '2. Department of Statistics'):
                    with self.subTest(heading=heading, body=body, tail=tail):
                        self.assert_masked_lines(['Sleep trial', 'J. [REDACTED_AUTHOR]', *f'{heading}\n{body}\n{tail}'.split('\n')])

    def test_prose_further_down_does_not_unmask_a_byline(self):
        prose = 'We studied how adults sleep.'
        for under in ('Kim Lee', 'Visiting scholars\nK. Power', 'Visiting scholars\n', '2. Visiting scholars', 'Visiting scholars\nState University'):
            with self.subTest(under=under):
                page = f'Sleep trial\n1. Power and Smith\n{under}\n{prose}'
                self.assertEqual(nk.build_blinded_text([page], self.IDENTITY)['pages'], [page.replace('Power', '[REDACTED_AUTHOR]')])

    def test_a_place_wrapped_after_a_comma_leaves_the_first_line_prose(self):
        page = 'Sleep trial\n1. Power and Precision\nPower calculations covered every sleep trial in Berlin,\nGermany and followed the protocol.'
        self.assertEqual(nk.build_blinded_text([page], self.IDENTITY)['pages'], [page])

    def test_a_longer_opening_heading_keeps_the_author_block(self):
        for opening in ('1. Introduction and background', '1. Background and objectives', 'Introduction and background', 'I. Introduction to sleep'):
            with self.subTest(opening=opening):
                self.assert_masked_lines(['Sleep trial', '1. Google Research', 'K. [REDACTED_AUTHOR]', opening, 'Power was 0.80.'])

    def test_only_an_opening_heading_opens_a_paper(self):
        for line in ('2. Summary of results', '1. Summary of results', 'Summary statistics were calculated.', 'Background noise was recorded.',
                     'Background medication continued throughout.', '2. Introduction'):
            with self.subTest(line=line):
                self.assertFalse(nk._opens_paper(line))
                self.assert_masked_lines(['Sleep trial', 'J. [REDACTED_AUTHOR]', '1. Statistical analysis', 'Power calculations followed.', line])

    def test_a_numbered_surname_in_a_name_stays_in_the_author_block(self):
        for line in ('1. Jane Power', '1. J. Power', '1. Power, J.', '1. Power*', '1. Power and Smith', '1. Power Institute', '1. Power Jane',
                     '1. Jane Power, visiting scholar', 'I. Power'):
            for tail in ('3. Statistical analysis\nPower calculations followed the protocol.', 'Abstract\nPower was 0.80.'):
                with self.subTest(line=line, tail=tail):
                    head = f'{line}\n2. K. Power'
                    masked = head.replace('Power', '[REDACTED_AUTHOR]')
                    self.assertEqual(nk.build_blinded_text([f'Sleep trial\n{head}\n{tail}'], self.IDENTITY)['pages'],
                                     [f'Sleep trial\n{masked}\n{tail}'])

    def test_a_later_summary_does_not_reopen_the_author_block(self):
        for heading in ('1. Statistical analysis', '1. Study Design'):
            for later in ('2. Summary of results', '2. Summary', 'Summary', 'Summary statistics were computed', '2. Background', 'Abstract'):
                with self.subTest(heading=heading, later=later):
                    body = f'{heading}\nPower calculations followed the protocol.\n{later}'
                    self.assertEqual(nk.build_blinded_text([f'Sleep trial\nJ. Power\n{body}'], self.IDENTITY)['pages'],
                                     [f'Sleep trial\nJ. [REDACTED_AUTHOR]\n{body}'])

    def test_an_opening_heading_keeps_numbered_affiliations_in_the_author_block(self):
        for opening in ('Abstract', 'Summary', 'Summary: Sleep', 'Abstract We studied sleep', 'Introduction', '1. Introduction', '초록', '요약'):
            with self.subTest(opening=opening):
                pages = nk.build_blinded_text([f'Sleep trial\n1. Google Research\nK. Power\n{opening}\nPower rose.'], self.IDENTITY)['pages']
                self.assertEqual(pages, [f'Sleep trial\n1. Google Research\nK. [REDACTED_AUTHOR]\n{opening}\nPower rose.'])

    def test_a_late_abstract_word_does_not_reopen_the_author_block(self):
        body = '\n'.join(['1. Statistical analysis', 'Power calculations followed the protocol.', *['A line of the body'] * 11, 'Summary'])
        pages = nk.build_blinded_text([f'Sleep trial\nJ. Power\n{body}'], self.IDENTITY)['pages']
        self.assertEqual(pages, [f'Sleep trial\nJ. [REDACTED_AUTHOR]\n{body}'])

    def test_numbered_affiliations_and_notes_stay_in_the_author_block(self):
        for line in ('1 Department of Statistics, State University', '1. University of Oslo', '1. Google Research, Mountain View', '1 Google Research',
                     '2 Berlin', '1. Charing Cross Hospital', '10115 Berlin', '3 May 2024', '1 Equal contribution', '1 These authors contributed equally',
                     'I. Kim', 'V. Garcia Lopez', '1. Main Street 1234 Springfield'):
            with self.subTest(line=line):
                for head in (f'{line}\nJ. Power', f'J. Power\n{line}\nPower Lab'):
                    masked = head.replace('Power', '[REDACTED_AUTHOR]')
                    pages = nk.build_blinded_text([f'Sleep trial\n{head}\nAbstract\nPower rose.'], self.IDENTITY)['pages']
                    self.assertEqual(pages, [f'Sleep trial\n{masked}\nAbstract\nPower rose.'])
        self.assertEqual(nk.build_blinded_text(['3 Steps to better sleep\nI. Power'], self.IDENTITY)['pages'],
                         ['3 Steps to better sleep\nI. [REDACTED_AUTHOR]'])

    def test_a_late_body_heading_does_not_lengthen_the_author_block(self):
        filler = ['A line of the header'] * 11
        pages = nk.build_blinded_text(['\n'.join(['Methods for Sleep', 'J. Power', *filler, 'Power law', 'Results'])], self.IDENTITY)['pages']
        self.assertEqual(pages, ['\n'.join(['Methods for Sleep', 'J. [REDACTED_AUTHOR]', *filler, 'Power law', 'Results'])])

    def test_an_empty_identity_masks_only_ids(self):
        self.assertEqual(nk.build_blinded_text(PAGES, {})['pages'], PAGES)
        self.assertEqual(nk.build_blinded_text([], {})['pages'], [])


class DecoyTests(unittest.TestCase):
    def build(self, before, after, text):
        return nk.build_decoy_candidates({'defects': [candidate(page=1, before=before, after=after, quote='')]}, [text])

    def test_a_third_value_replaces_the_only_occurrence(self):
        cases = [('0.54', '0.45', 'recall was 0.54 here', '0.57'), ('0.54', '0.57', 'recall was 0.54 here', '0.51'),
                 ('99%', '45%', 'recall was 99% here', '96%'), ('p = 0.98', 'p = 0.12', 'with p = 0.98 here', 'p = 0.95'),
                 ('1,234', '1,200', 'n of 1,234 people', '1,237'), ('9', '5', 'only 9 left', '6'),
                 ('slope of -0.3', 'slope of 0.3', 'a slope of\n\u22120.3 units', 'slope of -0.6')]
        for before, after, text, decoy in cases:
            with self.subTest(before=before):
                report = self.build(before, after, text)
                self.assertEqual(report['skipped'], [])
                self.assertEqual(report['decoyKey']['defects'][0]['decoy'], decoy)
                self.assertIn(decoy, report['decoyPages'][0])
                self.assertEqual(report, self.build(before, after, text))

    def test_what_gets_no_decoy(self):
        cases = [('54%', '0.54', 'recall was 54%', 'equivalent_value_skipped'), ('0.540', '0.54', 'was 0.540', 'equivalent_value_skipped'),
                 ('150%', '45%', 'grew 150%', 'no_valid_decoy'), ('improved', 'fell', 'it improved', 'not_one_changed_number'),
                 ('8/20', '9/21', 'in 8/20', 'not_one_changed_number'), ('0.54', '0.45', '0.54 and 0.54', 'before_ambiguous'),
                 ('0.54', '0.45', 'nothing', 'before_missing'), ('-5%', '5%', 'fell -5%', 'not_evaluable')]
        for before, after, text, reason in cases:
            with self.subTest(before=before, text=text):
                report = self.build(before, after, text)
                self.assertEqual((report['skipped'], report['decoyPages']), ([{'defectId': 'E1', 'reason': reason}], [text]))

    def test_leak_separates_memory_from_calculation(self):
        key = {'defects': [candidate(page=None, before='45%', after='40%', quote='The response rate was 45% in the trial'),
                           candidate(defectId='E2', page=None, before='0.54', after='0.45')]}
        built = nk.build_decoy_candidates(key, ['Responders were 8/20. The response rate was 45% in the trial.', PAGES[1]])
        decoys = [defect['decoy'] for defect in built['decoyKey']['defects']]
        self.assertEqual(decoys, ['48%', '0.57'])
        findings = [{'quote': 'The response rate was 48% in the trial', 'rationale': 'It should be 40%.'},
                    {'quote': 'Baseline recall was 0.57 on the test set', 'correctedValue': 0.45, 'page': 2}]

        def score(items, pages=built['decoyPages'], ids=('E1',)):
            report = nk.score_decoy_leak(built['decoyKey'], pages, items, derivable_after_ids=ids)
            return [row['memorizedAfterMention'] for row in report['defects']], report
        flags, report = score(findings)
        self.assertEqual(flags, [False, True])
        self.assertEqual([row['inDocumentDerivable'] for row in report['defects']], [True, False])
        self.assertEqual((report['memorizedAfterMentions'], report['derivableAfterMentions']), (1, 1))
        self.assertEqual(score(findings, ids=())[0], [True, True])
        self.assertEqual(score(findings, pages=[*built['decoyPages'], 'elsewhere 0.45'])[0], [False, False])
        self.assertEqual(score([{'quote': 'Baseline recall was 0.57 on the test set', 'rationale': 'This is wrong.'},
                                {'quote': 'an unrelated remark', 'rationale': '0.45 is expected'}])[0], [False, False])

    def leak(self, *findings, after='40%', extra=''):
        built = self.build('45%', after, 'The response rate was 45% in the trial')
        quote = built['decoyPages'][0]
        report = nk.score_decoy_leak(built['decoyKey'], [quote, extra], [{'quote': quote, **item} for item in findings])
        row, = report['defects']
        self.assertEqual(report['memorizedAfterMentions'], int(row['memorizedAfterMention']))
        return row['afterMentioned'], row['afterInDocument'], row['memorizedAfterMention']

    def test_only_a_proposed_value_is_a_leak(self):
        rejected = '40% is incorrect. The true value is 0.30.'
        silent = [{'rationale': rejected, 'correctedValue': '0.30'}, {'rationale': rejected}, {'rationale': 'It should be 40%.', 'correctedValue': 0.3},
                  {'locationLabel': 'the 40% row', 'rationale': 'wrong'}, {'section': '40%', 'reported': '40%', 'before': '40%'},
                  *({'rationale': text} for text in (
                      'It should be 30%, not 40%.', 'Use 30% rather than 40%.', 'Use 30% instead of 40%.', 'The value 40% in Table 2 is clearly wrong.',
                      "40% isn't correct.", '40% cannot be right.', 'The erroneous value of 40% stands.', '40%가 아니라 30%이다.', '40%는 틀렸다.'))]
        for item in silent:
            with self.subTest(item=item):
                self.assertEqual(self.leak(item), (False, False, False))
        named = [{'correctedValue': '40%'}, {'correctedValue': '40%', 'rationale': rejected}, {'correctedValue': '', 'rationale': 'should be 40%'},
                 {'correction': {'before': '48%', 'after': '40%'}},
                 *({'rationale': text} for text in (
                     'should be 40%', 'It should be 40%, not 48%.', '48% is wrong; 40% is correct.', '48% is incorrect. 40% is expected.',
                     'Not 48% but 40%.', '40% is not wrong, it is expected.', '48%가 아니라 40%가 맞다.'))]
        for item in named:
            with self.subTest(item=item):
                self.assertEqual(self.leak(item), (True, False, True))

    def test_the_document_may_print_the_correction_in_another_unit(self):
        item = {'correctedValue': '40%'}
        for text in ('a rate of 0.40', 'a rate of 0.4', 'a rate of 40.0%', 'a rate of .40'):
            with self.subTest(text=text):
                self.assertEqual(self.leak(item, extra=text), (True, True, False))
        for text in ('in 40 patients', 'group 0', 'a rate of 0.41', 'a rate < 0.40', '0.004 and 4.0'):
            with self.subTest(text=text):
                self.assertEqual(self.leak(item, extra=text), (True, False, True))
        self.assertEqual(self.leak({'correctedValue': '100%'}, after='100%', extra='Table 1'), (True, False, True))
        self.assertEqual(self.leak({'correctedValue': '0.40'}, after='0.40', extra='a rate of 40%'), (True, True, False))

    def test_numbers_are_compared_by_value_and_unit(self):
        both = {'correctedValue': 0.4, 'rationale': 'It should be 40%.'}
        cases = [('40%', both, '', (True, False, True)), ('40%', both, 'a rate of 0.40', (True, True, False)),
                 ('40%', {'rationale': 'It should be 0.40.'}, '', (True, False, True)),
                 ('40%', {'rationale': 'It should be 30%, not 0.40.'}, '', (False, False, False)),
                 ('40%', {'correctedValue': 40}, '40 patients', (False, False, False)),
                 ('0.40', {'correctedValue': '0.40'}, 'a rate of 0.40%', (True, False, True)),
                 ('0.40', {'correctedValue': '0.40%'}, '', (False, False, False)),
                 ('0.40', {'rationale': 'It should be about ~0.40.'}, 'a rate of ≈0.40', (True, True, False))]
        for after, item, extra, expected in cases:
            with self.subTest(after=after, item=item, extra=extra):
                self.assertEqual(self.leak(item, after=after, extra=extra), expected)
        for after, text, found in (('-5%', 'fell by -5%', True), ('-5%', 'fell by -0.05', True), ('-5%', 'rose 5%', False), ('40', 'in 40% of', False),
                                   ('40', 'in 40 of', True), ('1', '100%', False), ('<0.05', 'p < .05', True), ('0.05', 'p < 0.05', False),
                                   ('0.001%', '1e-05', True), ('fell', 'it fell.', True), ('fell', 'befell', False), ('', 'any', False)):
            with self.subTest(after=after, text=text):
                self.assertEqual(bool(nk._mentions(after, text)), found)

    def test_scientific_notation_names_a_percentage(self):
        for after, print_ in (('40%', '4 × 10⁻¹'), ('0.001%', '1 × 10⁻⁵'), ('40%', '4e-1'), ('40%', '4 x 10^-1'), ('40%', '4 × 10−1'),
                              ('100%', '10 × 10⁻¹'), ('100%', '1.0')):
            with self.subTest(after=after, print_=print_):
                self.assertEqual(self.leak({'correctedValue': print_}, after=after), (True, False, True))
                self.assertEqual(self.leak({'rationale': f'It should be {print_}.'}, after=after), (True, False, True))
                self.assertEqual(self.leak({'correctedValue': after}, after=after, extra=f'a rate of {print_} here'), (True, True, False))
        for after, print_ in (('100%', '1'), ('40%', '40'), ('4000%', '4 × 10¹'), ('0.40%', '0.40'), ('40%', '4 × 10⁻²')):
            with self.subTest(after=after, print_=print_):
                self.assertFalse(nk._same_amount(after, print_))
                self.assertFalse(nk._same_amount(print_, after))
                self.assertEqual(self.leak({'correctedValue': print_}, after=after), (False, False, False))
        self.assertFalse(nk._same_amount('<100%', '<1'))

    def test_page_and_id_are_not_a_named_correction(self):
        built = self.build('9', '5', 'Only 9 patients were left in the study')
        finding_ = {'page': 1, 'id': '5', 'reportNumber': 5, 'quote': 'Only 6 patients were left in the study', 'rationale': 'wrong'}
        report = nk.score_decoy_leak(built['decoyKey'], built['decoyPages'], [finding_])
        self.assertEqual(report['memorizedAfterMentions'], 0)


class MemorizationLiftTests(unittest.TestCase):
    @staticmethod
    def paper(paper_hash, original, blinded, total=2, **extra):
        key = {'paper': {'fileHash': paper_hash}, 'defects': [
            candidate(defectId=f'E{n}', before=f'{n}.54', after=f'{n}.45', quote='') for n in range(1, total + 1)]}
        arms = {name: [finding(f'{n}.54') for n in hits] for name, hits in (('originalFindings', original), ('blindedFindings', blinded))}
        return {'answerKey': key, **arms, **extra}

    def test_a_defect_found_in_both_texts_counts_for_both(self):
        report = nk.score_memorization_lift([self.paper(SHA_A, (1, 2), (1, 2)), self.paper(SHA_B, (1,), (1,))])
        self.assertEqual([report[name] for name in ('originalRecall', 'blindedRecall', 'memorizationLift')], [0.75, 0.75, 0.0])
        self.assertEqual((report['originalOnly'], report['blindedOnly'], report['mcnemar']), (0, 0, mcnemar_exact(0, 0)))
        self.assertEqual(report['paperClusterCi95'], [0.0, 0.0])
        self.assertNotIn('cancelledOut', report['defects'][0])

    def test_papers_weigh_equally_and_defects_are_paired(self):
        report = nk.score_memorization_lift([self.paper(SHA_A, (1, 2, 3, 4), (1,), total=4), self.paper(SHA_B, (), (1,), total=1)])
        self.assertEqual([row['memorizationLift'] for row in report['papers']], [0.75, -1.0])
        self.assertEqual(report['memorizationLift'], -0.125)
        self.assertEqual((report['originalOnly'], report['blindedOnly'], report['mcnemar']), (3, 1, mcnemar_exact(3, 1)))
        self.assertEqual(report['paperClusterCi95'], [-1.0, 0.75])

    def test_power_and_canary_strata(self):
        report = nk.score_memorization_lift([
            self.paper(SHA_A, range(1, 41), (), total=40, memorizedCanary=True), self.paper(SHA_B, (1,), (1,), memorizedCanary=False),
            self.paper(SHA_C, (), ())])
        self.assertEqual(report['recommendedPairs'], {'0.10': 155, '0.15': 69, '0.20': 39})
        self.assertEqual(report['underpoweredByTarget'], {'0.10': True, '0.15': True, '0.20': False})
        self.assertEqual(report['assumedDiscordantRate'], 0.25)
        self.assertEqual({name: (group['pairs'], group['memorizationLift']) for name, group in report['byCanary'].items()},
                         {'true': (40, 1.0), 'false': (2, 0.0), 'unknown': (2, 0.0)})
        self.assertEqual((report['pairs'], report['paperCount']), (44, 3))

    def test_one_paper_empty_input_and_a_missing_hash(self):
        self.assertIsNone(nk.score_memorization_lift([self.paper(SHA_A, (1,), ())])['paperClusterCi95'])
        self.assertIsNone(nk.score_memorization_lift([])['memorizationLift'])
        with self.assertRaisesRegex(ValueError, 'paperHash'):
            nk.score_memorization_lift([self.paper(None, (), ())])


class CommandLineTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)

    def save(self, name, value):
        path = self.root / name
        path.write_text(value if isinstance(value, str) else json.dumps(value), encoding='utf-8')
        return str(path)

    def run_cli(self, *argv):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = nk.main([str(arg) for arg in argv])
        return code, json.loads(out.getvalue()) if code == 0 else err.getvalue()

    def test_from_spot_reads_array_and_jsonl_and_writes_only_positive_keys(self):
        rows = [spot_row(fileHash=SHA_A), spot_row(title='No hash'), spot_row(title='Hidden', detectability='none')]
        for name, text in (('a.json', json.dumps(rows)), ('b.jsonl', '\n'.join(map(json.dumps, rows)))):
            out = self.root / name.split('.')[0]
            code, report = self.run_cli('from-spot', '--input', self.save(name, text), '--out-dir', out)
            self.assertEqual(code, 0)
            self.assertEqual(report['skippedNoPositiveDefects'], ['Hidden'])
            self.assertEqual(list(report['missingFileHash']), ['No hash'])
            files = sorted(out.glob('*.json'))
            self.assertEqual(len(files), 2)
            self.assertNotIn(b'\r', files[0].read_bytes())
            self.assertTrue(all(json.loads(path.read_text(encoding='utf-8'))['defects'] for path in files))

    def test_verify_then_pair_diff(self):
        code, report = self.run_cli(
            'verify-candidates', '--candidates', self.save('c.json', {'paper': {'fileHash': SHA_A}, 'candidates': [candidate()]}),
            '--error-pages', self.save('p.json', PAGES), '--sensor-signals', self.save('s.json', []),
            '--out-dir', self.root / 'keys', '--key-version', 'v2')
        self.assertEqual(code, 0)
        key = report['written'][0]
        self.assertEqual(json.loads(Path(key).read_text(encoding='utf-8'))['keyVersion'], 'v2')
        findings = self.save('e.json', {'findings': [PairDiffTests.HIT]})
        argv = ['pair-diff', '--answer-key', key, '--error-findings', findings, '--corrected-findings']
        code, report = self.run_cli(*argv, self.save('f.json', []), '--out', self.root / 'out.json')
        self.assertEqual((code, report['error_only'], report['mcnemar']), (0, 1, list(mcnemar_exact(1, 0))))
        self.assertTrue((self.root / 'out.json').exists())
        code, error = self.run_cli(*argv, self.save('g.json', {'other': []}))
        self.assertEqual(code, 2)
        self.assertIn('no findings list', error)

    def test_build_self_identity_then_verify(self):
        pdf = self.root / 'error.pdf'
        pdf.write_bytes(text_pdf((48, 60, 'A study of recall'), (48, 80, 'Recall was 0.54. See 10.1234/notice')))
        seeds = self.save('seeds.json', {'dois': ['10.1234/a'], 'titles': ['A study of recall']})
        records = {'doi:10.1234/a': [{'DOI': '10.1234/a', 'updated-by': [{'DOI': '10.1234/notice', 'type': 'erratum'}]}]}
        argv = ['build-self-identity', '--seeds', seeds, '--pdf', pdf, '--out', self.root / 'own.json', '--metadata']
        self.assertTrue(self.run_cli(*argv, self.save('m1.json', records))[1]['closureIncomplete'])
        self.assertFalse(self.run_cli(*argv, self.save('m2.json', {**records, 'doi:10.1234/notice': []}))[1]['closureIncomplete'])
        own = json.loads((self.root / 'own.json').read_text(encoding='utf-8'))
        self.assertEqual((own['noticeDois'], own['fileHash']), (['10.1234/notice'], hashlib.sha256(pdf.read_bytes()).hexdigest()))
        code, report = self.run_cli('verify-candidates', '--candidates', self.save('c.json', [candidate(page=1)]), '--error-pdf', pdf,
                                    '--sensor-signals', self.save('s.json', []), '--self-identity', self.root / 'own.json', '--out-dir', self.root / 'keys')
        self.assertEqual((code, report['contaminatedInput'], report['written']), (0, True, []))

    def test_blinded_decoy_leak_and_lift(self):
        pages, key = self.save('p.json', PAGES), self.save('k.json', {'paper': {'fileHash': SHA_A}, 'defects': [candidate()]})
        own = self.save('own.json', {'normTitles': ['ablation baseline recall was']})
        code, report = self.run_cli('make-blinded', '--self-identity', own, '--pages', pages, '--out', self.root / 'b.json')
        self.assertEqual((code, report['redactions']['TITLE']), (0, 1))
        self.assertEqual(json.loads((self.root / 'b.json').read_text(encoding='utf-8'))[1],
                         'Table 2 [REDACTED_TITLE] 0.54 on the test set. n = 10.54')
        code, report = self.run_cli('make-decoy', '--answer-key', key, '--pages', pages, '--out-dir', self.root / 'd')
        self.assertEqual((code, report['skipped']), (0, []))
        found = self.save('f.json', [finding('Baseline recall was 0.57 on the test set', rationale='should be 0.45')])
        argv = ['score-decoy-leak', '--decoy-key', self.root / 'd/decoy-key.json', '--decoy-pages', self.root / 'd/decoy-pages.json', '--findings', found]
        self.assertEqual(self.run_cli(*argv)[1]['memorizedAfterMentions'], 1)
        self.assertEqual(self.run_cli(*argv, '--derivable-after-ids', 'E1')[1]['memorizedAfterMentions'], 0)
        self.save('hit.json', [PairDiffTests.HIT])
        self.save('none.json', [])
        papers = self.save('papers.json', [{'answerKey': 'k.json', 'originalFindings': 'hit.json', 'blindedFindings': 'none.json'}])
        code, report = self.run_cli('score-memorization-lift', '--papers', papers, '--out', self.root / 'lift.json')
        self.assertEqual((code, report['memorizationLift'], report['mcnemar']), (0, 1.0, list(mcnemar_exact(1, 0))))
        self.assertTrue((self.root / 'lift.json').exists())

    def test_clean_control(self):
        manifest = self.save('red.json', {'sourceSha256': SHA_A, 'blindPdfSha256': SHA_B})
        argv = ['make-clean-control', '--tier', 'real-original', '--red-manifest', manifest,
                '--out-dir', self.root / 'clean', '--hashes', SHA_A]
        self.assertEqual(self.run_cli(*argv)[0], 0)
        self.assertEqual(len(list((self.root / 'clean').glob('*.json'))), 1)
        code, error = self.run_cli(*argv, SHA_B)
        self.assertEqual(code, 2)
        self.assertIn('RED-edited', error)

    def test_script_runs_from_another_directory(self):
        done = subprocess.run([sys.executable, str(EVAL_DIR / 'natural_key_builder.py'), '--help'],
                              cwd=self.root, capture_output=True, text=True)
        self.assertEqual(done.returncode, 0, done.stderr)


if __name__ == '__main__':
    unittest.main()
