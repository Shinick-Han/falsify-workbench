"""Purity gate, atomic twins, cascade scan and sensor invariance."""
import contextlib
import io
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

import pymupdf

EVAL_DIR = Path(__file__).resolve().parent
if str(EVAL_DIR) not in sys.path:
    sys.path.insert(0, str(EVAL_DIR))

import correction_closure as closure  # noqa: E402
import natural_key_builder  # noqa: E402
from hosted_runtime.numeric_proof import build_proof_catalog  # noqa: E402

HANDOFF = {'admitted', 'keyKind', 'sealedNaturalEligible', 'sharedRootGroup', 'provenance', 'humanConfirmationRequired'}


def version(text, **slots):
    """(segments, catalog, proof spec) of one sentence whose share proof binds the named numbers."""
    segments = [{'id': 's', 'text': text}]
    catalog = build_proof_catalog(segments)
    ids = {e['raw']: e['refId'] for e in catalog['numericCatalog']}
    return segments, catalog, {'templateId': 'count_share', 'bindings': {slot: ids[raw] for slot, raw in slots.items()}}


def pair(before, after, v1, v2, **extra):
    hunk = {'hunkId': 'h1', 'before': before, 'after': after, **extra}
    for name, (segments, catalog, spec), printed in (('v1', v1, before), ('v2', v2, after)):
        start = segments[0]['text'].index(printed)
        hunk |= {f'{name}Segments': segments, f'{name}Catalog': catalog, f'{name}ProofSpec': spec,
                 f'{name}Range': {'segmentId': 's', 'start': start, 'end': start + len(printed)}}
    return hunk


def share(count, percent, text='Response was {}/20 ({}).'):
    return version(text.format(count, percent), count=str(count), total='20', share=percent)


def classify(hunk):
    return closure.classify_version_pair_hunks([hunk])['candidates'][0]


