"""Release gate and unit checks of the self-identity firewall. No network, no model."""
import base64
import contextlib
import csv
import hashlib
import io
import json
from pathlib import Path
import socket
import sys
import tempfile
import unittest
from unittest.mock import patch
from urllib.parse import quote

import pymupdf

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'local'))
import falsify_cli
import oracle_firewall as fw
import paper_blue_sensor as sensor
import paper_claim_entailment as entailment
import paper_clinical_trials as trials
import paper_evidence
import paper_evidence_http as http
import paper_external_grounding as peg
import paper_mcp
import paper_mcp_bundle as bundle
import paper_registry_identifiers as registry
from retraction_watch_index import build_retraction_watch_db

POISON = 'LEAKED-SELF-RECORD'
KINDS = ('journal', 'notice', 'arxiv', 'pmid', 'title', 'trial')
DATE = '2021-06-15'
CONTROL = {'index': 9, 'pageIndex': 0, 'year': 2015, 'doi': '10.5555/control.1',
           'rawText': '[9] Moreno P. Soil carbon under rotational grazing. Geoderma. 2015. doi:10.5555/control.1'}
# (journal DOI, how a reference prints it, title, first author)
PAPERS = [
    ('10.1234/abc(2020)', 'doi:{doi}', 'Deep learning', 'LeCun'),
    ('10.1016/S0140-6736(97)11096-0', 'https://doi.org/{quoted}', 'Ileal hyperplasia in children', 'Wake'),
    ('10.1002/(SICI)1097-0258(19980815)17:15<1661::AID-SIM968>3.0.CO;2-2', '{doi}', 'Interim analyses: a unified view', 'Pocock'),
    ('10.1016/j.msea.2003.10.257', 'doi:10.1016/j.msea. 2003.10.257', 'Fatigue of cast alloys', 'Kim'),
    ('10.1038/s41586-020-2649-2', 'https://doi.org/{doi}?utm_source=x#sec2', 'Array programming with NumPy', 'Harris'),
    ('10.1371/journal.pone.0123456', 'doi:{double}', 'Sleep loss and memory', 'Walker'),
    ('10.1101/2020.01.30.927871', 'https://www.biorxiv.org/content/{doi}v2.full.pdf', 'Uncanny similarity of inserts', 'Pradhan'),
    ('10.21203/rs.3.rs-100956/v1', '{doi}', 'Ivermectin for early infection', 'Elgazzar'),
    ('10.1056/NEJMoa2007621', '({doi})', 'Cardiovascular disease and drug therapy', 'Mehra'),
    ('10.1126/science.aac4716', 'DOI: {upper}.', 'Estimating the reproducibility of science', 'Nosek'),
    ('10.1109/CVPR.2016.90', '[{doi}]', 'Deep residual learning for image recognition', 'He'),
    ('10.18653/v1/N19-1423', '{doi};', 'Pre-training of deep bidirectional transformers', 'Devlin'),
    ('10.1103/PhysRevLett.116.061102', '&lt;{doi}&gt;', 'Observation of gravitational waves', 'Abbott'),
    ('10.1177/0956797611417632', 'http://dx.doi.org/{doi}', 'False-positive psychology', 'Simmons'),
    ('10.3346/jkms.2020.35.e1', 'doi: {doi}', '한국 성인의 수면과 기억', '김민수'),
    ('10.1093/nar/gkaa1100', '{doi}/full', 'UniProt: the universal protein knowledgebase', 'Bateman'),
    ('10.1021/acs.jpclett.0c01234', '{doi},10.7777/other', 'Excited states of β-carotene', 'Müller'),
    ('10.1136/bmj.n71', '"{doi}"', 'The PRISMA 2020 statement', 'Page'),
    ('10.1001/jama.2020.12345', 'doi\u00a0{dashed}', 'Vitamin D and falls', "O'Brien"),
    ('10.1007/978-3-030-12345-6_7', '{dashed}', 'Causal forests', 'Wager'),
]


def _no_network(*_args, **_kwargs):
    raise AssertionError('unexpected_real_network_call')


def sha(raw):
    return hashlib.sha256(raw).hexdigest()


def paper(index):
    doi, printed, title, author = PAPERS[index]
    return {
        'doi': doi, 'title': title, 'author': author, 'notice': f'10.9{index:03d}/notice.{index}', 'arxiv': f'20{index:02d}.0{index:04d}',
        'pmid': str(30000000 + index), 'trial': f'NCT{index + 1:08d}', 'year': 2020,
        'printed': printed.format(doi=doi, quoted=quote(doi, safe=''), double=quote(quote(doi, safe=''), safe=''),
                                  upper=doi.upper(), dashed=doi.replace('-', '\u2011')),
    }


def identity(item, file_hash='a' * 64, **extra):
    return {'fileHash': file_hash, 'closureIncomplete': False, 'dois': [item['doi']], 'noticeDois': [item['notice']],
            'arxivIds': [item['arxiv']], 'pmids': [item['pmid']], 'trialIds': [item['trial']], 'normTitles': [item['title']],
            'authorSurnames': [item['author']], 'years': [item['year']], **extra}


