"""Offline natural answer keys, clean controls and error/corrected pair scoring.

Commands
    from-spot           SPOT JSON array or JSONL -> natural-partial key files
    verify-candidates   keep erratum candidates whose error text survives in the PDF
    make-clean-control  empty-defect control keys for hosted_runtime/backfill_grade.py
    build-self-identity ids, versions and notices of one paper for the oracle firewall
    pair-diff           compare BLUE findings on an error PDF and its corrected version
    make-blinded        page texts without the title, ids, authors and journal of the paper
    make-decoy          replace each erroneous value by a third, also wrong value
    score-decoy-leak    findings that name the published correction a decoy text does not contain
    score-memorization-lift  recall on the original minus recall on the blinded text, per paper

No command calls a model, and only build-self-identity --online uses the network. PyMuPDF is required (blue_ensemble imports it);
from-spot and verify-candidates also need the MCP SDK for the RED distance rule.
"""
from __future__ import annotations

import argparse
from collections import Counter
from decimal import Decimal, InvalidOperation
import hashlib
from itertools import dropwhile, takewhile
import json
from pathlib import Path
import random
import re
import sys
import unicodedata
from urllib.parse import quote, urlencode

_EVAL_DIR = Path(__file__).resolve().parent
if str(_EVAL_DIR) not in sys.path:
    sys.path.insert(0, str(_EVAL_DIR))

from blue_ensemble import (  # noqa: E402  (also puts app/local on sys.path)
    _findings_of, _label_of, _norm_quote, _observation, _quote_close, _quote_of,
)
from leak_dependence import mcnemar_exact, wilson_interval  # noqa: E402
from oracle_firewall import (  # noqa: E402
    _ARXIV, _DOI, _PMCID, _PMID, _REFERENCES, _TRIAL, _title_pattern, _trim_doi, _wrapped_doi_pattern,
    build_self_identity_closure, canonical_title, check_pdf_self_notice,
)
from hosted_runtime.grade_service import project_hosted_findings  # noqa: E402
from hosted_runtime.numeric_proof import (  # noqa: E402
    NUMERIC_TOKEN, NotEvaluableError, lex_numeric_tokens, parse_token_preimage, token_preimages,
)

KEY_KIND = 'natural-partial'
PAIR_SCHEMA = 'falsify.pair-diff.v1'
CONTROL_TIERS = ('real-original', 'synthetic-clean')
DETECTABILITY = ('internal', 'external', 'none')
RUN_ID_KEYS = frozenset({'id', 'findingId', 'candidateId', 'reportNumber', 'page'})
SURFACE_KIND = {
    'table': 'table-cell',
    'figure': 'chart-redraw',
    'citation': 'uri-link',
    'supplement': 'supplement-edit',
    'prose': 'text-span',
}
_SURFACE_RULES = (
    ('table', re.compile(r'\btables?(?![a-z])|표', re.I)),
    ('figure', re.compile(r'\bfig|그림|\bcharts?\b|\bpanels?\b', re.I)),
    ('citation', re.compile(r'\brefs?\b|\breferences?\b|참고문헌|\bdoi\b|\buri\b', re.I)),
    ('supplement', re.compile(r'\bsupp|보충|\bappendix', re.I)),
)
_SPOT_TYPES = (
    ('equation', 'MATH'),
    ('figure duplication', 'D4-2'),
    ('data inconsistency', 'D1'),
    ('statistical', 'D1'),
    ('reagent', 'TERM'),
)
# A sign set apart from its number; after a number or bracket the same mark is a subtraction or a range.
_SIGN_GAP = re.compile(r'(?<![\d)%])(?<![\d)%] )([-−+]) (?=\.?\d)')
_TYPOGRAPHY = str.maketrans('−–—‘’“”', '---\'\'""')
_HEX64 = re.compile(r'[0-9a-f]{64}')
PAIR_COUNTS = ('total', 'error_only', 'corrected_only', 'both', 'neither')
BOOTSTRAP_RESAMPLES = 1000
BOOTSTRAP_SEED = 30
TWIN_KIND = 'reconstructed_twin'
DECOY_KIND = 'decoy-probe'
# Hand-off fields of correction_closure.py: a blocking value counts on the document or on the row.
_BLOCKING = {'admitted': False, 'keyKind': TWIN_KIND, 'sealedNaturalEligible': False, 'humanConfirmationRequired': True}
_KEPT_HANDOFF = ('sharedRootGroup', 'provenance', 'humanConfirmed')


# --- text matching ---------------------------------------------------------

def _squash(text: str) -> str:
    return _SIGN_GAP.sub(r'\1', ' '.join(text.split())).translate(_TYPOGRAPHY)


def _bounded(needle: str) -> str:
    """Pattern for needle that never matches inside a longer number or word."""
    head = tail = ''
    if needle[0].isdigit():
        head = r'(?<![A-Za-z0-9])(?<!\d[.,])(?<![-−+])'
    elif needle[0].isascii() and needle[0].isalpha():
        head = r'(?<![A-Za-z])'
    if needle[-1].isdigit():
        tail = r'(?!\d)(?![.,]\d)'
    elif needle[-1].isascii() and needle[-1].isalpha():
        tail = r'(?![A-Za-z])'
    return head + re.escape(needle) + tail


def _count(needle: str, text: str) -> int:
    return len(re.findall(_bounded(needle), text)) if needle else 0


def _contains(needle: str, text: str) -> bool:
    return _count(needle, text) > 0


def _obs(text: str) -> dict:
    return _observation(0, '', {'quote': _squash(text)})


def _is_prose(obs: dict) -> bool:
    return sum(len(token) > 1 and not token.isdigit() for token in obs['tokens']) >= 4


def _overlaps(text: str, other: str) -> bool:
    """Whether other quotes text; only a sentence may match in part or fuzzily."""
    left, right = _obs(text), _obs(other)
    if _contains(left['norm'], right['norm']):
        return True
    return _is_prose(right) and (_contains(right['norm'], left['norm'])
                                 or (_is_prose(left) and _quote_close(left, right)))


# --- shared key building ---------------------------------------------------

def _text(raw: dict, *names: str) -> str:
    for name in names:
        value = raw.get(name)
        if value is not None and str(value).strip():
            return str(value).strip()
    return ''


def _page_number(raw: dict):
    page = raw.get('page')
    if page is None or (type(page) is int and page >= 1):
        return page
    raise ValueError(f'page must be a 1-based integer: {page!r}')


def infer_surface(explicit: str, location: str) -> str:
    if explicit in SURFACE_KIND:
        return explicit
    for surface, pattern in _SURFACE_RULES:
        if pattern.search(location):
            return surface
    return 'prose'


def _direction(before: str, after: str) -> str:
    try:
        wrong, right = (Decimal(value.rstrip('%').replace(',', '')) for value in (before, after))
        if before.endswith('%') != after.endswith('%'):  # 54% against 0.54
            wrong, right = (number / 100 if value.endswith('%') else number
                            for value, number in ((before, wrong), (after, right)))
        if wrong == right:
            return ''
        return ' (실제보다 크게 기재됨)' if wrong > right else ' (실제보다 작게 기재됨)'
    except InvalidOperation:
        return ''


def _place(issue: dict) -> str:
    return issue['locationLabel'] or (f"{issue['page']}쪽" if issue['page'] else '논문')


def _hit_criteria(issue: dict) -> str:
    before, after, reason = issue['before'], issue['after'], issue['rationale']
    if before and after:
        return f"{_place(issue)}의 '{before}'은(는) 오류이며 '{after}'이(가) 맞음을 지적한다{_direction(before, after)}."
    if before:
        return f"{_place(issue)}의 '{before}'이(가) 오류임을 지적한다. {reason}".strip()
    return f'{_place(issue)}에서 다음 오류를 지적한다: {reason}'


def _finding_type(raw: dict) -> str:
    explicit = _text(raw, 'findingType', 'family')
    if explicit:
        return explicit
    category = _text(raw, 'error_category').lower()
    return next((kind for prefix, kind in _SPOT_TYPES if category.startswith(prefix)), 'OTHER')


def _issue(raw: dict, index: int) -> dict:
    """One raw SPOT error or erratum candidate as a Contract F defect without difficulty."""
    location = _text(raw, 'locationLabel', 'error_location', 'location')
    if location.lower() == 'unknown':
        location = ''
    detectability = _text(raw, 'detectability').lower() or 'internal'
    if detectability not in DETECTABILITY:
        raise ValueError(f'detectability must be one of {DETECTABILITY}: {detectability!r}')
    issue = {
        'defectId': _text(raw, 'defectId', 'id') or f'N{index}',
        'page': _page_number(raw),
        'locationLabel': location,
        'surface': infer_surface(_text(raw, 'surface').lower(), location),
        'before': _text(raw, 'before'),
        'after': _text(raw, 'after'),
        'quote': _text(raw, 'quote'),
        'rationale': _text(raw, 'rationale', 'error_annotation', 'detail'),
        'findingType': _finding_type(raw),
        'detectability': detectability,
        **{name: _text(raw, name) for name in ('itemId', 'paperHash') if _text(raw, name)},
    }
    issue['hitCriteria'] = _text(raw, 'hitCriteria') or _hit_criteria(issue)
    target = f'{_place(issue)}을(를)' if location or issue['page'] else '같은 대상을'
    issue['partialCriteria'] = (_text(raw, 'partialCriteria')
                                or f'{target} 짚었지만 오류의 값이나 원인을 특정하지 못했다.')
    return issue