class PurityGateTests(unittest.TestCase):
    def assert_refused(self, hunk, reason):
        row = classify(hunk)
        self.assertEqual((row['status'], row['admitted'], row['sealedNaturalEligible'], row['reason']),
                         ('clarification_or_extension', False, False, reason))
        return row

    def test_inconsistent_then_consistent_is_admitted(self):
        row = classify(pair('40%', '45%', share(9, '40%'), share(9, '45%'), page=3))
        self.assertLessEqual(HANDOFF, set(row))
        self.assertEqual((row['admitted'], row['humanConfirmationRequired'], row['keyKind'], row['page']),
                         (True, True, 'natural-partial', 3))
        self.assertEqual((row['provenance']['v1Decision'], row['provenance']['v2Decision']),
                         ('PROVEN_INCONSISTENT_AS_REPORTED', 'CONSISTENT'))
        self.assertNotIn('v1Segments', row)

    def test_latex_print_of_the_same_text_is_bound(self):
        self.assertTrue(classify(pair('40%', '45%', share(9, '40%'), share(9, '45%')) | {'before': '$40\\%$'})['admitted'])

    def test_other_decision_pairs_are_refused(self):
        reason = 'proof_pair_not_inconsistent_then_consistent'
        excepted = 'Response was {}/20 ({}), excluding dropouts.'
        for v1, v2, decision in ((share(9, '45%'), share(9, '45.0%'), 'CONSISTENT'),
                                 (share(9, '40%', excepted), share(9, '45%', excepted), 'CONSISTENT_ONLY_IF')):
            row = self.assert_refused(pair(v1[0][0]['text'], v2[0][0]['text'], v1, v2), reason)
            self.assertEqual(row['provenance']['v1Decision'], decision)
        self.assert_refused(pair('40%', '41%', share(9, '40%'), share(9, '41%')), reason)

    def test_a_catalog_of_the_other_version_is_an_invalid_binding(self):
        old, new = share(9, '40%'), share(9, '45%')
        row = self.assert_refused(pair('40%', '45%', (old[0], new[1], new[2]), new), 'proof_pair_not_inconsistent_then_consistent')
        self.assertTrue(row['provenance']['v1Reason'].startswith('INVALID_BINDING'))

    def test_bare_decisions_are_no_proof(self):
        self.assert_refused({'before': '40%', 'after': '45%', 'v1Decision': 'PROVEN_INCONSISTENT_AS_REPORTED',
                             'v2Decision': 'CONSISTENT', 'authorStatedCorrection': 'yes'}, 'no_author_statement_or_proof')

    def test_a_proof_beside_the_hunk_is_refused(self):
        text = 'Early text. Response was {}/20 ({}).'
        good = pair('40%', '45%', share(9, '40%', text), share(9, '45%', text))
        self.assert_refused(good | {'before': 'Early', 'v1Range': {'segmentId': 's', 'start': 0, 'end': 5}}, 'proof_not_bound_to_hunk')
        self.assert_refused(good | {'v1Range': {'segmentId': 's', 'start': 0, 'end': 40}}, 'proof_not_bound_to_hunk')

    def test_author_statement_is_admitted_but_a_twin_never_is(self):
        stated = {'before': '40%', 'after': '45%', 'authorStatedCorrection': True, 'sharedRootGroup': 'g', 'provenance': {'url': 'u'}}
        row = classify(stated)
        self.assertEqual((row['admitted'], row['sharedRootGroup'], row['provenance']),
                         (True, 'g', {'source': {'url': 'u'}, 'basis': 'author_statement'}))
        # An object that names its source is not nested again, also when a row is classified twice.
        row = classify(stated | {'provenance': {'source': 'reconstructed_twin', 'url': 'u', 'basis': 'claimed'}})
        self.assertEqual(row['provenance'], {'source': 'reconstructed_twin', 'url': 'u', 'basis': 'author_statement'})
        self.assertEqual(classify(row)['provenance'], row['provenance'])
        self.assertEqual(classify(stated | {'provenance': 'external_correction'})['provenance'],
                         {'source': 'external_correction', 'basis': 'author_statement'})
        row = classify(stated | {'keyKind': 'reconstructed_twin'})
        self.assertEqual((row['admitted'], row['keyKind'], row['sealedNaturalEligible']), (False, 'reconstructed_twin', False))


    def test_an_unchanged_number_in_the_hunk_does_not_bind_the_proof(self):
        v1, v2 = (share(9, percent, f'{who} {{}}/20 ({{}}).') for who, percent in (('Responders', '40%'), ('Participants', '45%')))
        self.assert_refused(pair('Responders 9/20', 'Participants 9/20', v1, v2), 'proof_not_bound_to_hunk')
        self.assertTrue(classify(pair('Responders 9/20 (40%)', 'Participants 9/20 (45%)', v1, v2))['admitted'])
        self.assertTrue(classify(pair('8/20', '9/20', share(8, '45%'), share(9, '45%')))['admitted'])

    def test_a_reprint_of_the_same_value_does_not_bind_the_proof(self):
        for before, after in (('40%', '40.0%'), ('40%', '0.40'), ('40%', '0.4'), ('40.0%', '40%')):
            with self.subTest(after=after):
                self.assert_refused(pair(before, after, share(9, before), share(8, after)), 'proof_not_bound_to_hunk')
        for after in ('45%', '45.0%', '0.45'):
            with self.subTest(after=after):
                self.assertTrue(classify(pair('40%', after, share(9, '40%'), share(9, after)))['admitted'])

    def test_a_decimal_comma_reprint_does_not_bind_the_proof(self):
        def whole(percent):   # 20/20 prints one number twice, so its slots are bound by position
            segments, catalog, spec = share(20, percent)
            refs = [e['refId'] for e in catalog['numericCatalog']]
            return segments, catalog, spec | {'bindings': dict(zip(('count', 'total', 'share'), refs))}
        # Only the count outside the hunk changed; 100%, 1.0 and 1,0 are one value.
        for after in ('1,0', '1.0'):
            with self.subTest(after=after):
                self.assert_refused(pair('100%', after, share(9, '100%'), whole(after)), 'proof_not_bound_to_hunk')
        self.assertTrue(classify(pair('40%', '1,0', whole('40%'), whole('1,0')))['admitted'])

    def test_numeric_equivalence_is_exact(self):
        for a, b, same in (('40%', '40.0%', True), ('40%', '0.40', True), ('0.4', '0.40', True), ('9', '9.0', True), ('0%', '0', True),
                           ('100%', '1.0', True), ('1,234', '1234', True), ('5‰', '0.5%', True), ('4e-1', '40%', True),
                           ('100%', '1,0', True), ('40%', '0,40', True), ('40%', '4 × 10⁻¹', True), ('1000%', '1.0 × 10¹', True),
                           ('100000%', '1,000', False), ('≤5%', '<= 5.0%', True),
                           ('40', '40%', False), ('0.40', '0.40%', False), ('1', '100%', False), ('40%', '40.1%', False),
                           ('-5%', '5%', False), ('<5%', '5%', False), ('<5%', '≤5%', False)):
            with self.subTest(a=a, b=b):
                self.assertEqual((closure._same_numeric_value(a, b), closure._same_numeric_value(b, a)), (same, same))


LATEX_DIFF = EVAL_DIR.parents[1] / 'app' / 'src' / 'latex-semantic-diff.mjs'
PAGE = 'We found 9/20 (40%) patients.'