def reference(item, kind):
    version = f"arXiv:{item['arxiv']}v3" if int(item['pmid']) % 2 else f"doi:10.48550/arXiv.{item['arxiv']}"
    text = {
        'journal': f"Anon. {item['printed']}", 'notice': f"Anon. Erratum. 2022. https://doi.org/{item['notice']}",
        'arxiv': f"Anon. {version}", 'pmid': f"Anon. PMID: {item['pmid']}",
        'title': f"{item['author']} A, Roe B. {item['title']}. J Test. 2020;1:2-3.", 'trial': f"Registry entry {item['trial']}.",
    }[kind]
    return {'index': 1, 'pageIndex': 0, 'rawText': f'[1] {text}', 'doi': None, 'year': None}


def blank_pdf(*lines):
    doc = pymupdf.open()
    page = doc.new_page(width=595, height=842)
    for number, line in enumerate(lines):
        page.insert_text((60, 72 + 16 * number), line, fontsize=9)
    raw = doc.tobytes()
    doc.close()
    return raw


def crossref_record(doi, title, **extra):
    return {'DOI': doi, 'title': [title], 'author': [{'family': 'Moreno', 'given': 'P'}],
            'published': {'date-parts': [[2015]]}, **extra}


CONTROL_RECORD = crossref_record(CONTROL['doi'], 'Soil carbon under rotational grazing')


def poisoned_transport(calls):
    """Answers the control reference; every other request gets a record that must never surface."""
    poison = crossref_record('10.6666/poison', POISON)

    def transport(provider, path):
        calls.append((provider, path))
        control = 'control.1' in path
        if provider == 'crossref':
            return 200, {'message': CONTROL_RECORD if control else {**poison, 'items': [poison]}}, 'h'
        if provider == 'europepmc':
            return 200, {'resultList': {'result': [] if control else [{'doi': '10.6666/poison', 'title': POISON}]}}, 'h'
        if provider == 'openalex':
            return 200, {'results': [] if control else [{'display_name': POISON}]}, 'h'
        return 404, None, 'h'
    return transport


class FirewallCase(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.object(socket, 'create_connection', side_effect=_no_network))
        self.store = paper_evidence.EvidenceStore()

    def prepare(self, *lines):
        raw = blank_pdf(*lines)
        return self.store.prepare(raw, sha(raw))

    def scan(self, summary, refs, own, transport, **options):
        settings = {'benchmark_mode': True, 'manuscript_date': DATE, 'include_registry_identifiers': False, **options}
        with patch.object(sensor, 'list_references', return_value={'references': refs}):
            return sensor.run_blue_sensor(summary['paperId'], summary['fileHash'], store=self.store, include_external_oracle=True,
                                          bib_transport=transport, self_identity=own, **settings)