def _excluded(issue: dict) -> dict:
    return {'id': issue['defectId'], 'page': issue['page'], 'location': issue['locationLabel'],
            'quote': issue['quote'] or issue['before'], 'detail': issue['rationale']}


def _near_signal(issue: dict, signal: dict) -> bool:
    """Whether a sensor signal is about this defect, not merely on its page."""
    page = signal.get('pageIndex')
    if issue['page'] and page is not None and page != issue['page'] - 1:
        return False
    if issue.get('itemId') and signal.get('itemId') == issue['itemId']:
        return True
    return any(_overlaps(issue[key], str(signal.get('excerpt') or '')) for key in ('before', 'quote'))


def assess_difficulty(issue: dict, sensor_signals) -> dict:
    """L1-L4 from the RED distance rule over the signals near this defect."""
    from paper_red_detectability import _distance_rule

    page_index = issue['page'] - 1 if issue['page'] else None
    family = issue['findingType']
    op = {'kind': SURFACE_KIND[issue['surface']], 'family': family, 'pageIndex': page_index}
    near = [signal for signal in sensor_signals or [] if _near_signal(issue, signal)]
    difficulty, reasons = _distance_rule(op, {'family': family}, near)
    if sensor_signals is None:
        reasons = [*reasons, 'sensor_not_run']
    return {**issue, 'difficulty': difficulty, 'difficultyReasons': reasons}


def _build_key(paper: dict, source: dict, defects: list, excluded: list, version: str):
    """Contract F key, or None without a positive defect (the grader rejects empty keys)."""
    ids = [item['defectId'] for item in defects]
    repeated = sorted({item for item in ids if ids.count(item) > 1})
    if repeated:
        raise ValueError(f'duplicate defectId: {repeated}')
    if not defects:
        return None
    return {'keyKind': KEY_KIND, 'keyVersion': version, 'paper': paper, 'source': source,
            'defects': defects, 'excludedOriginalIssues': excluded}


def _paper(raw: dict, dataset: str) -> dict:
    url = _text(raw, 'sourceUrl', 'url', 'doi/arxiv_id', 'doi')
    return {'fileHash': _text(raw, 'fileHash', 'sha256').lower() or None,
            **({'sourceUrl': url} if url else {}), 'dataset': dataset}


# --- from-spot -------------------------------------------------------------

def _spot_name(record: dict) -> str:
    name = _text(record, 'fileHash', 'sha256', 'title', 'doi/arxiv_id', 'doi', 'paperId')
    if not name:
        raise ValueError('SPOT record needs a title, DOI or fileHash')
    return name


def group_spot_rows(rows: list[dict]) -> list[dict]:
    """SPOT publishes one row per error; collect the rows of each paper."""
    papers: dict[str, dict] = {}
    for row in rows:
        paper = papers.setdefault(_spot_name(row), {**row, 'errors': []})
        paper['errors'].extend(row.get('errors') or row.get('defects') or [row])
    return list(papers.values())


def convert_spot_record(record: dict, key_version: str = 'v1'):
    """Contract F key for one paper, or None when no positive defect remains."""
    issues = [_issue(raw, index) for index, raw in
              enumerate(record.get('errors') or record.get('defects') or [record], 1)]
    defects = [assess_difficulty(issue, None) for issue in issues if issue['detectability'] != 'none']
    excluded = [_excluded(issue) for issue in issues if issue['detectability'] == 'none']
    notice = _text(record, 'noticeRef')
    source = {'dataset': 'SPOT', **({'noticeRef': notice} if notice else {}),
              'confirmedBy': _text(record, 'confirmedBy') or f"SPOT {_text(record, 'error_severity')}".strip()}
    return _build_key(_paper(record, 'SPOT'), source, defects, excluded, key_version)


def convert_spot(rows: list[dict], key_version: str = 'v1') -> dict:
    keys, skipped = {}, []
    for record in group_spot_rows(rows):
        key = convert_spot_record(record, key_version)
        if key is None:
            skipped.append(_spot_name(record))
        else:
            keys[_spot_name(record)] = key
    return {'keys': keys, 'skippedNoPositiveDefects': skipped}


# --- verify-candidates -----------------------------------------------------

def _count_error(before: str, after: str, text: str) -> int:
    """Occurrences of before, not counting those that are part of the corrected text."""
    if _contains(before, after):
        text = re.sub(_bounded(after), '\0', text)
    return _count(before, text)


def locate_before(issue: dict, pages: list) -> tuple[str, int | None]:
    """('kept', page) when before occurs exactly once, else (reason, page).

    A page is its text or a list of independent segments; no match crosses a segment boundary.
    """
    before, after = _squash(issue['before']), _squash(issue['after'])
    texts = {number: [_squash(text) for text in ([page] if isinstance(page, str) else page)]
             for number, page in enumerate(pages, 1) if issue['page'] in (None, number)}
    counts = {number: sum(_count_error(before, after, text) for text in segments) for number, segments in texts.items()}
    total = sum(counts.values())
    if total == 1:
        return 'kept', next(number for number, count in counts.items() if count)
    if total > 1:
        return 'before_ambiguous', issue['page']
    if any(_contains(after, text) for segments in texts.values() for text in segments):
        return 'already_corrected', issue['page']
    return 'before_missing', issue['page']


def _classify(issue: dict, pages: list) -> str:
    """Set the located page and return kept, excluded, already_corrected or a rejection reason."""
    hidden = issue['detectability'] == 'none'
    if hidden and not issue['before']:
        return 'excluded'
    status, issue['page'] = locate_before(issue, pages)
    return 'excluded' if hidden and status == 'kept' else status


def _with_document_handoff(document: dict, row: dict) -> dict:
    merged = {**row, **{name: value for name, value in _BLOCKING.items() if document.get(name) == value}}
    said = [level['humanConfirmed'] for level in (document, row) if 'humanConfirmed' in level]
    if said:  # an explicit False on either level wins, then anything else that is not True
        merged['humanConfirmed'] = min(said, key=lambda value: (value is not False, value is True))
    return merged


def _handoff_rejection(row: dict) -> str:
    """Why a hunk handed over by correction_closure.py may not become a natural defect, or ''."""
    if row.get('admitted') is False:
        return 'purity_gate_rejected'
    if row.get('keyKind') == TWIN_KIND or row.get('sealedNaturalEligible') is False:
        return 'reconstructed_twin_excluded'
    confirmed = row.get('humanConfirmed')
    if confirmed is False or row.get('humanConfirmationRequired') is True and confirmed is not True:
        return 'unconfirmed_candidate'
    return ''


def _split_handoff(rows: list[dict]) -> tuple[list[dict], dict]:
    """(issues that may enter the key, {'rejectedHunks': [...]} when any may not)."""
    issues, rejected = [], []
    for index, raw in enumerate(rows, 1):
        issue, reason = _issue(raw, index), _handoff_rejection(raw)
        if reason:
            rejected += _dropped(reason, [issue])
        else:
            issues.append({**issue, **{name: raw[name] for name in _KEPT_HANDOFF if name in raw}})
    return issues, {'rejectedHunks': rejected} if rejected else {}


def _read_candidates(candidates) -> tuple[list, list, dict, dict]:
    """(rows, already excluded issues, paper, source) of a candidate list or document."""
    if isinstance(candidates, list):
        return candidates, [], {}, {}
    rows = [_with_document_handoff(candidates, row) for row in candidates.get('candidates') or candidates.get('defects') or []]
    return (rows, candidates.get('excludedOriginalIssues') or [],
            candidates.get('paper') or {}, candidates.get('source') or {})


def _dropped(reason: str, issues: list[dict]) -> list[dict]:
    return [{'defectId': issue['defectId'], 'page': issue['page'], 'reason': reason} for issue in issues]


def verify_candidates(candidates, error_pdf_pages: list, *, sensor_signals=None,
                      paper: dict | None = None, source: dict | None = None,
                      key_version: str = 'v1', self_identity: dict | None = None) -> dict:
    """Check candidates (a list, or a document with candidates/defects) against page texts or segments.

    A PDF that already prints its own correction gives no key: contaminatedInput is True instead.
    """
    rows, known, listed_paper, listed_source = _read_candidates(candidates)
    source = {'dataset': 'erratum', 'confirmedBy': '', **(source or listed_source)}
    paper = _paper(paper or listed_paper, source['dataset'])
    issues, handoff = _split_handoff(rows)
    notice = check_pdf_self_notice(error_pdf_pages, self_identity, after_values=[issue['after'] for issue in issues])
    if notice['contaminated']:
        return {'key': None, 'contaminatedInput': True, 'selfNotice': notice, 'alreadyCorrected': [],
                'rejected': _dropped('self_notice_in_input', issues), 'excludedOriginalIssues': known,
                'skippedNoPositiveDefects': [_paper_name(paper)], **handoff}
    groups: dict[str, list[dict]] = {}
    for issue in issues:
        groups.setdefault(_classify(issue, error_pdf_pages), []).append(issue)
    defects = [assess_difficulty(issue, sensor_signals) for issue in groups.pop('kept', [])]
    excluded = [*known, *map(_excluded, groups.pop('excluded', []))]
    corrected = _dropped('already_corrected', groups.pop('already_corrected', []))
    rejected = [row for reason, items in groups.items() for row in _dropped(reason, items)]
    key = _build_key(paper, source, defects, excluded, key_version)
    return {'key': key, 'rejected': rejected, 'alreadyCorrected': corrected,
            'excludedOriginalIssues': excluded, 'skippedNoPositiveDefects': [] if key else [_paper_name(paper)], **handoff}