def latex_hunks(before, after):
    """Hunks that the LaTeX diff itself prints for two one-file projects."""
    with tempfile.TemporaryDirectory() as folder:
        for name, text in (('v1', before), ('v2', after)):
            (Path(folder) / name).mkdir()
            (Path(folder) / name / 'main.tex').write_text(text)
        run = subprocess.run(['node', str(LATEX_DIFF), '--v1', f'{folder}/v1', '--v2', f'{folder}/v2'], capture_output=True, text=True)
    if run.returncode:
        raise RuntimeError(f'the LaTeX diff needs node and app/node_modules: {run.stderr}')
    return json.loads(run.stdout)['hunks']


def verify(hunk):
    document = closure.classify_version_pair_hunks([hunk])
    return natural_key_builder.verify_candidates(document, [PAGE], paper={'fileHash': 'a' * 64})


class HandoffTests(unittest.TestCase):
    def test_latex_diff_output_reaches_the_natural_key(self):
        for source in ('We found 9/20 ({}\\%) patients.', 'We found 9/20 (${}\\%$) patients.', 'We found 9/20 ( {}\\% ) patients.'):
            with self.subTest(source):
                hunk, = latex_hunks(source.format(40), source.format(45))
                result = verify(hunk | {'authorStatedCorrection': True, 'humanConfirmed': True})
                self.assertEqual(([d['before'] for d in result['key']['defects']], result['rejected']), ([hunk['before']], []))
                self.assertIn('40\\%', hunk['beforeLatex'])

    def test_latex_diff_output_passes_the_proof_too(self):
        hunk, = latex_hunks('We found 9/20 ($40\\%$) patients.', 'We found 9/20 ($45\\%$) patients.')
        proof = pair('(40%)', '(45%)', *(share(9, percent, 'We found {}/20 ({}) patients.') for percent in ('40%', '45%')))
        result = verify(proof | hunk | {'humanConfirmed': True})
        self.assertEqual([d['before'] for d in result['key']['defects']], ['(40%)'])

    def test_raw_latex_hunks_are_printed_once(self):
        for latex, printed in (('40\\%', '40%'), ('$40\\%$', '40%'), ('$$1{,}234$$', '1,234'), ('{{a\\_b}}', 'a_b'), ('\\cite{a}', '\\cite{a}'),
                               ('$40 to $50', '$40 to $50'), ('\\$40', '$40')):
            row = classify({'before': latex, 'after': '45%', 'authorStatedCorrection': True})
            self.assertEqual((row['before'], row.get('beforeLatex', latex), 'afterLatex' in row), (printed, latex, False))
            self.assertEqual(classify(row)['before'], printed)
        self.assertEqual([d['before'] for d in verify({'before': '$40\\%$', 'after': '$45\\%$', 'authorStatedCorrection': True,
                                                       'humanConfirmed': True})['key']['defects']], ['40%'])

    def test_styled_latex_reaches_the_natural_key(self):
        for styled in ('{\\bfseries 40\\%}', '\\textbf{40\\%}', '\\textcolor{red}{\\emph{40\\%}}', '$\\mathbf{40\\%}$', '\\num{40}\\%'):
            source = f'We found 9/20 ({styled}) patients.'
            with self.subTest(styled):
                hunk, = latex_hunks(source, source.replace('40', '45'))
                for row in (hunk, {'before': f'({styled})', 'after': '(45%)'}):
                    result = verify(row | {'authorStatedCorrection': True, 'humanConfirmed': True})
                    self.assertEqual([d['before'] for d in result['key']['defects']], ['(40%)'])

    def test_both_languages_print_alike(self):
        expected = {
            '{\\bfseries 40\\%}': '40%', '{\\bf\\it 40}': '40', '{\\color[rgb]{1,0,0} 40}': '40', '\\textbf{rate 40\\%}': 'rate 40%',
            '\\textcolor[rgb]{1,0,0}{\\textbf{40\\%} of X}': '40% of X', '$\\mathbf{40\\%}$': '40%', '\\num{40}\\%': '40%',
            '$40 to $50': '$40 to $50', '\\$40 to \\$50': '$40 to $50', '$x = 1$2': '$x = 1$2', '$$1{,}234$$': '1,234', '$': '$',
            '\\frac{\\bf 1}{\\textbf{2}}': '\\frac{1}{2}', '\\textbf{\\sqrt{x^{2}}}': '\\sqrt{x^{2}}', 'x_\\mathrm{10}': 'x_{10}',
            '\\footnote{\\bf a}\\cite{b}\\ref{c}\\label{d}': '\\footnote{a}\\cite{b}\\ref{c}\\label{d}', '\\item\\textbf{A}': '\\item A',
            '\\begin{center}{\\bf a}': '\\begin{center}a', '{\\bf a {\\em b}}': 'a b', '\\\\\\textbf{4}': '\\\\4', '\\bfoo{4}': '\\bfoo{4}'}
        script = f'import {{printed}} from {json.dumps(LATEX_DIFF.as_uri())}; console.log(JSON.stringify(JSON.parse(process.argv[1]).map(printed)))'
        run = subprocess.run(['node', '--input-type=module', '-e', script, json.dumps(list(expected))], capture_output=True, text=True, check=True)
        self.assertEqual(dict(zip(expected, json.loads(run.stdout))), expected)
        self.assertEqual({latex: closure._printed(latex) for latex in expected}, expected)

    def test_an_explicit_ineligible_mark_survives(self):
        hunk = {'before': '40%', 'after': '45%', 'authorStatedCorrection': True, 'humanConfirmed': True}
        self.assertIsNotNone(verify(hunk)['key'])
        row = classify(hunk | {'sealedNaturalEligible': False})
        self.assertEqual((row['sealedNaturalEligible'], row['admitted'], row['reason']), (False, False, 'sealed_natural_ineligible'))
        result = verify(hunk | {'sealedNaturalEligible': False})
        self.assertEqual((result['key'], len(result['rejectedHunks'])), (None, 1))