class ReleaseGateTests(FirewallCase):
    """20 distinct papers x 6 identifier types; provider checks are counted apart from papers."""

    def test_pre_request_gate_across_sensor_channels(self):
        blocked = 0
        for index in range(len(PAPERS)):
            item = paper(index)
            summary = self.prepare(f"Trial {item['trial']} enrolled 200 patients.", 'Data: https://osf.io/abcde/', f'copy {index}')
            for kind in KINDS:
                calls, registries = [], []

                def identifiers(provider, path):
                    registries.append(provider)
                    return 200, {'data': {'type': 'nodes', 'attributes': {'title': item['title']}}}, 'h'

                with self.subTest(paper=item['doi'], kind=kind):
                    report = self.scan(summary, [reference(item, kind), CONTROL], identity(item, summary['fileHash']),
                                       poisoned_transport(calls), trial_transport=_no_network, include_registry_identifiers=True,
                                       identifier_transport=identifiers)
                    pack = report['oraclePack']
                    self.assertNotIn(POISON, json.dumps(report))
                    self.assertTrue(all('control' in path.lower() or 'soil' in path.lower() for _provider, path in calls), calls)
                    self.assertEqual([ref['index'] for ref in pack['verifiedReferences']], [9])
                    self.assertEqual([check['status'] for check in pack['identifierChecks']['checks']], ['blocked_self'])
                    self.assertEqual(registries, ['osf'])
                    self.assertEqual(pack['registryComparisons'][0]['status'], 'blocked_self')
                    self.assertEqual(report['signals'], [])
                    self.assertEqual(pack['oracle']['blockedSelfCount'], 3)
                    blocked += 1
        self.assertEqual((len(PAPERS), len({row[0] for row in PAPERS}), blocked), (20, 20, 120))

    @staticmethod
    def raw_responses(item):
        """(provider, unrelated request, payload naming the paper by one identifier) for every provider that carries it."""
        other = crossref_record('10.5555/other', 'Unrelated work')
        ids = {'journal': item['doi'], 'notice': item['notice'], 'arxiv': f"10.48550/arXiv.{item['arxiv']}"}
        for doi in ids.values():
            yield 'crossref', '/works?query.bibliographic=x', {'message': {'items': [crossref_record(doi, POISON), other]}}
            yield 'crossref', '/works/10.5555%2Fz', {'message': crossref_record('10.5555/z', POISON, relation={'is-preprint-of': [{'id': doi}]})}
            yield 'crossref', '/works/10.5555%2Fz', {'message': crossref_record('10.5555/z', POISON, **{'update-to': [{'DOI': doi}]})}
            yield 'europepmc', '/search?query=x', {'resultList': {'result': [{'doi': doi, 'title': POISON}, {'title': 'Unrelated work'}]}}
            yield 'openalex', '/works?search=x', {'results': [{'doi': f'https://doi.org/{doi}', 'display_name': POISON}, {'display_name': 'Unrelated work'}]}
            yield 'openalex', '/works/x', {'doi': None, 'display_name': POISON, 'locations': [{'landing_page_url': f'https://doi.org/{doi}'}]}
            yield 'datacite', '/dois/x', {'data': {'attributes': {'doi': doi, 'titles': [{'title': POISON}]}}}
            yield 'rcsb', '/rest/v1/core/entry/4HHB', {'struct': {'title': POISON}, 'rcsb_primary_citation': {'pdbx_database_id_DOI': doi}}
        pmid = item['pmid']
        yield 'europepmc', '/search?query=x', {'resultList': {'result': [{'source': 'MED', 'id': pmid, 'title': POISON}, {'title': 'Unrelated work'}]}}
        yield 'europepmc', '/search?query=x', {'resultList': {'result': [{'title': POISON, 'commentCorrectionList': {
            'commentCorrection': [{'type': 'Erratum for', 'extId': pmid}]}}, {'title': 'Unrelated work'}]}}
        yield 'openalex', '/works/x', {'display_name': POISON, 'ids': {'pmid': f'https://pubmed.ncbi.nlm.nih.gov/{pmid}'}}
        yield 'rcsb', '/rest/v1/core/entry/4HHB', {'struct': {'title': POISON}, 'rcsb_primary_citation': {'pdbx_database_id_PubMed': int(pmid)}}
        title = item['title']
        yield 'crossref', '/works?query.bibliographic=x', {'message': {'items': [crossref_record(None, f'Correction to: {title}', abstract=POISON), other]}}
        yield 'osf', '/v2/nodes/abcde/', {'data': {'type': 'nodes', 'attributes': {'title': title, 'description': POISON}}}
        for module in ({'nctId': item['trial'], 'briefTitle': POISON}, {'nctId': 'NCT99999999', 'officialTitle': title, 'briefTitle': POISON}):
            yield 'clinicaltrials', 'NCT99999999', {'protocolSection': {'identificationModule': module}}

    def test_raw_response_gate_per_provider(self):
        checks = {}
        for index in range(len(PAPERS)):
            item = paper(index)
            firewall = fw.OracleFirewall(identity(item), benchmark_mode=True)
            for provider, path, payload in self.raw_responses(item):
                with self.subTest(paper=item['doi'], provider=provider, payload=payload):
                    before = firewall.blockedSelfCount
                    try:
                        _status, data, _sha = firewall.wrap_transport(lambda *_args: (200, payload, 'h'))(provider, path)
                    except fw.FirewallBlocked as blocked:
                        self.assertEqual(str(blocked), 'blocked_self')
                    else:
                        self.assertNotIn(POISON, json.dumps(data))
                        self.assertIn('Unrelated work', json.dumps(data))
                    self.assertEqual(firewall.blockedSelfCount, before + 1)
                    checks[provider] = checks.get(provider, 0) + 1
        self.assertEqual(set(checks), {'crossref', 'europepmc', 'openalex', 'datacite', 'rcsb', 'osf', 'clinicaltrials'})
        self.assertEqual(sum(checks.values()), 20 * 32)

    def test_full_text_gate(self):
        for index in range(len(PAPERS)):
            item = paper(index)
            wrapped = fw.OracleFirewall(identity(item)).wrap_transport
            shown = item['doi'].replace('<', '&lt;').replace('>', '&gt;')
            own = f'<article><front><article-meta><article-id pub-id-type="doi">{shown}</article-id></article-meta></front></article>'
            citing = ('<article><front><article-meta><article-id pub-id-type="doi">10.5555/citing</article-id></article-meta></front>'
                      f'<body><sec><p>Kept text. See {shown} here.</p></sec></body><back><ref-list>'
                      f'<ref id="r1"><pub-id pub-id-type="pmid">{item["pmid"]}</pub-id><comment>{POISON}</comment></ref>'
                      f'<ref id="r2"><article-title>{item["title"]}</article-title><comment>{POISON}</comment></ref>'
                      '<ref id="r3"><article-title>Unrelated work</article-title></ref></ref-list></back></article>')
            with self.subTest(paper=item['doi']):
                with self.assertRaises(fw.FirewallBlocked):
                    wrapped(lambda _path: own.encode())('/europepmc/webservices/rest/PMC55555/fullTextXML')
                _status, raw, _sha = wrapped(lambda *_args: (200, citing.encode(), 'h'))('europepmc_xml', '/PMC55555/fullTextXML')
                self.assertNotIn(POISON.encode(), raw)
                self.assertNotIn(shown.encode(), raw)
                self.assertIn(b'Unrelated work', raw)
                self.assertEqual([text for _section, text in entailment._parse_safe_xml(raw)][0], 'Kept text.')

    def test_retraction_watch_gate(self):
        with tempfile.TemporaryDirectory() as folder:
            source, db = Path(folder) / 'rw.csv', Path(folder) / 'rw.db'
            with source.open('w', encoding='utf-8', newline='') as out:
                rows = csv.writer(out)
                rows.writerow(['Record ID', 'Title', 'OriginalPaperDOI', 'RetractionDOI', 'OriginalPaperPubMedID',
                               'OriginalPaperDate', 'RetractionDate', 'RetractionNature', 'Reason'])
                for index in range(len(PAPERS)):
                    rows.writerow([index, POISON, f'10.5555/alias.{index}', paper(index)['notice'], '', '2019', '2020-01-02', 'Retraction', POISON])
            build_retraction_watch_db(source, db)
            for index in range(len(PAPERS)):
                item, summary = paper(index), self.prepare(f'copy {index}')
                alias = {'index': 1, 'pageIndex': 0, 'rawText': f'[1] Anon. doi:10.5555/alias.{index}', 'doi': f'10.5555/alias.{index}', 'year': None}

                def transport(provider, path):
                    return 200, {'message': crossref_record(f'10.5555/alias.{index}', 'Anon'), 'results': [], 'resultList': {'result': []}}, 'h'

                with self.subTest(paper=item['doi']):
                    own = identity(item, summary['fileHash'])
                    report = self.scan(summary, [alias], own, transport, retraction_watch_db=db)
                    self.assertNotIn(POISON, json.dumps(report))
                    self.assertEqual((report['signals'], report['oraclePack']['verifiedReferences']), ([], []))
                    self.assertEqual(report['oraclePack']['bibliographySummary']['counts']['blockedSelf'], 1)

    def test_mcp_gate_single_and_workspace_switch(self):
        with tempfile.TemporaryDirectory() as folder:
            entries, hashes = {}, []
            for index in range(len(PAPERS)):
                raw = blank_pdf(f'copy {index}')
                (Path(folder) / f'paper{index:02d}.pdf').write_bytes(raw)
                hashes.append(sha(raw))
                entries[sha(raw)] = {'selfIdentity': identity(paper(index), sha(raw)), 'manuscriptDate': DATE}
            mapping = Path(folder) / 'self-identity-map.json'
            mapping.write_text(json.dumps(entries), encoding='utf-8')
            args = paper_mcp._parser().parse_args(['--workspace', folder, '--oracle', '--benchmark-mode', '--self-identity-map', str(mapping)])
            with patch.object(paper_mcp, 'build_workspace_server', wraps=paper_mcp.build_workspace_server) as build:
                tools = paper_mcp._workspace_server(args)._tool_manager._tools
            session = build.call_args.args[0]
            listed = {entry['name']: entry['paperId'] for entry in tools['list_papers'].fn().structuredContent['papers'] if not entry['masked']}
            for index in range(len(PAPERS)):
                selected = tools['select_paper'].fn(listed[f'paper{index:02d}.pdf']).structuredContent
                self.assertEqual(session.file_hash, hashes[index])
                refs = [{**reference(paper(index), kind), 'index': number} for number, kind in enumerate(KINDS, 1)]
                neighbour = {**reference(paper((index + 1) % len(PAPERS)), 'pmid'), 'index': 7}
                with self.subTest(paper=paper(index)['doi']):
                    calls = []
                    with patch.object(bundle, 'list_references', return_value={'references': [*refs, neighbour, CONTROL]}), \
                            patch.object(bundle, 'fetch_json', poisoned_transport(calls)):
                        reply = tools['verify_references'].fn(selected['paperId'], maxRefs=2)
                        single = bundle.verify_references_payload(session.store, selected['paperId'], hashes[index], max_refs=2,
                                                                  benchmark_mode=True, manuscript_date=DATE,
                                                                  self_identity=entries[hashes[index]]['selfIdentity'])
                    self.assertFalse(reply.isError, reply.structuredContent)
                    self.assertEqual(reply.structuredContent['blockedSelfCount'], 6)
                    for payload in (reply.structuredContent, single):
                        status = {row['index']: row['status'] for row in payload['bibliography']['results']}
                        self.assertEqual([status[number] for number in range(1, 7)], ['blocked_self'] * 6)
                        self.assertNotEqual(status[7], 'blocked_self')  # the paper selected next is an ordinary citation here
                        self.assertEqual(status[9], 'verified_match')

    def test_unrelated_references_are_never_blocked(self):
        for index in range(len(PAPERS)):
            item = paper(index)
            firewall = fw.OracleFirewall(identity(item), benchmark_mode=True)
            unrelated = [
                CONTROL, {'rawText': f"Doe J. Notes. doi:{item['doi']}x9", 'doi': f"{item['doi']}x9"},
                {'rawText': f"Doe J. Notes. PMID: {item['pmid']}1"}, {'rawText': f"Doe J. Trial {item['trial']}1"},
                {'rawText': f"Doe J. Notes. arXiv:{item['arxiv'][:-1]}{(index + 5) % 10}"},
                {'rawText': f"Doe J. {item['title']} in zebrafish larvae under chronic light. J Test. 2020."},
                {'rawText': f"Doe J. Beyond benchmarks: {item['title']}. J Test. 2020."},
                {'rawText': 'Doe J. Erratum: Soil carbon under grazing. Geoderma. 2020. doi:10.5555/erratum.2'},
                {'rawText': f"{item['author']} A. Another study by the same group. J Test. 2020."},
            ]
            for ref in unrelated:
                with self.subTest(paper=item['doi'], ref=ref['rawText']):
                    self.assertFalse(firewall.is_self_reference(ref))