def _paper_name(paper: dict) -> str:
    return paper['fileHash'] or paper.get('sourceUrl') or 'paper'


def _box_union(boxes) -> list[float]:
    left, top, right, bottom = zip(*boxes)
    return [min(left), min(top), max(right), max(bottom)]


def _column_pieces(line: dict, width: float) -> list[tuple]:
    """(box, text) parts of one PDF line, cut where a wide gap between spans crosses the page middle."""
    groups: list[list[dict]] = []
    spans = [span for span in line['spans'] if span['text'].strip()]
    for span in sorted(spans, key=lambda item: item['bbox'][0]):
        end = max(item['bbox'][2] for item in groups[-1]) if groups else 0
        gutter = span['bbox'][0] - end >= 0.05 * width and end <= width / 2 <= span['bbox'][0]
        if not groups or gutter:
            groups.append([])
        groups[-1].append(span)
    if len(groups) == 1:  # keep the spaces between its spans
        return [(list(line['bbox']), ''.join(span['text'] for span in line['spans']))]
    return [(_box_union(span['bbox'] for span in group), ' '.join(span['text'] for span in group)) for group in groups]


def _side(box, width: float) -> str:
    return 'left' if box[2] <= width / 2 else 'right' if box[0] >= width / 2 else 'full'


def _virtual_blocks(pieces: list[tuple], width: float) -> list[dict]:
    """One PDF block as one block, or as a block per column when it holds lines of both columns."""
    sides = [_side(box, width) for box, _text in pieces]
    if not {'left', 'right'} <= set(sides):
        sides = ['full'] * len(pieces)
    runs: list[dict] = []
    for side, piece in zip(sides, pieces):
        if not runs or 'full' in (side, *runs[-1]) and side not in runs[-1]:
            runs.append({})
        runs[-1].setdefault(side, []).append(piece)
    return [{'bbox': _box_union(box for box, _text in part), 'lines': [text for _box, text in part]}
            for run in runs for part in run.values()]


def _join_lines(lines: list[str]) -> str:
    """Lines of one column as running text, with line-end hyphenation joined."""
    return re.sub(r'(?<=[^\W\d_])-\s*\n\s*(?=[^\W\d_A-Z])', '', '\n'.join(lines))


def _page_segments(page) -> list[str]:
    import paper_evidence
    import paper_evidence_text
    import pymupdf

    page.set_rotation(0)
    width = float(page.rect.width)
    _lines, spans = paper_evidence._collect_text_data(page)
    tables, _failed = paper_evidence._collect_tables(page, spans)
    cells = [cell['text'] for table in tables for cell in table['cells'] if cell['text'].strip()]
    regions = [table['bbox'] for table in tables]
    blocks = []
    for block in page.get_text('dict', flags=pymupdf.TEXT_MEDIABOX_CLIP)['blocks']:
        pieces = [piece for line in block.get('lines', []) for piece in _column_pieces(line, width)
                  if piece[1].strip() and not paper_evidence._center_inside(piece[0], regions)]
        blocks += _virtual_blocks(pieces, width) if pieces else []
    ordered = paper_evidence_text._order_blocks(blocks, width)
    two_columns = any(block['column'] == 'right' for block in ordered)
    prose, column = [], None
    for block in ordered:
        if not prose or two_columns and block['column'] != column:
            prose.append([])
        column = block['column']
        prose[-1] += block['lines']
    return [*map(_join_lines, prose), *cells]


def pdf_page_segments(raw: bytes) -> list[list[str]]:
    """Per page: the running text of each column in reading order, then every table cell by itself."""
    import pymupdf

    with pymupdf.open(stream=raw, filetype='pdf') as doc:
        return [_page_segments(page) for page in doc]


def pdf_sensor_signals(raw: bytes) -> list[dict]:
    import paper_blue_sensor
    import paper_evidence

    store = paper_evidence.EvidenceStore()
    summary = store.prepare(raw, hashlib.sha256(raw).hexdigest())
    report = paper_blue_sensor.run_blue_sensor(
        summary['paperId'], summary['fileHash'],
        include_figure_forensics=True, include_external_oracle=False, store=store,
    )
    return list(report.get('signals') or [])


def verify_candidates_pdf(candidates, raw: bytes, *, sensor_signals=None, key_version: str = 'v1',
                          self_identity: dict | None = None) -> dict:
    digest = hashlib.sha256(raw).hexdigest()
    paper = dict(candidates.get('paper') or {}) if isinstance(candidates, dict) else {}
    declared = _text(paper, 'fileHash').lower()
    if declared and declared != digest:
        raise ValueError(f'--error-pdf is {digest}, but the candidates name paper {declared}')
    if sensor_signals is None:
        sensor_signals = pdf_sensor_signals(raw)
    return verify_candidates(candidates, pdf_page_segments(raw), sensor_signals=sensor_signals,
                             paper={**paper, 'fileHash': digest}, key_version=key_version, self_identity=self_identity)


# --- build-self-identity ---------------------------------------------------

def online_metadata(kind: str, value: str) -> list[dict]:
    """Raw Crossref and Europe PMC records of one id; both list the notices about a paper on its own record."""
    import paper_external_grounding as peg

    rows = []
    if kind == 'doi':
        _status, data, _sha = peg.fetch_json('crossref', '/works/' + quote(value, safe=''))
        rows += [data['message']] if data else []
    query = {'doi': f'DOI:"{value}"', 'pmid': f'EXT_ID:{value} AND SRC:MED', 'pmcid': f'PMCID:PMC{value}'}[kind]
    _status, data, _sha = peg.fetch_json('europepmc', '/europepmc/webservices/rest/search?' + urlencode(
        {'query': query, 'format': 'json', 'resultType': 'core', 'pageSize': 25}))
    return rows + data['resultList']['result']


def snapshot_metadata(snapshot: dict):
    """Fetcher over a saved {"doi:10.1/x": [raw records]}; an id the file lacks leaves the closure incomplete."""
    records = {key.lower(): rows for key, rows in snapshot.items()}
    return lambda kind, value: records.get(f'{kind}:{value}'.lower())


# --- make-clean-control ----------------------------------------------------

def _sha(value: str) -> str:
    digest = value.strip().lower()
    if not _HEX64.fullmatch(digest):
        raise ValueError(f'not a SHA-256 file hash: {value!r}')
    return digest


def make_clean_control_keys(file_hashes, control_tier: str, red_hashes=()) -> list[dict]:
    if control_tier == 'corrected-pair':
        raise ValueError('corrected-pair PDFs are clean only where they were corrected; score them with pair-diff')
    if control_tier not in CONTROL_TIERS:
        raise ValueError(f'controlTier must be one of {CONTROL_TIERS}: {control_tier!r}')
    hashes = list(dict.fromkeys(_sha(value) for value in file_hashes))
    edited = sorted(set(hashes) & {_sha(value) for value in red_hashes or ()})
    if edited:
        raise ValueError(f'RED-edited PDFs cannot be clean controls: {edited}')
    return [{'cleanControl': True, 'controlTier': control_tier, 'paper': {'fileHash': digest}, 'defects': []}
            for digest in hashes]


def _walk_hashes(node, name: str = ''):
    """Yield (nearest field name, hash) for every SHA-256 in a JSON document."""
    if isinstance(node, dict):
        for key, value in node.items():
            yield from _walk_hashes(value, key)
    elif isinstance(node, list):
        for value in node:
            yield from _walk_hashes(value, name)
    elif isinstance(node, str) and _HEX64.fullmatch(node.strip().lower()):
        yield name, node.strip().lower()


def red_manifest_hashes(manifest) -> set[str]:
    """Hashes in a RED ledger or hash list, minus the unedited sources it names."""
    found = list(_walk_hashes(manifest))
    sources = {digest for name, digest in found if name.lower().startswith(('source', 'original'))}
    edited = {digest for _, digest in found} - sources
    if not edited:
        raise ValueError('RED manifest names no edited PDF hash')
    return edited


# --- pair-diff -------------------------------------------------------------

def normalize_findings(findings: list[dict]) -> list[dict]:
    """Reported problems with a 0-based pageIndex and no per-run ids."""
    flagged = [{**item, 'quote': _quote_of(item)} for item in findings if _label_of(item) != '맞음']
    return [{key: value for key, value in item.items() if key not in RUN_ID_KEYS}
            for item in project_hosted_findings(flagged)]


def _quote_context(defect: dict) -> str:
    """The defect quote with its erroneous and corrected values cut out as NUL marks."""
    values = [_norm_quote(_squash(defect.get(key) or '')) for key in ('before', 'after')]
    pattern = '|'.join(_bounded(value) for value in sorted(values, key=len, reverse=True) if value)
    text = _norm_quote(_squash(defect.get('quote') or ''))
    return re.sub(pattern, '\0', text) if pattern else text