def segments_of(*texts, table=None):
    return [{'id': f's{i}', 'text': text, **({'tableId': table} if table else {})} for i, text in enumerate(texts)]


def edit(segments, found, before, after, sid='s0', **extra):
    """A notice hunk located at the found text of a segment."""
    text = next(s['text'] for s in segments if s['id'] == sid)
    start = text.index(found)
    return {'segmentId': sid, 'start': start, 'end': start + len(found), 'before': before, 'after': after, **extra}


def reverse(segments, *edits, **extra):
    hunks = [edit(segments, after, before, after, sid) for sid, before, after in edits]
    return closure.validate_reconstructed_twin({'segments': segments, 'noticeHunks': hunks, **extra})


def stale(result):
    return [(t['segmentId'], t['raw'], t['operation']) for t in result['residualTokens']]


class TwinTests(unittest.TestCase):
    def test_an_original_is_used_instead(self):
        result = reverse(segments_of('9/20'), ('s0', '8/20', '9/20'), hasOriginalP0=True)
        self.assertEqual((result['rejected'], result['reason'], result['sealedNaturalEligible']), (True, 'use_original_p0', False))

    def test_every_hunk_lands_on_one_copy(self):
        segments = segments_of('9/20 (45%) responded.', 'Later, 45% stayed.')
        result = reverse(segments, ('s0', '40%', '45%'), ('s0', '8', '9'), ('s1', '40%', '45%'))
        self.assertEqual([s['text'] for s in result['twinSegments']], ['8/20 (40%) responded.', 'Later, 40% stayed.'])
        self.assertEqual((result['rejected'], result['accepted'], result['cascadeIncomplete'], result['appliedCount']), (False, True, False, 3))
        self.assertLessEqual(HANDOFF, set(result))
        self.assertEqual((result['keyKind'], result['sealedNaturalEligible'], result['admitted']), ('reconstructed_twin', False, False))

    def test_partial_or_overlapping_application_is_refused(self):
        segments = segments_of('9/20 (45%) responded.')
        good, wide = edit(segments, '9', '8', '9'), edit(segments, '9/20', '8/20', '9/20')
        for hunks, extra in (([good, good | {'start': 5}], {}), ([good, wide], {}), ([good, good | {'segmentId': 'x'}], {}),
                             ([good], {'appliedCount': 0}), ([], {})):
            result = closure.validate_reconstructed_twin({'segments': segments, 'noticeHunks': hunks, **extra})
            self.assertEqual((result['rejected'], result['reason']), (True, 'partial_inversion_rejected'))
            self.assertNotIn('twinSegments', result)

    def test_figure_edits_ask_for_a_figure_check(self):
        segments = segments_of('9/20')
        for extra, expected in (({'surface': 'figure'}, True), ({'locationLabel': 'Fig. 2'}, True), ({'surface': 'table'}, False)):
            hunk = edit(segments, '9', '8', '9', **extra)
            self.assertIs(closure.validate_reconstructed_twin({'segments': segments, 'noticeHunks': [hunk]})['figureCheckRequired'], expected)