class CanonicalFormTests(unittest.TestCase):
    def test_doi_aliases(self):
        self.assertEqual(fw.canonical_doi('https://doi.org/10.1234/ABC%282020%29?utm=1#s'), '10.1234/abc(2020)')
        self.assertEqual(fw.canonical_doi('(doi:10.1234/abc(2020)).\n'), '10.1234/abc(2020)')
        self.assertIsNone(fw.canonical_doi('10.12/x'))
        self.assertEqual(fw.extract_dois_from_raw('10.1234/x%2528y%2529'), ['10.1234/x%2528y%2529', '10.1234/x%28y%29', '10.1234/x(y)'])
        self.assertEqual(fw.extract_dois_from_raw('10.1234/a;10.1234/b&amp;gt;'), ['10.1234/a', '10.1234/b&amp;gt', '10.1234/b&gt', '10.1234/b'])

    def test_truncated_doi_field_does_not_hide_the_printed_one(self):
        firewall = fw.OracleFirewall({'dois': ['10.1234/abc(2020)']})
        self.assertTrue(firewall.is_self_reference({'doi': '10.1234/abc(2020', 'rawText': 'Lee. doi:10.1234/abc(2020).'}))

    def test_arxiv_and_titles(self):
        for text, expected in (('arXiv:2001.01234v2', ('2001.01234', 'v2')), ('https://arxiv.org/abs/2001.01234', ('2001.01234', None)),
                               ('arxiv.org/pdf/2001.01234v3.pdf', ('2001.01234', 'v3')), ('10.48550/arXiv.2001.01234', ('2001.01234', None)),
                               ('hep-th/9901001', ('hep-th/9901001', None)), ('2001', None)):
            self.assertEqual(fw.canonical_arxiv(text), expected, text)
        for prefix in ('Correction to: ', 'Erratum: ', 'Corrigendum to ', 'Author Correction: ', 'Publisher Correction: ', 'Retraction Note: ', 'Retraction\u2014', 'Retraction--',
                       'Expression of Concern: ', 'Comment on ', 'Reply to ', '정정: ', 'Author Correction: Correction to: '):
            self.assertEqual(fw.canonical_title(prefix + 'The <i>Big</i> Study')[0], 'the big study', prefix)
        self.assertEqual(fw.canonical_title('Correction of scoliosis'), ('correction of scoliosis', {'correction', 'of', 'scoliosis'}))

    def test_fuzzy_title_needs_corroboration(self):
        firewall = fw.OracleFirewall({'normTitles': ['Effect of vitamin D on cancer incidence in older adults'],
                                      'authorSurnames': ['Manson'], 'years': [2019]})
        near = 'Effects of vitamin D on cancer incidence in older adults'
        self.assertTrue(firewall.is_self_reference(f'Manson J. {near}. NEJM. 2010.'))
        self.assertTrue(firewall.is_self_reference(f'Doe J. {near}. NEJM. 2020.'))
        self.assertTrue(firewall.is_self_reference(f'Doe J. Erratum: {near}. NEJM. 2010.'))
        self.assertFalse(firewall.is_self_reference(f'Doe J. {near}. NEJM. 2010.'))