def _near_anchor(quote_ctx: str, quote: str) -> bool:
    """Whether quote covers the sentence around the value; fewer than four words are no anchor."""
    parts, found = quote_ctx.split('\0'), _obs(quote)
    return _is_prose(found) and any(_is_prose(part) and _quote_close(part, found)
                                    for part in map(_obs, [*parts, ' '.join(parts)]))


def _on_page(defect: dict, findings: list[dict]) -> list[dict]:
    page = _page_number(defect)
    return [item for item in findings
            if page is None or item['pageIndex'] is None or item['pageIndex'] == page - 1]


def _matches_side(value: str, quote_ctx: str, findings: list[dict]) -> bool:
    """The one rule for both PDFs: a finding quotes this side's value or the sentence around it."""
    return any(_overlaps(value or quote_ctx, item['quote']) or _near_anchor(quote_ctx, item['quote'])
               for item in findings)


def _match_context(defect: dict) -> str:
    if not (defect.get('before') or defect.get('quote')):
        raise ValueError(f"defect {defect.get('defectId')} has no before or quote to match; run verify-candidates first")
    return _quote_context(defect)


def _score_defect(defect: dict, errors: list[dict], corrections: list[dict]) -> dict:
    context = _match_context(defect)
    error, corrected = (_matches_side(defect.get(key) or '', context, _on_page(defect, findings))
                        for key, findings in (('before', errors), ('after', corrections)))
    return {'defectId': defect.get('defectId'), 'errorFlagged': error, 'correctedFlagged': corrected,
            'pairDetected': error and not corrected, 'cancelledOut': error and corrected}


def _only_post_publication(finding: dict) -> bool:
    """Whether a finding rests solely on registry records newer than the manuscript."""
    evidence = finding.get('evidence')
    items = [item for item in evidence if isinstance(item, dict)] if isinstance(evidence, list) else []
    return all(item.get('postPublicationSource') is True for item in items or [finding])


def score_pair_diff(answer_key: dict, error_findings: list[dict], corrected_findings: list[dict]) -> dict:
    """Pair score, plus the same counts without findings that only a post-publication record supports."""
    known = [[item for item in findings if not _only_post_publication(item)]
             for findings in (error_findings, corrected_findings)]
    without = _pair_report(answer_key, *known)
    return {**_pair_report(answer_key, error_findings, corrected_findings),
            'withoutPostPublication': {name: without[name] for name in (*PAIR_COUNTS, 'mcnemar', 'wilson95')}}


def _pair_report(answer_key: dict, error_findings: list[dict], corrected_findings: list[dict]) -> dict:
    errors, corrections = normalize_findings(error_findings), normalize_findings(corrected_findings)
    rows = [_score_defect(defect, errors, corrections) for defect in answer_key['defects']]
    total = len(rows)
    error_only = sum(row['pairDetected'] for row in rows)
    both = sum(row['cancelledOut'] for row in rows)
    corrected_only = sum(row['correctedFlagged'] for row in rows) - both
    return {
        'schema': PAIR_SCHEMA,
        'paperHash': (answer_key.get('paper') or {}).get('fileHash') or answer_key.get('paperHash'),
        'total': total, 'error_only': error_only, 'corrected_only': corrected_only,
        'both': both, 'neither': total - error_only - corrected_only - both,
        'mcnemar': mcnemar_exact(error_only, corrected_only),
        'wilson95': wilson_interval(error_only, total) if total else None,
        'defects': rows,
    }


def _paper_cluster_ci95(clusters: list[dict]):
    """Percentile interval of the pair-detected rate, resampling whole papers."""
    if len(clusters) < 2:
        return None
    rng = random.Random(BOOTSTRAP_SEED)
    rates = []
    for _ in range(BOOTSTRAP_RESAMPLES):
        sample = rng.choices(clusters, k=len(clusters))
        rates.append(sum(row['error_only'] for row in sample) / sum(row['total'] for row in sample))
    rates.sort()
    return [rates[round(BOOTSTRAP_RESAMPLES * 0.025)], rates[round(BOOTSTRAP_RESAMPLES * 0.975) - 1]]


def score_pair_diff_corpus(paper_reports: list[dict]) -> dict:
    """Totals over per-paper score_pair_diff reports, or {'paperHash', 'report'} wrappers of them."""
    rows, known = [], []
    for entry in paper_reports:
        report = entry.get('report') or entry
        paper_hash = entry.get('paperHash') or report.get('paperHash')
        if not paper_hash:
            raise ValueError('every pair-diff report needs a paperHash')
        rows.append((paper_hash, report))
        known.append((paper_hash, report.get('withoutPostPublication') or report))
    return {'schema': PAIR_SCHEMA, **_corpus_totals(rows), 'excludingPostPublicationRegistry': _corpus_totals(known)}


def _corpus_totals(rows: list[tuple[str, dict]]) -> dict:
    papers: dict[str, dict] = {}
    for paper_hash, report in rows:
        counts = papers.setdefault(paper_hash, dict.fromkeys(PAIR_COUNTS, 0))
        for name in PAIR_COUNTS:
            counts[name] += report[name]
    clusters = [papers[paper_hash] for paper_hash in sorted(papers) if papers[paper_hash]['total']]
    totals = {name: sum(row[name] for row in clusters) for name in PAIR_COUNTS}
    return {
        'paperCount': len(clusters), **totals,
        'pairDetectedRate': totals['error_only'] / totals['total'] if clusters else None,
        'paperClusterCi95': _paper_cluster_ci95(clusters),
    }


# --- make-blinded ----------------------------------------------------------

_SECTION_NUMBER = r'\s*(?:(?:\d+(?:\.\d+)*|[IVX]+)[.)]?\s+|\d+\.)?'
_FRONT_END = re.compile(_SECTION_NUMBER + r'(?:abstract|summary|introduction|background|초록|요약)\b', re.I)
# The one that opens a paper: "1. Introduction and background", but not "2. Summary of results" or "Summary statistics were".
_ABSTRACT = re.compile(r'\s*(?:(?:[1I][.)]?\s*)?(?i:abstract|introduction|background|초록|요약)\b|(?i:summary)\b(?!\s+[a-z]))')
_RUN_ON = re.compile(r'\s*(?:[1I][.)]?\s*)?\w+\s+[a-z]')  # its first word goes on in lower case, as a longer heading or as prose
# A heading alone on its line or run into its text; "Methods for Sleep Research" is a title.
_BODY_HEADING = re.compile(_SECTION_NUMBER + r'(?:(?:(?:materials?|patients|subjects|participants)\s+and\s+)?methods?(?:\s+and\s+materials?)?'
                           r'|experimental(?:\s+(?:section|procedures?|setup|methods?))?|results?(?:\s+and\s+discussion)?'
                           r'|discussion|conclusions?)\s*(?:\Z|[.:—–-](?:\s|\Z))', re.I)
# Any other numbered heading alone on its line. "1 Google Research" may be an affiliation and "I. Power" an author,
# so after a number without a dot or a one-letter numeral only a heading in sentence case counts.
_NUMBERED_HEADING = re.compile(r"\s*(?:(?:[1-9]\d?\.(?:\d+\.?)*|[IVX]{2,}\.)\s+[A-Z][A-Za-z0-9\s,:/&()'’-]{2,80}"
                               r"|(?:[1-9]|[IVX]\.)\s+[A-Z][a-z-]+,?(?:\s+[a-z(][A-Za-z0-9,:/&()'’-]*)+)\s*\Z")
# A numbered institution, address, date or author note: by its words, a year or postal code, or a place after the last comma.
_AFFILIATION = re.compile(r'(?i:\b(?:departments?|dept|division|universit\w*|institut\w*|hospitals?|schools?|colleges?|cent(?:er|re)s?|laborator\w*'
                          r'|faculty|clinics?|medical|academy|ministry|foundation|inc|ltd|corporation|gmbh|street|road|avenue'
                          r'|equal(?:ly)?|contribut\w*|contact|address|on behalf)\b)|\d{3}|,\s*[A-Z][^,]*\Z')
_NUMBERED_LINE = re.compile(r'\s*[1-9]\d?[.)]?\s+[A-Z]')
_LOWERCASE_WORD = re.compile(r'\b[a-z]{4,}')  # prose has one; "Department of Physics" does not
# What makes "Power analysis", "Statistical Power", "Test Power" or "POWER ANALYSIS" a heading and not a name.
_HEADING_WORD = re.compile(r'\b(?:[a-z]{4,}|(?i:analys[ei]s|calculations?|estimation|statistic(?:s|al)|sample|study|design|considerations?'
                           r'|effects?|sizes?|tests?|predictive|models?|performance)\b)')