class CascadeTests(unittest.TestCase):
    def assert_stale(self, result, *expected):
        self.assertEqual((stale(result), result['cascadeIncomplete'], result['accepted']), (list(expected), bool(expected), not expected))

    def test_reverse_leaves_the_corrected_share_behind(self):
        for segments in (segments_of('Response was 9/20, 45%.'), segments_of('9/20', '45%', table='T1'), segments_of('9 | 20 | 45', table='T1')):
            result = reverse(segments, ('s0', '8', '9'))
            self.assertEqual([t[2] for t in stale(result)], ['x/N'])
            self.assertTrue(result['cascadeIncomplete'])
        result = reverse(segments_of('Response was 9/20, 45%.'), ('s0', '10/20', '9/20'))
        self.assertEqual(result['twinSegments'][0]['text'][result['residualTokens'][0]['start']:][:3], '45%')

    def test_forward_leaves_the_wrong_share_behind(self):
        segments = segments_of('Response was 8/20, 40%.')
        result = closure.validate_reconstructed_twin({'segments': segments, 'direction': 'forward',
                                                      'noticeHunks': [edit(segments, '8/20', '8/20', '9/20')]})
        self.assert_stale(result, ('s0', '40%', 'x/N'))
        with self.assertRaises(ValueError):
            closure.validate_reconstructed_twin({'segments': segments, 'direction': 'sideways'})

    def test_an_unchanged_number_inside_a_wide_hunk_is_scanned(self):
        result = reverse(segments_of('Response was 9/20, 45%.'), ('s0', '8/20, 45%', '9/20, 45%'))
        self.assert_stale(result, ('s0', '45%', 'x/N'))
        segments = segments_of('Response was 8/20, 40%.')
        result = closure.validate_reconstructed_twin({'segments': segments, 'direction': 'forward',
                                                      'noticeHunks': [edit(segments, '8/20, 40%', '8/20, 40%', '9/20, 40%')]})
        self.assert_stale(result, ('s0', '40%', 'x/N'))
        self.assert_stale(reverse(segments_of('Response was 9/20, 45%.'), ('s0', '8/20, 40%', '9/20, 45%')))
        # Another count of numbers, and a shifted place in the twin.
        result = reverse(segments_of('Response was 9/20, 45%.'), ('s0', 'in 3 sites 10/20, 45%', '9/20, 45%'))
        self.assert_stale(result, ('s0', '45%', 'x/N'))
        self.assertEqual(result['twinSegments'][0]['text'][result['residualTokens'][0]['start']:], '45%.')

    def test_a_reprint_of_the_same_value_inside_a_wide_hunk_is_scanned(self):
        def forward(text, before, after):
            segments = segments_of(text)
            return closure.validate_reconstructed_twin({'segments': segments, 'direction': 'forward',
                                                        'noticeHunks': [edit(segments, before, before, after)]})
        for reprint in ('45.0%', '0.45'):
            with self.subTest(reprint):
                result = reverse(segments_of('Response was 9/20, 45%.'), ('s0', f'8/20, {reprint}', '9/20, 45%'))
                self.assert_stale(result, ('s0', reprint, 'x/N'))
                self.assertTrue(result['twinSegments'][0]['text'].startswith(reprint, result['residualTokens'][0]['start']))
        for reprint in ('40.0%', '0.40'):
            with self.subTest(reprint):
                self.assert_stale(forward('Response was 8/20, 40%.', '8/20, 40%', f'9/20, {reprint}'), ('s0', reprint, 'x/N'))
        for reprint in ('1,0', '1.0'):
            with self.subTest(reprint):
                self.assert_stale(forward('Response was 20/20, 100%.', '20/20, 100%', f'8/10, {reprint}'), ('s0', reprint, 'x/N'))
                self.assert_stale(reverse(segments_of('Response was 20/20, 100%.'), ('s0', f'8/10, {reprint}', '20/20, 100%')),
                                  ('s0', reprint, 'x/N'))
        # A bare 1 is not 100%, so it counts as replaced.
        self.assert_stale(forward('Response was 20/20, 100%.', '20/20, 100%', '8/10, 1'))
        # Another count of numbers in the hunk.
        self.assert_stale(reverse(segments_of('Response was 9/20, 45%.'), ('s0', '10/20, in 3 sites 45.0%', '9/20, 45%')),
                          ('s0', '45.0%', 'x/N'))
        # The twin is judged by its own print: 17/38 is 44.7%, which 45% and 0.45 round to but 45.0% does not.
        self.assert_stale(reverse(segments_of('Response was 9/20, 45.0%.'), ('s0', '17/38, 45%', '9/20, 45.0%')))
        self.assert_stale(reverse(segments_of('Response was 9/20, 45%.'), ('s0', '17/38, 0.45', '9/20, 45%')))
        self.assert_stale(reverse(segments_of('Response was 9/20, 45%.'), ('s0', '17/38, 45.0%', '9/20, 45%')), ('s0', '45.0%', 'x/N'))

    def test_a_share_beside_its_own_fraction_is_not_stale(self):
        text = 'Group A 9/20 (45%) and Group B 18/40 (45%).'
        self.assert_stale(reverse(segments_of(text), ('s0', '8/20 (40%)', '9/20 (45%)')))
        for before, after in (('8/20', '9/20'), ('8', '9')):
            result = reverse(segments_of(text), ('s0', before, after))
            self.assert_stale(result, ('s0', '45%', 'x/N'))
            self.assertEqual(result['residualTokens'][0]['start'], text.index('45%'))
        self.assert_stale(reverse(segments_of('A 45% (9/20) and B 45% (18/40).'), ('s0', '40% (8/20)', '45% (9/20)')))
        self.assert_stale(reverse(segments_of('Of 40, 6/40 (15%) left; 45% and 30% stayed, a difference of 15%.'), ('s0', '40%', '45%')),
                          ('s0', '15%', 'diff'))

    def test_a_whole_ratio_is_scanned_where_words_name_it(self):
        for text in ('Counts were 12 and 4, a ratio of 3.', 'Counts were 12 and 4, a 3-fold rise.',
                     'The ratio of 12 to 4 was 3.', 'We saw 12 events, 3 times the 4 in controls.'):
            with self.subTest(text):
                self.assert_stale(reverse(segments_of(text), ('s0', '8', '12')), ('s0', '3', 'ratio'))
        self.assert_stale(reverse(segments_of('Counts were 15 and 5, a 3:1 split.'), ('s0', '10', '15')), ('s0', '3', 'ratio'))
        self.assert_stale(reverse(segments_of('Counts were 13 and 4, a ratio of 3.'), ('s0', '12', '13')))
        self.assert_stale(reverse(segments_of('Counts were 12 and 4 in 3 sites.'), ('s0', '8', '12')))
        self.assert_stale(reverse(segments_of('The ratio was computed for 2 sites with 12 and 8 cases.'), ('s0', '10', '12')))

    def test_a_shared_denominator_joins_two_passages(self):
        segments = segments_of('Response was 9/20.', 'In the trial (n = 20), 45% responded.', 'Elsewhere 45% of 60 left.')
        self.assert_stale(reverse(segments, ('s0', '8/20', '9/20')), ('s1', '45%', 'x/N'))

    def test_the_scan_follows_what_it_finds(self):
        segments = segments_of('Response was 9/20 (45%) against 30%, a difference of 15 points.')
        self.assert_stale(reverse(segments, ('s0', '8/20', '9/20')), ('s0', '45%', 'x/N'), ('s0', '15', 'diff'))

    def test_the_other_closed_operations(self):
        for text, before, after, expected in (
                ('Of 9/20 patients who responded, 11 did not.', '8/20', '9/20', ('11', 'N-x')),
                ('Of 9/20 patients, all 9 finished.', '8/20', '9/20', ('9', 'identity')),
                ('Scores were 4.1 and 3.2, a difference of 0.9.', '3.9', '4.1', ('0.9', 'diff')),
                ('Rates were 45% and 30%, a ratio of 1.5.', '40%', '45%', ('1.5', 'ratio')),
                ('It responded in 45%, and 55% did not.', '40%', '45%', ('55%', 'N-x')),
                ('Of 20 patients, 9 (45%) responded.', ', 8', ', 9', ('45%', 'x/N')),
                ('Share was 9/20 (45%).', '9/25', '9/20', ('45%', 'x/N'))):
            with self.subTest(text):
                self.assert_stale(reverse(segments_of(text), ('s0', before, after)), ('s0', *expected))
        rows = segments_of('A | 10 | 1', 'B | 12 | 2', 'C | 9 | 4', 'All | 31 | 7', table='T')
        self.assert_stale(reverse(rows, ('s2', '8', '9')), ('s3', '31', 'sum'))
        self.assert_stale(reverse(segments_of('10 | 12 | 9 | 31', table='T'), ('s0', '8', '9')), ('s0', '31', 'sum'))

    def reprint(self, rows, twin_rows):
        """The twin of a table whose changed cells are each one hunk."""
        segments, hunks = segments_of(*rows, table='T'), []
        for segment, twin in zip(segments, twin_rows):
            start = 0
            for after, before in zip(segment['text'].split(' | '), twin.split(' | ')):
                if after != before:
                    hunks.append({'segmentId': segment['id'], 'start': start, 'end': start + len(after), 'before': before, 'after': after})
                start += len(after) + len(' | ')
        return closure.validate_reconstructed_twin({'segments': segments, 'noticeHunks': hunks})

    def test_counts_on_either_side_of_a_share_are_scanned(self):
        for row, twin, *expected in (
                ('45 | 9 | 20', '45 | 9 | 25', '45'), ('45 | 9 | 20', '45 | 8 | 20', '45', '20'), ('45% | 9 | 20', '45% | 8 | 20', '45%'),
                ('9 | 20 | 45', '8 | 20 | 45', '45'), ('45 | 9 | 20', '40 | 8 | 20'), ('45% | 9 | 20', '40% | 8 | 20')):
            with self.subTest(row=row, twin=twin):
                self.assert_stale(self.reprint([row], [twin]), *(('s0', raw, 'x/N') for raw in expected))

    def test_another_share_that_still_holds_explains_a_count(self):
        # 27 of 60 is 45% and 23 of 60 prints as 38%, so the 60 is a total and not 27 of 45.
        self.assert_stale(self.reprint(['60 | 27 | 45'], ['60 | 23 | 38']))
        self.assert_stale(self.reprint(['45 | 27 | 60'], ['38 | 23 | 60']))
        for twin in ('60 | 23 | 45', '60 | 23 | 39'):
            with self.subTest(twin):
                result = self.reprint(['60 | 27 | 45'], [twin])
                self.assertFalse(result['accepted'])
                self.assertEqual('45' in [raw for _, raw, _ in stale(result)], twin.endswith('45'))

    def test_a_table_row_that_gives_its_own_share_is_not_stale(self):
        for rows, first in ((('9 | 20 | 45%', '18 | 40 | 45%'), '8 | 20 | 40%'), (('45% | 9 | 20', '45% | 18 | 40'), '40% | 8 | 20'),
                            (('9 | 20 | 45', '18 | 40 | 45'), '8 | 20 | 40'), (('9 | 20 | 45%', '22 | 40 | 55%'), '8 | 20 | 40%')):
            with self.subTest(rows):
                self.assert_stale(self.reprint(rows, (first, rows[1])))
        self.assert_stale(self.reprint(('9 | 20 | 45%', '45%'), ('8 | 20 | 40%', '45%')), ('s1', '45%', 'identity'))
        # Its own row does not explain a column total away, nor a share whose own count changed.
        rows = ('7 | 15 | 21', '11 | 25 | 24', '18 | 40 | 45')
        self.assert_stale(self.reprint(rows, ('7 | 15 | 20', *rows[1:])), ('s2', '45', 'sum'))
        self.assert_stale(self.reprint(('9 | 20 | 45%', '18 | 40 | 45%'), ('8 | 20 | 40%', '17 | 40 | 45%')), ('s1', '45%', 'identity'))

    def test_a_complete_or_unrelated_document_is_clean(self):
        self.assert_stale(reverse(segments_of('Response was 9/20 (45%), 3 sites, see Table 9 and [9].'), ('s0', '8/20 (40%)', '9/20 (45%)')))
        self.assert_stale(reverse(segments_of('Response was 9/20 in 12 sites (p < 0.05).', 'Mean age was 45.'), ('s0', '11/20', '9/20')))
        self.assert_stale(reverse(segments_of('Response was 9/20 (45%).'), ('s0', '18/40', '9/20')))
        trial = 'Of 120 patients at 12 sites in 2014, 54 (45%) responded (p = 0.03; OR 2.11, 95% CI 1.10-4.02).'
        self.assert_stale(reverse(segments_of(trial), ('s0', '48 (40%)', '54 (45%)')))
        cells = segments_of('Age | 45.2 | 46.1 | 0.31', 'Male | 54 | 60 | 0.45', 'Smoker | 6 | 17 | 0.02', 'All | 120 | 118 | 0.9', table='T')
        self.assert_stale(reverse(cells, ('s1', '50', '54')))