class IdentityTests(FirewallCase):
    def bad_identities(self, file_hash):
        good = identity(paper(0), file_hash)
        yield None
        yield {key: value for key, value in good.items() if key != 'closureIncomplete'}
        for value in (True, 'true', None, 0):
            yield {**good, 'closureIncomplete': value}
        yield {**good, 'fileHash': 'b' * 64}
        yield {**good, 'fileHash': 'short'}
        yield {'fileHash': file_hash, 'closureIncomplete': False, 'dois': ['not a doi'], 'normTitles': ['Erratum']}

    def test_unusable_identity_or_date_makes_no_external_call(self):
        summary = self.prepare('Trial NCT00000001 and https://osf.io/abcde/')
        paper_id, file_hash = summary['paperId'], summary['fileHash']
        good, calls = identity(paper(0), file_hash), []
        cases = [(own, DATE) for own in self.bad_identities(file_hash)] + [(good, None)]
        for own, date in cases:
            options = {'self_identity': own, 'manuscript_date': date, 'benchmark_mode': True}
            with self.subTest(own=own, date=date):
                with self.assertRaisesRegex(fw.FirewallBlocked, 'blocked_missing_manuscript_date' if own is good else 'blocked_missing_identity'):
                    self.scan(summary, [CONTROL], own, poisoned_transport(calls), manuscript_date=date)
                with self.assertRaises(fw.FirewallBlocked):
                    bundle.verify_references_payload(self.store, paper_id, file_hash, transport=poisoned_transport(calls), **options)
                with self.assertRaises(fw.FirewallBlocked):
                    bundle.verify_registries_payload(self.store, paper_id, file_hash, registry_transport=calls.append, **options)
                with patch.object(sensor, 'run_blue_sensor') as run, self.assertRaisesRegex(ValueError, 'paper_evidence_request_invalid'):
                    http.query({'paperId': paper_id, 'operation': 'blue_sensor', 'includeExternalOracle': True, 'benchmarkMode': True,
                                'selfIdentity': own, 'manuscriptDate': date}, store=self.store)
                run.assert_not_called()
        self.assertEqual(calls, [])
        with patch.object(sensor, 'run_blue_sensor', return_value={}) as run:
            http.query({'paperId': paper_id, 'operation': 'blue_sensor', 'benchmarkMode': True, 'selfIdentity': good, 'manuscriptDate': DATE}, store=self.store)
        self.assertEqual({key: run.call_args.kwargs[key] for key in ('benchmark_mode', 'self_identity', 'manuscript_date')},
                         {'benchmark_mode': True, 'self_identity': good, 'manuscript_date': DATE})

    def test_closure_follows_versions_and_notices_only(self):
        rows = {
            '10.1000/a': [crossref_record('10.1000/a', 'Alpha beta gamma', relation={'has-preprint': [{'id': '10.1101/p', 'id-type': 'doi'}]},
                                          reference=[{'DOI': '10.1000/cited'}],
                                          **{'updated-by': [{'DOI': f'10.1000/n{n}', 'type': 'erratum', 'updated': {'date-parts': [[2021, 3, n + 1]]}}
                                                            for n in range(12)]}),
                          {'doi': '10.1000/a', 'pmid': '111', 'commentCorrectionList': {'commentCorrection': [
                              {'type': 'Comment in', 'source': 'MED', 'id': '222', 'reference': 'Lancet. 1998;351:611-2. doi: 10.1000/letter(1)'},
                              {'type': 'Comment on', 'extId': '333'}, {'type': 'Retraction in', 'extId': '444'}]}}],
            '444': [{'pmid': '444', 'title': 'Other paper retracted together'}, {'pmid': '444', 'title': 'Retraction\u2014Other paper retracted together', 'commentCorrectionList': {'commentCorrection': [{'type': 'Retraction of', 'extId': n} for n in ('111', '555')]}}],
        }
        built = fw.build_self_identity_closure({'dois': ['10.1101/p']}, file_hash='c' * 64, metadata_fetcher=lambda kind, value: rows.get(value, [
            crossref_record('10.1101/p', 'Alpha', relation={'is-preprint-of': [{'id': '10.1000/a'}]})] if value == '10.1101/p' else []))
        self.assertEqual(set(built['dois']), {'10.1000/a', '10.1101/p', '10.1000/letter(1)', *(f'10.1000/n{n}' for n in range(12))})
        self.assertEqual(built['pmids'], ['111', '222', '444'])
        self.assertEqual(built['normTitles'], ['alpha', 'alpha beta gamma'])
        self.assertEqual((built['firstDisclosureDate'], built['closureIncomplete']), ('2021-03-01', False))
        fw.validate_self_identity(built, expected_file_hash='C' * 64)

    def test_closure_reports_what_it_could_not_check(self):
        self.assertTrue(fw.build_self_identity_closure({'dois': ['10.1000/a']})['closureIncomplete'])
        failing = fw.build_self_identity_closure({'dois': ['10.1000/a']}, metadata_fetcher=_no_network)
        self.assertTrue(failing['closureIncomplete'])
        self.assertIsNone(failing['firstDisclosureDate'])

    def test_preprint_links_are_not_retractions(self):
        row = crossref_record('10.1000/a', 'Alpha', relation={'is-preprint-of': [{'id': '10.1000/b'}], 'has-version': [{'id': '10.1000/c'}]})
        self.assertEqual(peg._crossref_retraction_info(row, 'Alpha'), (False, None, None))
        self.assertEqual([(role, value) for role, _kind, value, _date in peg.extract_closure_relations(row)],
                         [('version', '10.1000/b'), ('version', '10.1000/c')])
        many = {'updated-by': [{'type': 'retraction', 'DOI': f'10.1000/n{n}'} for n in range(12)]}
        self.assertEqual(len(peg._crossref_retraction_info(many, '')[2]['sources']), 12)