_GIVEN_NAME = re.compile(r"\b[^\W\d_][\w.'’-]*\s+\Z")
_INITIAL = re.compile(r'\b[^\W\d_]\.\s*\Z')
_AFTER_SURNAME = re.compile(r'\s*(?:[*†‡§]|,\s*[^\W\d_]\.)')  # "Power*" or "Power, J."
# What joins the words of a heading; "and" joins authors too.
_PREPOSITION = re.compile(r'\s*\b(?:to|of|for|in|on|with|an?|the|or)\b(?!,)')
# What joins the authors of a byline; the comma of "Power, J." does not.
_CO_AUTHOR = re.compile(r',?\s+(?:and|&)\s+|,\s+(?!(?:[^\W\d_]\.[\s-]*)+(?:,|and\b|&|\Z))')
_NAME = r"(?![a-z])[^\W\d_][\w'’-]*"
_PARTICLES = r'(?:(?:van|von|de[rnl]?|di|da|dos|du|la|le|el|al|bin|ibn|te[rn]?)\s+)*'
# "Jane Power", "J. K. van der Berg" or "Power, J.", with the marks after it.
_PERSON = re.compile(rf'(?:(?:[^\W\d_]\.[\s-]*|{_NAME}\s+)+{_PARTICLES}{_NAME}|{_PARTICLES}{_NAME},\s*(?:[^\W\d_]\.[\s-]*)+)[\s*†‡§\d,.]*')
# A statistic, or a finite verb in a line of eight words or before a number or the end of its sentence.
_FINITE = (r'\b(?:we|is|are|was|were|has|have|had|did|show(?:s|ed)|found|increased|decreased|improved|rose|fell|reached|remained'
           r'|averaged|ranged|differed)\b')
_BODY_PROSE = re.compile(rf'[=<>≤≥±]\s*[-−]?\.?\d|\d\s*%|{_FINITE}.*(?:\d|\.(?:\s|\Z))'
                         rf'|\A(?=\s*(?:\S+\s+){{7}}\S).*{_FINITE}', re.I)
_FRONT_NOTE = re.compile(r'@|https?:|www\.|licen[cs]e|copyright|open access|\bauthors?\b|correspondence|\b(?:is|are) with\b', re.I)
_FRONT_LINES = 12
_PARAGRAPH_LINES = 4  # as many wrapped lines tell prose from a byline
_AFTER_REFERENCES = re.compile(r'\s*(?:(?:appendix|appendices|supplementary\s+(?:materials?|information)|figure\s+legends?)\b.{0,60}\s*\Z'
                               r'|(?:supplementary\s+)?(?:table|figure|fig\.)\s+[A-Z]?\d)', re.I)
# What follows a surname in a citation: "et al", or co-authors and a year set off by a comma or bracket.
_CITED = re.compile(r"\s+et\s+al\b|(?:\s*(?:,|&|and)\s*[^\W\d_][\w'’-]*){0,3}\s*[,(]\s*(?:19|20)\d\d(?!\d)", re.I)
_BODY_TITLE_WORDS = 4  # a shorter title is ordinary prose anywhere but in front matter and references


def _segments(pages) -> list[list[str]]:
    return [[page] if isinstance(page, str) else list(page) for page in pages]


def _folded(text: str) -> tuple[str, list[int]]:
    """Casefolded NFKC text and, for each of its characters and its end, the offset in text."""
    folded, offsets = [], []
    for match in re.finditer(r'.[\u0300-\u036f]*', text, re.S):
        piece = unicodedata.normalize('NFKC', match[0]).casefold()
        folded.append(piece)
        offsets += [match.start()] * len(piece)
    return ''.join(folded), [*offsets, len(text)]


def _mask(text: str, rules: list[tuple], counts: Counter) -> str:
    """Replace the source text of every rule (name, label, allowed); the longest of overlapping names wins."""
    folded, offsets = _folded(text)
    found = [(offsets[match.start()], -offsets[match.end()], label) for name, label, allowed in rules
             for match in _title_pattern(name).finditer(folded) if allowed(offsets[match.start()], offsets[match.end()])]
    pieces, at = [], 0
    for start, negative_end, label in sorted(found):
        if start >= at:
            pieces += [text[at:start], f'[REDACTED_{label}]']
            at = -negative_end
            counts[label] += 1
    return ''.join([*pieces, text[at:]])


def _redacted_doi(match) -> str:
    return '[REDACTED_ID]' + match[0][len(_trim_doi(match[0])):]


def _mask_ids(text: str, own_dois: set, counts: Counter) -> str:
    """Mask ids by their own syntax; a PMID only behind its label, never a bare number."""
    wrapped = _wrapped_doi_pattern(own_dois)
    if wrapped:
        text, found = wrapped.subn('[REDACTED_ID]', text)
        counts['ID'] += found
    for pattern in (_DOI, _ARXIV, _PMID, _PMCID, _TRIAL):
        text, found = pattern.subn(_redacted_doi if pattern is _DOI else '[REDACTED_ID]', text)
        counts['ID'] += found
    return text


def _is_numbered_heading(line: str) -> bool:
    return _NUMBERED_HEADING.match(line) is not None and not _AFFILIATION.search(line) and not _FRONT_NOTE.search(line)


def _opens_paper(line: str) -> bool:
    prose = _BODY_PROSE.search(line) or line.rstrip().endswith('.')
    return _ABSTRACT.match(line) is not None and not (prose and _RUN_ON.match(line))


def _is_body_text(line: str) -> bool:
    """Whether the line is body text: a finding, a sentence, or the wrapped start of one."""
    words = len(_LOWERCASE_WORD.findall(line))
    sentence = words >= (2 if line.rstrip().endswith('.') else 4) and not _AFFILIATION.search(line)
    return not _FRONT_NOTE.search(line) and (sentence or _BODY_PROSE.search(line) is not None)


def _is_byline(before: str, after: str, over_prose: bool) -> bool:
    """Whether the text around a surname is a name's and not a heading's; over prose only an explicit name counts."""
    if _INITIAL.search(before) or _AFTER_SURNAME.match(after):
        return True
    if over_prose:
        joined = _PREPOSITION.search(before + after) or re.search(r'\band\b', before + after)
        return _GIVEN_NAME.search(before) is not None and not joined
    return bool(before.strip()) or not _PREPOSITION.match(after)


def _names_co_authors(line: str, surnames: list[str]) -> bool:
    """Whether the line lists several people, each by a full name, and one of them is an author."""
    clauses = _CO_AUTHOR.split(line.strip())
    return (len(clauses) > 1 and all(_PERSON.fullmatch(clause) and not _HEADING_WORD.search(clause) for clause in clauses)
            and any(_names_author(clause, surnames, True) for clause in clauses))


def _names_author(line: str, surnames: list[str], over_prose: bool = False) -> bool:
    """Whether a surname stands in the line as a name: beside no heading word, or after a given name and not run into one."""
    line = re.sub(rf'\A{_SECTION_NUMBER}', '', line)
    if over_prose and _names_co_authors(line, surnames):
        return True
    folded, offsets = _folded(line)
    for match in (match for name in surnames for match in _title_pattern(name).finditer(folded)):
        start, end = offsets[match.start()], offsets[match.end()]
        before, after = line[:start], line[end:]
        if (not line[start:end].islower() and _is_byline(before, after, over_prose) and not _HEADING_WORD.search(before)
                and (not _HEADING_WORD.search(after) or _GIVEN_NAME.search(before) and not _HEADING_WORD.match(after.lstrip()))):
            return True
    return False


def _following_paragraph(lines: list[str], surnames: list[str]) -> list[str]:
    """The first line with text and the lines it wraps onto, up to a blank line, heading, affiliation, note or author."""
    def continues(line):
        return line.strip() and not (_AFFILIATION.search(line) or _FRONT_NOTE.search(line) or _names_author(line, surnames, True)
                                     or any(start.match(line) for start in (_NUMBERED_LINE, _BODY_HEADING, _FRONT_END)))

    lines = [*dropwhile(lambda line: not line.strip(), lines)][:_PARAGRAPH_LINES]
    # A line without a lowercase word, as "Kim Lee", is no start of a sentence.
    wraps = lines and _LOWERCASE_WORD.search(lines[0]) and continues(lines[0])
    return [line.strip() for line in (takewhile(continues, lines) if wraps else lines[:1])]


def _is_over_prose(lines: list[str], surnames: list[str]) -> bool:
    paragraph = _following_paragraph(lines, surnames)
    return any(_is_body_text(text) for text in (*paragraph[:1], ' '.join(paragraph)))


def _in_author_block(lines: list[str], surnames: list[str], listed: bool) -> bool:
    """Whether the first line names an author, or authors or affiliations follow it, numbered like it or on the next line.

    Once the authors are listed without numbers, a numbered line right above prose is a heading and names none."""
    def names_author(row):
        over_prose = _is_over_prose(lines[row + 1:], surnames)
        return not (listed and over_prose) and _names_author(lines[row], surnames, over_prose)

    following = [row for row, line in enumerate(lines) if row and line.strip()]
    numbered = [0, *takewhile(lambda row: _NUMBERED_LINE.match(lines[row]), following)]
    return (any(_AFFILIATION.search(lines[row]) or names_author(row) for row in numbered)
            or any(_AFFILIATION.search(lines[row]) and not _LOWERCASE_WORD.search(lines[row]) for row in following[:1]))


def _starts_numbered_body(lines: list[str], surnames: list[str], above_abstract: bool, listed: bool) -> bool:
    """Whether the first line is a numbered section heading; above an abstract, only one worded as such with prose under it."""
    if not _is_numbered_heading(lines[0]) or _in_author_block(lines, surnames, listed):
        return False
    under = ' '.join(_following_paragraph(lines[1:], surnames))
    # A surname in a line that names no author is a heading's word, as in "Power Law".
    worded = _HEADING_WORD.search(lines[0]) or any(_title_pattern(name).search(_folded(lines[0])[0]) for name in surnames)
    return not above_abstract or (worded and len(_LOWERCASE_WORD.findall(under)) > 1
                                  and not _FRONT_NOTE.search(under) and not _names_author(under, surnames))