def signal(excerpt='a', **extra):
    return {'id': 'sens-1', 'pageIndex': 0, 'family': 'D3', 'kind': 'uri', 'subtype': 'x', 'excerpt': excerpt, 'detail': 'd',
            'reported': {'b': 1, 'a': 2}, 'computed': None, **extra}


def pdf(*lines, links=()):
    with pymupdf.open() as doc:
        page = doc.new_page()
        for i, uri in enumerate(links):
            page.insert_link({'kind': pymupdf.LINK_URI, 'from': pymupdf.Rect(60, 400 + 30 * i, 200, 420 + 30 * i), 'uri': uri})
        for i, line in enumerate(lines):
            page.insert_text((60, 80 + 20 * i), line)
        return doc.tobytes()


class SensorTests(unittest.TestCase):
    def check(self, **sensors):
        return reverse(segments_of('9/20'), ('s0', '8/20', '9/20'), **sensors)

    def test_key_uses_the_fields_of_a_signal(self):
        self.assertEqual(closure.signal_key(signal(' a  b ' + 'x' * 200)),
                         (0, 'D3', 'uri', 'x', '', ('a b ' + 'x' * 200)[:120], '{"a": 2, "b": 1}'))
        base = closure.signal_key(signal())
        self.assertEqual(base, closure.signal_key(signal(id='sens-9', detail='other', computed=4)))
        for other in (signal('b'), signal(itemId='i'), signal(reported=3), signal(subtype='y'), signal(pageIndex=1)):
            self.assertNotEqual(base, closure.signal_key(other))

    def test_a_second_signal_of_the_same_kind_is_new(self):
        result = self.check(p1Signals=[signal('a')], twinSignals=[signal('a'), signal('b')])
        self.assertEqual((result['rejected'], result['reason'], result['unexpectedSignals']), (True, 'cascade_artifact', [signal('b')]))
        self.assertFalse(result['accepted'])
        result = self.check(p1Signals=[signal('a')], twinSignals=[signal('a'), signal('b')], expectedEditSignals=[signal('b')])
        self.assertEqual((result['rejected'], result['accepted'], result['sensorChecked']), (False, True, True))

    def test_a_validation_original_is_compared_directly(self):
        both = {'p1Signals': [], 'twinSignals': [signal('w')], 'expectedEditSignals': [signal('w')]}
        self.assertTrue(self.check(**both)['accepted'])
        self.assertTrue(self.check(**both, validationP0Signals=[signal('w')])['accepted'])
        self.assertEqual(self.check(**both, validationP0Signals=[])['reason'], 'cascade_artifact')

    def test_a_truncated_report_is_never_an_empty_one(self):
        cut, full = {'truncated': True, 'signals': []}, {'truncated': False, 'signals': []}
        result = self.check(p1Signals=full, twinSignals=cut)
        self.assertEqual((result['sensorTruncated'], result['accepted'], result['rejected']), (True, False, False))
        result = self.check(p1Signals=cut, twinSignals=full | {'signals': [signal()]})
        self.assertEqual((result['sensorTruncated'], result['accepted'], result['rejected']), (True, False, False))
        self.assertEqual(self.check(p1Signals=full, twinSignals=cut | {'signals': [signal()]})['reason'], 'cascade_artifact')

    def test_a_missing_side_is_an_error(self):
        for sensors in ({'twinSignals': []}, {'p1Signals': []}):
            with self.assertRaises(ValueError):
                self.check(**sensors)
        self.assertFalse(self.check()['sensorChecked'])

    def test_real_pdfs(self):
        links = ['https://doi.org/10.1000/xyz..abc', 'https://doi.org/10.1000/other..abc']
        clean, one, two = (pdf('Response was 9/20.', links=links[:n]) for n in range(3))
        kinds = [(s['pageIndex'], s['kind']) for s in closure.sensor_report(two)['signals']]
        self.assertEqual(kinds, [(0, 'malformed_doi')] * 2)
        self.assertTrue(self.check(p1Pdf=clean, twinPdf=pdf('Response was 8/20.'))['accepted'])
        for base, twin in ((clean, one), (one, two)):
            result = self.check(p1Pdf=base, twinPdf=twin)
            self.assertEqual((result['reason'], len(result['unexpectedSignals'])), ('cascade_artifact', 1))
        self.assertTrue(self.check(p1Pdf=clean, twinPdf=two, validationP0Pdf=two)['accepted'])