class TerminalStatusTests(FirewallCase):
    def test_datacite_block_is_not_a_missing_doi(self):
        item, summary = paper(0), self.prepare('text')
        alias = {'index': 1, 'pageIndex': 0, 'rawText': '[1] Anon. doi:10.5555/alias', 'doi': '10.5555/alias', 'year': None}

        def transport(provider, path):
            if provider == 'datacite':
                return 200, {'data': {'attributes': {'doi': item['doi'], 'titles': [{'title': POISON}]}}}, 'h'
            return (404, None, 'h') if provider != 'europepmc' else (200, {'resultList': {'result': []}}, 'h')

        for deadline in (None, 30):
            report = self.scan(summary, [alias], identity(item, summary['fileHash']), transport, oracle_deadline_seconds=deadline)
            self.assertEqual(report['signals'], [])
            counts = report['oraclePack']['bibliographySummary']['counts']
            self.assertEqual((counts['blockedSelf'], counts['doiNotFoundInCrossref']), (1, 0))

    def test_blocked_crossref_answer_stops_the_provider_chain(self):
        item, calls = paper(0), []

        def transport(provider, path):
            calls.append(provider)
            return 200, {'message': crossref_record(item['doi'], POISON)}, 'h'

        out = peg.verify_bibliography(['Anon. doi:10.5555/alias'], transport=transport, firewall=fw.OracleFirewall(identity(item)))
        self.assertEqual((out['results'][0]['status'], calls), ('blocked_self', ['crossref']))

    def test_mcp_never_looks_a_blocked_reference_up_again(self):
        item, calls = paper(0), []
        summary = self.prepare('Mortality fell by 20% after treatment [1]. Carbon rose by 12% under grazing [9].')
        alias = {'index': 1, 'pageIndex': 0, 'rawText': '[1] Anon. doi:10.5555/alias', 'doi': '10.5555/alias', 'year': None}

        def transport(provider, path):
            calls.append((provider, path))
            record = CONTROL_RECORD if 'control' in path else crossref_record(item['doi'], POISON)
            return 200, {'message': record, 'resultList': {'result': []}, 'results': []} if provider == 'crossref' else {'resultList': {'result': []}}, 'h'

        with patch.object(bundle, 'list_references', return_value={'references': [alias, CONTROL]}):
            out = bundle.verify_references_payload(self.store, summary['paperId'], summary['fileHash'], include_claim_grounding=True, transport=transport,
                                                   self_identity=identity(item, summary['fileHash']), benchmark_mode=True, manuscript_date=DATE)
        self.assertEqual(sum('alias' in path for _provider, path in calls), 1)
        self.assertEqual(len(calls), len(set(calls)))
        self.assertEqual([row['refIndex'] for row in out['claimGroundings']['claimGroundings']], [9])
        self.assertNotIn(POISON, json.dumps(out))

    def test_blocked_registry_and_full_text_have_no_fallback(self):
        def blocked(*_args):
            calls.append(_args)
            raise fw.FirewallBlocked('blocked_self')

        calls = []
        out = registry.verify_identifiers_online('https://osf.io/abcde/ GSE12345 PDB ID: 4HHB', transport=blocked)
        self.assertEqual([check['status'] for check in out['checks']], ['blocked_self'] * 3)
        self.assertEqual((out['signals'], len(calls)), ([], 3))
        self.assertEqual(trials.fetch_trial_record('NCT00000001', transport=blocked)['status'], 'blocked_self')
        self.assertEqual(sensor._trial_record('NCT00000001', blocked)['status'], 'blocked_self')
        parsed = peg.parse_reference_entry({'index': 1, 'rawText': 'Anon. doi:10.5555/x', 'doi': '10.5555/x'})
        verified = {1: {'status': 'verified_match', 'parsed': parsed, 'retrievedRecord': {
            'doi': '10.5555/x', 'pmcid': 'PMC55555', 'abstract': 'Mortality fell by 20%.'}}}
        items, _timed_out = entailment.build_claim_groundings(['Mortality fell by 20% [1].'], [parsed], verified, xml_transport=blocked)
        self.assertEqual(items, [])