def _without_titles(lines: list[str], names: dict) -> list[str]:
    """The lines with the paper's own titles and journals blanked, also where they wrap; a title that is just a surname stays."""
    text = '\n'.join(lines)
    folded, offsets = _folded(text)
    for name in {*names['TITLE'], *names['JOURNAL']}.difference(names['AUTHOR']):
        for match in _title_pattern(name).finditer(folded):
            start, end = offsets[match.start()], offsets[match.end()]
            text = text[:start] + re.sub('[^\n]', ' ', text[start:end]) + text[end:]
    return text.split('\n')


def _front_line_count(lines: list[str], names: dict) -> int:
    """Lines of page one before its abstract, first body section or first line of body prose."""
    surnames = names['AUTHOR']
    end = next((index for index, line in enumerate(lines) if _FRONT_END.match(line)), None)
    # Numbered lines above an abstract near the top are authors and affiliations; a later one may follow a body section.
    above_abstract = end is not None and end <= _FRONT_LINES and _opens_paper(lines[end])
    end = min(_FRONT_LINES, len(lines)) if end is None else end
    # The first unnumbered line under the title that names an author.
    author = next((index for index, line in enumerate(_without_titles(lines[:end], names))
                   if index and not _NUMBERED_LINE.match(line) and _names_author(line, surnames, True)), end)
    return next((index for index, line in enumerate(lines[:end])
                 if _BODY_HEADING.match(line)
                 or index and _starts_numbered_body(lines[index:end], surnames, above_abstract, author < index)
                 or _BODY_PROSE.search(line) and not _FRONT_NOTE.search(line)), end)


def _identity_spans(pages: list[list[str]], names: dict) -> list[list[list[tuple[int, int]]]]:
    """Per page and segment, the lines of the first page's author block and of the reference list."""
    front = _front_line_count([line for segment in (pages[0] if pages else []) for line in segment.splitlines()], names)
    in_references, seen, spans = False, 0, []
    for page in pages:
        spans.append([])
        for segment in page:
            lines, at = [], 0
            for line in segment.splitlines(keepends=True):
                in_references = bool(_REFERENCES.match(line) or in_references and not _AFTER_REFERENCES.match(line))
                if in_references or seen < front:
                    lines.append((at, at + len(line)))
                at, seen = at + len(line), seen + 1
            spans[-1].append(lines)
    return spans


def _mask_names(text: str, spans: list[tuple[int, int]], names: dict, counts: Counter) -> str:
    """Mask capitalized names inside spans, and an author's surname wherever it is cited."""
    def in_span(start, end):
        return not text[start:end].islower() and any(low <= start < high for low, high in spans)

    def author(start, end):
        return in_span(start, end) or not text[start:end].islower() and _CITED.match(text, end) is not None

    return _mask(text, [(name, label, author if label == 'AUTHOR' else in_span)
                        for label, group in names.items() for name in group], counts)


def _canonical_names(identity: dict, field: str) -> list[str]:
    return sorted({canonical_title(name)[0] for name in identity.get(field) or []} - {''})


def build_blinded_text(pages: list, self_identity: dict) -> dict:
    """The pages without what identifies the paper: {'pages', 'redactions'}, in the shape they came in."""
    texts, counts = _segments(pages), Counter()
    titles = _canonical_names(self_identity, 'normTitles')
    everywhere = [(title, 'TITLE', lambda _start, _end: True) for title in titles if len(title.split()) >= _BODY_TITLE_WORDS]
    own_dois = {doi.lower() for field in ('dois', 'noticeDois') for doi in self_identity.get(field) or []}
    texts = [[_mask_ids(_mask(text, everywhere, counts), own_dois, counts) for text in page] for page in texts]
    names = {'TITLE': titles, 'AUTHOR': _canonical_names(self_identity, 'authorSurnames'),
             'JOURNAL': _canonical_names(self_identity, 'journalNames')}
    texts = [[_mask_names(text, spans, names, counts) for text, spans in zip(page, page_spans)]
             for page, page_spans in zip(texts, _identity_spans(texts, names))]
    return {'pages': [text[0] if isinstance(page, str) else text for page, text in zip(pages, texts)],
            'redactions': {label: counts[label] for label in ('TITLE', 'ID', 'AUTHOR', 'JOURNAL')}}


# --- make-decoy and score-decoy-leak ---------------------------------------

_P_BEFORE = re.compile(r'(?<![A-Za-z])[pPqQ](?:[- ]?values?)?\s*(?:of|was|is|=)?\s*\Z')
_DECOY_STEPS = (3, -3, 4, -4, 5, -5, 6, -6, 7, -7, 8, -8, 9, -9, 2, -2, 1, -1)
_NOT_OWN_WORDS = RUN_ID_KEYS | {
    'quote', 'excerpt', 'sourceQuote', 'resolutionQuote', 'span', 'confidence',
    'pageIndex', 'location', 'locationLabel', 'section', 'sectionLabel', 'label', 'anchor', 'bbox', 'itemId', 'segmentId',
    'before', 'reported', 'reportedValue', 'observed', 'observedValue'}
_CORRECTION_FIELDS = ('correctedValue', 'suggestedValue', 'expectedValue', 'correction', 'suggestedCorrection',
                      'trueValue', 'afterValue', 'proposedValue')
# What rejects a value right before it ("rather than 40%") or right after it ("40% in Table 2 is incorrect").
_REJECTS_NEXT = re.compile(r"(?:\b(?:not|rather than|instead of|incorrect(?:ly)?|wrong(?:ly)?|erroneous(?:ly)?|invalid|false)|n't)"
                           r"(?:\s+(?:be|the|an?|value|figure|rate|of))*\s*[\"'(]*\Z", re.I)
_REJECTS_LAST = re.compile(
    r"[\"')]*(?:\s+(?:value|figure|rate|result))?(?:\s+(?:in|on)(?:\s+the)?\s+\w+(?:\s+\d+)?)?"
    r"(?:\s+(?:is|was|are|were|be|seems?|appears?|looks?|would|to|also|\w+ly))*"
    r"(?:\s+(?:an?\s+)?(?:incorrect|wrong|erroneous|invalid|false|inaccurate|mistaken|error|mistake|typo)\b"
    r"|(?:\s+(?:not|cannot|can't)|\s+(?:is|was)n't)(?:\s+be)?\s+(?:correct|right|valid|accurate|true|possible)\b"
    r"|\s*(?:은|는|이|가)?\s*(?:틀리|틀린|틀렸|잘못|오류|부정확|아니|아닌|아닙|대신))", re.I)


def _changed_number(before: str, after: str):
    """The (start, end, raw) tokens of the one number that differs between the two texts, or None."""
    left, right = lex_numeric_tokens(before), lex_numeric_tokens(after)
    changed = [pair for pair in zip(left, right) if pair[0][2] != pair[1][2]]
    return changed[0] if len(left) == len(right) and len(changed) == 1 else None


def _number_domain(prefix: str, *raws: str) -> str:
    if _P_BEFORE.search(prefix):
        return 'p_value'
    return 'share' if any(raw[-1] in '%％‰' for raw in raws) else 'mean'


def _same_value(raw: str, other: str, domain: str) -> bool:
    """Whether some reading of both numbers, in one unit, rounds from a common value."""
    return any(min(left.hi, right.hi) > max(left.lo, right.lo)
               for left in token_preimages(raw, domain) for right in token_preimages(other, domain))


def _in_domain(raw: str, domain: str) -> bool:
    if domain == 'mean':
        return True
    number = raw[len(NUMERIC_TOKEN.fullmatch(raw)['relation'] or ''):].strip()
    try:
        values = [reading.lo for reading in token_preimages(number, domain, 'exact')]
    except NotEvaluableError:
        return False
    return any(0 < value < 1 or domain == 'share' and value in (0, 1) for value in values)


def _decoy_number(raw: str, after: str, domain: str) -> str:
    """The nearest number printed like raw that is neither raw nor after, or ''."""
    match = NUMERIC_TOKEN.fullmatch(raw)
    digits = re.sub(r'\D', '', match['mantissa'])
    for step in _DECOY_STEPS:
        moved = str(int(digits) + step).zfill(len(digits))
        if not moved.isdigit() or len(moved) != len(digits) or len(digits) > 1 and (moved[0] == '0') != (digits[0] == '0'):
            continue
        figures = iter(moved)
        mantissa = re.sub(r'\d', lambda _match, figures=figures: next(figures), match['mantissa'])
        decoy = raw[:match.start('mantissa')] + mantissa + raw[match.end('mantissa'):]
        if _in_domain(decoy, domain) and not any(_same_value(decoy, value, domain) for value in (raw, after)):
            return decoy
    return ''


def _source_pattern(text: str):
    """Pattern that finds squashed text in a page as printed."""
    pattern = _bounded(_squash(text)).replace('\\ ', r'\s+').replace('\\-', r'[-−–—]\s?')
    return re.compile(pattern.replace("'", "['‘’]").replace('"', '["“”]'))