class CommandTests(unittest.TestCase):
    def test_both_commands(self):
        segments = segments_of('9/20')
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            (root / 'hunks.json').write_text(json.dumps({'hunks': [{'before': '1', 'after': '2', 'authorStatedCorrection': True}]}))
            (root / 'twin.json').write_text(json.dumps({'segments': segments, 'noticeHunks': [edit(segments, '9', '8', '9')]}))
            for name in ('p1', 'twin'):
                (root / f'{name}.pdf').write_bytes(pdf('Text'))
            self.assertEqual(closure.main(['classify-hunks', '--input', str(root / 'hunks.json'), '--out', str(root / 'out.json')]), 0)
            self.assertEqual(json.loads((root / 'out.json').read_text())['admittedCount'], 1)
            out, err = io.StringIO(), io.StringIO()
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                self.assertEqual(closure.main(['validate-twin', '--input', str(root / 'twin.json'), '--p1-pdf', str(root / 'p1.pdf'),
                                               '--twin-pdf', str(root / 'twin.pdf')]), 0)
                self.assertEqual(closure.main(['validate-twin', '--input', str(root / 'gone.json')]), 2)
            self.assertTrue(json.loads(out.getvalue())['sensorChecked'])
            self.assertIn('FileNotFoundError', err.getvalue())


if __name__ == '__main__':
    unittest.main()