class TimeFenceTests(FirewallCase):
    def test_date_precision(self):
        for date, expected in (('2021-06-15', None), ('2021-05', None), ('2020', None), ('2021-06-16', 'after_manuscript'), ('2022', 'after_manuscript'),
                               ('2021', 'ambiguous_date_excluded'), ('2021-06', 'ambiguous_date_excluded'), (None, 'ambiguous_date_excluded')):
            self.assertEqual(fw.date_exclusion(date, DATE), expected, date)

    def retracted(self, date, **options):
        summary = self.prepare('text')
        update = {'type': 'retraction', 'DOI': '10.5555/n', **({'updated': {'date-parts': [date]}} if date else {})}

        def transport(provider, path):
            record = crossref_record(CONTROL['doi'], 'RETRACTED: Soil carbon under rotational grazing', **{'updated-by': [update]})
            return 200, {'message': record, 'resultList': {'result': []}, 'results': []}, 'h'

        own = identity(paper(0), summary['fileHash'])
        with patch.object(bundle, 'list_references', return_value={'references': [CONTROL]}):
            mcp = bundle.verify_references_payload(self.store, summary['paperId'], summary['fileHash'], transport=transport,
                                                   self_identity=own, manuscript_date=DATE, benchmark_mode=options.get('benchmark_mode', True))
        return self.scan(summary, [CONTROL], own, transport, **options), mcp

    def test_only_notices_known_to_the_manuscript_stay_active(self):
        for date, kind in (([2022, 1, 1], 'retracted_after_manuscript'), (None, 'ambiguous_date_excluded'), ([2021], 'ambiguous_date_excluded')):
            report, mcp = self.retracted(date)
            self.assertEqual(report['signals'], [], date)
            self.assertIn(kind, {hint['kind'] for hint in report['triageHints'] if 'kind' in hint})
            self.assertEqual(report['oraclePack']['verifiedReferences'][0]['title'], 'Soil carbon under rotational grazing')
            self.assertEqual(mcp['bibliography']['summary']['retractedCount'], 0)
            self.assertNotIn('RETRACTED', json.dumps(mcp))
            self.assertNotIn('retracted_after_manuscript', json.dumps(mcp))
        report, mcp = self.retracted([2020, 1, 1])
        self.assertEqual([signal['kind'] for signal in report['signals']], ['retracted_citation'])
        self.assertEqual(mcp['bibliography']['summary']['retractedCount'], 1)
        self.assertEqual([signal['kind'] for signal in self.retracted(None, benchmark_mode=False)[0]['signals']], ['retracted_citation'])

    def test_registry_snapshots_newer_than_the_manuscript_are_tagged(self):
        summary = self.prepare('Trial NCT55555555 enrolled 200 patients.')
        for updated, tagged in (('2020-01-05', False), ('2022-01-05', True), (None, True)):
            status = {'overallStatus': 'COMPLETED', 'resultsFirstPostDateStruct': {'date': '2021-01-01'},
                      **({'lastUpdatePostDateStruct': {'date': updated}} if updated else {})}
            data = {'protocolSection': {'identificationModule': {'nctId': 'NCT55555555', 'briefTitle': 'Trial'}, 'statusModule': status,
                                        'designModule': {'enrollmentInfo': {'count': 100, 'type': 'ACTUAL'}}}}
            report = self.scan(summary, [], identity(paper(0), summary['fileHash']), _no_network, trial_transport=lambda _nct: (200, data, 'h'))
            self.assertEqual([(signal['kind'], signal['postPublicationSource']) for signal in report['signals']],
                             [('enrollment_discrepancy_candidate', tagged)])
        record = trials.fetch_trial_record('NCT55555555', transport=lambda _nct: (200, data, 'h'))
        self.assertEqual((record['lastUpdatePostDate'], record['resultsFirstPostDate']), ('', '2021-01-01'))