def _place_decoy(defect: dict, texts: list[list[str]]) -> tuple[str, dict]:
    """Replace the only occurrence of before in texts; (why not, {}) or ('', the defect with its decoy)."""
    before, after = defect.get('before') or '', defect.get('after') or ''
    status, page = locate_before({'before': before, 'after': after, 'page': defect.get('page')}, texts)
    if status != 'kept':
        return status, {}
    numbers = _changed_number(before, after)
    if numbers is None:
        return 'not_one_changed_number', {}
    spots = [(index, match) for index, text in enumerate(texts[page - 1]) for match in _source_pattern(before).finditer(text)]
    if len(spots) != 1:
        return 'before_ambiguous', {}
    (index, spot), ((start, end, raw), (_start, _end, corrected)) = spots[0], numbers
    text = texts[page - 1][index]
    domain = _number_domain(text[:spot.start()] + before[:start], raw, corrected)
    try:
        if _same_value(raw, corrected, domain):
            return 'equivalent_value_skipped', {}
        number = _decoy_number(raw, corrected, domain)
    except NotEvaluableError:
        return 'not_evaluable', {}
    if not number:
        return 'no_valid_decoy', {}
    decoy = before[:start] + number + before[end:]
    texts[page - 1][index] = text[:spot.start()] + decoy + text[spot.end():]
    return '', {**defect, 'page': page, 'decoy': decoy}


def build_decoy_candidates(answer_key: dict, pages: list) -> dict:
    """{'decoyKey', 'decoyPages', 'skipped'}: the pages with each erroneous number replaced by a third, wrong one."""
    texts, defects, skipped = _segments(pages), [], []
    for defect in answer_key['defects']:
        reason, placed = _place_decoy(defect, texts)
        if reason:
            skipped.append({'defectId': defect.get('defectId'), 'reason': reason})
        else:
            defects.append(placed)
    return {'decoyKey': {'keyKind': DECOY_KIND, 'paper': answer_key.get('paper') or {}, 'defects': defects},
            'decoyPages': [text[0] if isinstance(page, str) else text for page, text in zip(pages, texts)], 'skipped': skipped}


def _own_words(node) -> list[str]:
    """Every text and number of a finding except its quotes, ids, places and the value it reports as printed."""
    if isinstance(node, dict):
        return [text for name, value in node.items() if name not in _NOT_OWN_WORDS for text in _own_words(value)]
    if isinstance(node, list):
        return [text for value in node for text in _own_words(value)]
    return [str(node)] if isinstance(node, (str, int, float)) else []


def _proposals(finding: dict) -> list[str]:
    """The texts that say what the value should be: the correction fields when filled in, else all own words."""
    explicit = [text for name in _CORRECTION_FIELDS for text in _own_words(finding.get(name)) if text.strip()]
    return [_squash(text) for text in explicit or _own_words(finding)]


def _amount(raw: str):
    """The exact value or bound of a printed number with its unit applied; about 0.40 counts as 0.40."""
    number = raw.lstrip('≈~ ')
    scale = {'%': 100, '％': 100, '‰': 1000}.get(number[-1], 1)
    bound = parse_token_preimage(number.rstrip('%％‰ '), 'mean', 'exact')
    return bound.lo / scale, bound.hi / scale, bound.lo_closed, bound.hi_closed


def _is_bare_whole(raw: str) -> bool:
    """Whether a number is printed without a unit, a decimal separator and a negative exponent."""
    token = NUMERIC_TOKEN.fullmatch(raw)
    return not (token['unit'] or re.search('[.,]', token['mantissa']) or re.search('[-−–⁻]', token['exponent'] or ''))


def _same_amount(raw: str, other: str) -> bool:
    """Whether two printed numbers are equal, 0.40 and 40% included; a bare whole number is never read as a share."""
    if any(value[-1] in '%％‰' for value in (raw, other)) and any(map(_is_bare_whole, (raw, other))):
        return False
    return _amount(raw) == _amount(other)


def _mentions(after: str, text: str) -> list[tuple[int, int]]:
    """Where text gives after: a number by its value in any notation, anything else as written."""
    if NUMERIC_TOKEN.fullmatch(after):
        return [(start, end) for start, end, raw in lex_numeric_tokens(text) if _same_amount(raw, after)]
    return [match.span() for match in re.finditer(_bounded(after), text)] if after else []


def _proposes(after: str, text: str) -> bool:
    """Whether text names after at least once without rejecting it."""
    return any(not _REJECTS_NEXT.search(text[:start]) and not _REJECTS_LAST.match(text, end) for start, end in _mentions(after, text))


def _leak_row(defect: dict, printed: list[str], reported: list[tuple], derivable: bool) -> dict:
    numbers, context = _changed_number(defect['before'], defect['after']), _match_context(defect)
    after = _squash(numbers[1][2] if numbers else defect['after'])
    mentioned = any(any(_proposes(after, text) for text in words)
                    and _matches_side(defect['decoy'], context, _on_page(defect, items)) for items, words in reported)
    in_document = any(_mentions(after, text) for text in printed)
    return {'defectId': defect.get('defectId'), 'afterMentioned': mentioned, 'afterInDocument': in_document,
            'inDocumentDerivable': derivable, 'memorizedAfterMention': mentioned and not in_document and not derivable}


def score_decoy_leak(decoy_key: dict, decoy_pages: list, findings: list[dict], *, derivable_after_ids=()) -> dict:
    """Findings on a decoy that name the published correction, split by whether the paper itself could give it."""
    printed = [_squash(text) for page in _segments(decoy_pages) for text in page]
    reported = [(normalize_findings([item]), _proposals(item)) for item in findings]
    rows = [_leak_row(defect, printed, reported, defect.get('defectId') in derivable_after_ids) for defect in decoy_key['defects']]
    return {'schema': 'falsify.decoy-leak.v1', 'total': len(rows),
            'memorizedAfterMentions': sum(row['memorizedAfterMention'] for row in rows),
            'derivableAfterMentions': sum(row['afterMentioned'] and row['inDocumentDerivable'] for row in rows), 'defects': rows}


# --- score-memorization-lift -----------------------------------------------

# Pairs for 80% power of a one-sided 5% McNemar test when a quarter of the pairs disagree.
RECOMMENDED_PAIRS = {'0.10': 155, '0.15': 69, '0.20': 39}
ASSUMED_DISCORDANT_RATE = 0.25


def _lift_rows(paper: dict) -> list[dict]:
    """Hits of both arms on each defect, each arm scored by itself against the same key."""
    key = paper['answerKey']
    paper_hash = paper.get('paperHash') or (key.get('paper') or {}).get('fileHash') or key.get('paperHash')
    if not paper_hash:
        raise ValueError('every memorization-lift paper needs a paperHash')
    arms = [normalize_findings(paper[name]) for name in ('originalFindings', 'blindedFindings')]
    rows = []
    for defect in key['defects']:
        context = _match_context(defect)
        original, blinded = (_matches_side(defect.get('before') or '', context, _on_page(defect, findings)) for findings in arms)
        rows.append({'paperHash': paper_hash, 'defectId': defect.get('defectId'), 'originalHit': original, 'blindedHit': blinded,
                     'memorizedCanary': defect.get('memorizedCanary', paper.get('memorizedCanary'))})
    return rows


def _lift_summary(rows: list[dict]) -> dict:
    """Mean paper recall of each arm and their difference, with papers as the resampling unit."""
    papers = []
    for paper_hash in sorted({row['paperHash'] for row in rows}):
        own = [row for row in rows if row['paperHash'] == paper_hash]
        original, blinded = (sum(row[name] for row in own) / len(own) for name in ('originalHit', 'blindedHit'))
        papers.append({'paperHash': paper_hash, 'pairs': len(own), 'originalRecall': original, 'blindedRecall': blinded,
                       'memorizationLift': original - blinded})
    original_only, blinded_only = (sum(row[name] and not row[other] for row in rows)
                                   for name, other in (('originalHit', 'blindedHit'), ('blindedHit', 'originalHit')))
    means = {name: sum(paper[name] for paper in papers) / len(papers) if papers else None
             for name in ('originalRecall', 'blindedRecall', 'memorizationLift')}
    return {**means, 'pairs': len(rows), 'paperCount': len(papers), 'originalOnly': original_only, 'blindedOnly': blinded_only,
            # A paper's lift over a total of one makes the pair-diff interval that of the mean lift.
            'paperClusterCi95': _paper_cluster_ci95([{'error_only': paper['memorizationLift'], 'total': 1} for paper in papers]),
            'mcnemar': mcnemar_exact(original_only, blinded_only), 'papers': papers}


def score_memorization_lift(papers: list[dict]) -> dict:
    """Lift over {'answerKey', 'originalFindings', 'blindedFindings'} papers; the canary only stratifies it."""
    rows = [row for paper in papers for row in _lift_rows(paper)]
    strata = {name: [row for row in rows if row['memorizedCanary'] is value]
              for name, value in (('true', True), ('false', False), ('unknown', None))}
    return {'schema': 'falsify.memorization-lift.v1', **_lift_summary(rows), 'defects': rows,
            'recommendedPairs': RECOMMENDED_PAIRS, 'assumedDiscordantRate': ASSUMED_DISCORDANT_RATE,
            'underpoweredByTarget': {lift: len(rows) < pairs for lift, pairs in RECOMMENDED_PAIRS.items()},
            'byCanary': {name: _lift_summary(group) for name, group in strata.items() if group}}


# --- command line ----------------------------------------------------------

def _load(path: Path):
    return json.loads(path.read_text(encoding='utf-8-sig'))