class SelfNoticeTests(unittest.TestCase):
    OWN = identity(paper(4))

    def check(self, *pages, after=()):
        return fw.check_pdf_self_notice(pages, self.OWN, after_values=after)['contaminated']

    def test_own_notice_is_found(self):
        title = PAPERS[4][2]
        self.assertTrue(self.check(f'Author Correction: {title}\nHarris C.'))
        self.assertTrue(self.check(f'Correction\n{title}\nHarris C.\nAbstract'))
        self.assertTrue(self.check('Intro', f"See https://doi.org/{self.OWN['noticeDois'][0]}"))
        self.assertTrue(self.check(title, 'References\n1. Foo B. Bar. 2019', 'Correction\nThe recall of 0.54 should read 0.45.', after=['0.45']))
        self.assertTrue(fw.check_pdf_self_notice([['Erratum\nThe recall is 0.45.']], after_values=['0.45'])['contaminated'])

    def test_other_notices_and_ordinary_uses_pass(self):
        title = PAPERS[4][2]
        refs = 'References\n1. Harris C. Erratum: Another paper. J. 2019;0.45\nErratum: Another paper by Harris\n2. Foo B. Retraction Note: X. 2020'
        self.assertFalse(self.check(f'{title}\nHarris C.\nCorrection for multiple testing used Holm.\nRecall was 0.45', refs, after=['0.45']))
        self.assertFalse(self.check(title, 'Correction\nA correction factor of 10.45 was used.', after=['0.45']))


class CommandLineTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.pdf = self.root / 'paper.pdf'
        self.pdf.write_bytes(blank_pdf('text'))
        self.own = self.root / 'own-self-identity.json'
        self.own.write_text(json.dumps(identity(paper(0), sha(self.pdf.read_bytes()))), encoding='utf-8')

    def config(self, *argv):
        args = falsify_cli._build_parser().parse_args(['mcp-config', *map(str, argv)])
        argv = falsify_cli._mcp_config_argv(args)
        return argv, paper_mcp._parser().parse_args(argv[1:])

    def test_mcp_config_keeps_the_firewall_options(self):
        common = ('--oracle', '--benchmark-mode', '--manuscript-date', DATE)
        _argv, single = self.config('--pdf', self.pdf, '--self-identity', self.own, *common)
        self.assertEqual((single.benchmark_mode, single.manuscript_date, Path(single.self_identity)), (True, DATE, self.own.resolve()))
        _argv, workspace = self.config('--workspace', self.root, '--self-identity-map', self.own, *common)
        self.assertEqual((workspace.benchmark_mode, workspace.manuscript_date, Path(workspace.self_identity_map)), (True, DATE, self.own.resolve()))
        plain, _args = self.config('--pdf', self.pdf)
        self.assertEqual(plain[1:], ['--pdf', str(self.pdf.resolve())])

    def run_scan(self, *argv):
        out = io.TextIOWrapper(io.BytesIO(), encoding='utf-8')
        with contextlib.redirect_stdout(out), patch.object(socket, 'create_connection', side_effect=_no_network):
            code = falsify_cli.main(['blue', 'scan', '--pdf', str(self.pdf), '--oracle', *argv])
        return code, json.loads(out.buffer.getvalue())

    def test_blue_scan(self):
        code, payload = self.run_scan('--benchmark-mode', '--manuscript-date', DATE)
        self.assertEqual((code, payload['error']), (2, 'blocked_missing_identity'))
        code, payload = self.run_scan('--benchmark-mode', '--manuscript-date', DATE, '--self-identity', str(self.own))
        self.assertEqual((code, payload['sensor']['oraclePack']['oracle']['blockedSelfCount']), (0, 0))

    def test_http_prepare_and_unknown_field(self):
        store, raw = paper_evidence.EvidenceStore(), self.pdf.read_bytes()
        ready = http.prepare({'fileHash': sha(raw), 'file': base64.b64encode(raw).decode()}, store=store)
        for extra in ({'benchmarkMode': 'yes'}, {'selfIdentity': 'x'}, {'selfIdentity': identity(paper(0), 'b' * 64)}):
            with self.assertRaisesRegex(ValueError, 'paper_evidence_request_invalid'):
                http.query({'paperId': ready['paperId'], 'operation': 'blue_sensor', **extra}, store=store)


if __name__ == '__main__':
    unittest.main()