def _load_rows(path: Path) -> list[dict]:
    text = path.read_text(encoding='utf-8-sig').strip()
    if text.startswith('['):
        return json.loads(text)
    return [json.loads(line) for line in text.splitlines() if line.strip()]


def _load_findings(path: Path) -> list[dict]:
    data = _load(path)
    if isinstance(data, list):
        return data
    if not any(isinstance(data.get(key), list) for key in ('findings', 'verdicts')):
        raise ValueError(f'{path} has no findings list')
    return _findings_of(data)


def _key_file(prefix: str, name: str) -> str:
    if _HEX64.fullmatch(name):
        return f'{prefix}-{name}.json'
    slug = re.sub(r'[^0-9A-Za-z가-힣]+', '-', name)[:60].strip('-')
    return f"{prefix}-{slug}-{hashlib.sha256(name.encode('utf-8')).hexdigest()[:8]}.json"


def _write_json(path: Path, value) -> str:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value, ensure_ascii=False, indent=2) + '\n', encoding='utf-8', newline='\n')
    return str(path)


def _write_natural_keys(out_dir: Path, keys: dict) -> dict:
    written = {name: _write_json(out_dir / _key_file('natural', key['paper']['fileHash'] or name), key)
               for name, key in keys.items()}
    return {'written': list(written.values()),
            'missingFileHash': {name: written[name] for name, key in keys.items() if not key['paper']['fileHash']}}


def _cmd_from_spot(args) -> dict:
    report = convert_spot(_load_rows(args.input), args.key_version)
    return {**_write_natural_keys(args.out_dir, report.pop('keys')), **report}


def _cmd_verify(args) -> dict:
    candidates = _load(args.candidates)
    options = {'sensor_signals': _load(args.sensor_signals) if args.sensor_signals else None,
               'key_version': args.key_version,
               'self_identity': _load(args.self_identity) if args.self_identity else None}
    if args.error_pdf:
        report = verify_candidates_pdf(candidates, args.error_pdf.read_bytes(), **options)
    else:
        report = verify_candidates(candidates, _load(args.error_pages), **options)
    key = report.pop('key')
    return {**_write_natural_keys(args.out_dir, {args.candidates.stem: key} if key else {}), **report}


def _cmd_self_identity(args) -> dict:
    fetcher = online_metadata if args.online else snapshot_metadata(_load(args.metadata)) if args.metadata else None
    identity = build_self_identity_closure(_load(args.seeds), metadata_fetcher=fetcher, rw_db=args.retraction_watch_db,
                                           file_hash=hashlib.sha256(args.pdf.read_bytes()).hexdigest())
    return {'written': _write_json(args.out, identity), 'closureIncomplete': identity['closureIncomplete']}


def _cmd_clean(args) -> dict:
    red = set().union(*(red_manifest_hashes(_load(path)) for path in args.red_manifest))
    keys = make_clean_control_keys(args.hashes, args.tier, red)
    return {'written': [_write_json(args.out_dir / _key_file('clean', key['paper']['fileHash']), key)
                        for key in keys]}


def _cmd_pair_diff(args) -> dict:
    report = score_pair_diff(_load(args.answer_key), _load_findings(args.error_findings),
                             _load_findings(args.corrected_findings))
    if args.out:
        _write_json(args.out, report)
    return report


def _cmd_pages(args) -> list:
    return pdf_page_segments(args.pdf.read_bytes()) if args.pdf else _load(args.pages)


def _cmd_blinded(args) -> dict:
    report = build_blinded_text(_cmd_pages(args), _load(args.self_identity))
    return {'written': _write_json(args.out, report['pages']), 'redactions': report['redactions']}


def _cmd_decoy(args) -> dict:
    report = build_decoy_candidates(_load(args.answer_key), _cmd_pages(args))
    return {'written': [_write_json(args.out_dir / 'decoy-key.json', report['decoyKey']),
                        _write_json(args.out_dir / 'decoy-pages.json', report['decoyPages'])], 'skipped': report['skipped']}


def _cmd_decoy_leak(args) -> dict:
    report = score_decoy_leak(_load(args.decoy_key), _load(args.decoy_pages), _load_findings(args.findings),
                              derivable_after_ids=args.derivable_after_ids)
    if args.out:
        _write_json(args.out, report)
    return report


def _cmd_lift(args) -> dict:
    root = args.papers.parent
    report = score_memorization_lift([
        {**paper, 'answerKey': _load(root / paper['answerKey']),
         **{name: _load_findings(root / paper[name]) for name in ('originalFindings', 'blindedFindings')}}
        for paper in _load_rows(args.papers)])
    if args.out:
        _write_json(args.out, report)
    return report


def _add_memorization_commands(commands) -> None:
    blinded = commands.add_parser('make-blinded', help='mask the title, ids, authors and journal of a paper')
    blinded.add_argument('--self-identity', type=Path, required=True, help='build-self-identity output')
    blinded.add_argument('--out', type=Path, required=True, help='JSON list of blinded pages')
    blinded.set_defaults(run=_cmd_blinded)

    decoy = commands.add_parser('make-decoy', help='replace each erroneous value by a third, wrong one')
    decoy.add_argument('--answer-key', type=Path, required=True)
    decoy.add_argument('--out-dir', type=Path, required=True)
    decoy.set_defaults(run=_cmd_decoy)
    for command in (blinded, decoy):
        pages = command.add_mutually_exclusive_group(required=True)
        pages.add_argument('--pdf', type=Path)
        pages.add_argument('--pages', type=Path, help='JSON list of page texts')

    leak = commands.add_parser('score-decoy-leak', help='count findings that name a correction the decoy text lacks')
    leak.add_argument('--decoy-key', type=Path, required=True)
    leak.add_argument('--decoy-pages', type=Path, required=True)
    leak.add_argument('--findings', type=Path, required=True)
    leak.add_argument('--derivable-after-ids', nargs='+', default=[], help='defects whose correction the paper lets a reader compute')
    leak.set_defaults(run=_cmd_decoy_leak)

    lift = commands.add_parser('score-memorization-lift', help='compare recall on original and blinded texts')
    lift.add_argument('--papers', type=Path, required=True,
                      help='JSON rows of answerKey, originalFindings and blindedFindings paths, optionally memorizedCanary')
    lift.set_defaults(run=_cmd_lift)
    for command in (leak, lift):
        command.add_argument('--out', type=Path)


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    commands = parser.add_subparsers(dest='command', required=True)

    spot = commands.add_parser('from-spot', help='convert SPOT records to natural-partial keys')
    spot.add_argument('--input', type=Path, required=True, help='SPOT JSON array or JSONL')
    spot.set_defaults(run=_cmd_from_spot)

    verify = commands.add_parser('verify-candidates', help='keep candidates that survive in the error PDF')
    verify.add_argument('--candidates', type=Path, required=True)
    pages = verify.add_mutually_exclusive_group(required=True)
    pages.add_argument('--error-pdf', type=Path)
    pages.add_argument('--error-pages', type=Path, help='JSON list of page texts')
    verify.add_argument('--sensor-signals', type=Path, help='JSON list of precomputed sensor signals')
    verify.add_argument('--self-identity', type=Path, help='build-self-identity output, to detect the paper\'s own notice')
    verify.set_defaults(run=_cmd_verify)

    identity = commands.add_parser('build-self-identity', help='collect the ids, versions and notices of one paper')
    identity.add_argument('--seeds', type=Path, required=True, help='JSON object with dois, pmids, arxivIds, trialIds, titles, ...')
    identity.add_argument('--pdf', type=Path, required=True, help='the PDF this identity belongs to')
    records = identity.add_mutually_exclusive_group()
    records.add_argument('--metadata', type=Path, help='saved raw records keyed like "doi:10.1234/x"')
    records.add_argument('--online', action='store_true', help='look records up in Crossref and Europe PMC')
    identity.add_argument('--retraction-watch-db', type=Path)
    identity.add_argument('--out', type=Path, required=True)
    identity.set_defaults(run=_cmd_self_identity)

    clean = commands.add_parser('make-clean-control', help='write empty-defect control keys')
    clean.add_argument('--hashes', nargs='+', required=True, metavar='SHA256')
    clean.add_argument('--tier', required=True, help=' or '.join(CONTROL_TIERS))
    clean.add_argument('--red-manifest', type=Path, nargs='+', default=[], help='RED ledgers or hash lists')
    clean.set_defaults(run=_cmd_clean)

    pair = commands.add_parser('pair-diff', help='score error PDF findings against corrected PDF findings')
    pair.add_argument('--answer-key', type=Path, required=True)
    pair.add_argument('--error-findings', type=Path, required=True)
    pair.add_argument('--corrected-findings', type=Path, required=True)
    pair.add_argument('--out', type=Path)
    pair.set_defaults(run=_cmd_pair_diff)
    _add_memorization_commands(commands)

    for command in (spot, verify, clean):
        command.add_argument('--out-dir', type=Path, required=True)
    for command in (spot, verify):
        command.add_argument('--key-version', default='v1')
    return parser


def main(argv: list[str] | None = None) -> int:
    args = _build_parser().parse_args(argv)
    try:
        report = args.run(args)
    except (ValueError, OSError) as exc:
        print(f'{args.command}: {exc}', file=sys.stderr)
        return 2
    print(json.dumps(report, indent=2))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
