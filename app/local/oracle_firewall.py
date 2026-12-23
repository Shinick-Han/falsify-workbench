"""Fail-closed firewall that keeps a paper's own records out of every external oracle channel."""
import calendar
from collections import deque
import datetime
import html
import re
import threading
import unicodedata
from urllib.parse import parse_qs, unquote

IDENTITY_SCHEMA = 'falsify.self-identity.v1'
_HEX64 = re.compile(r'[0-9a-fA-F]{64}\Z')
_DASHES = dict.fromkeys(map(ord, '\u2010\u2011\u2012\u2013\u2014\u2212'), '-') | dict.fromkeys(map(ord, '\u00ad\u200b\u2060\ufeff'))
# A bracketed SICI DOI keeps its < and >; any other angle bracket is markup around the DOI.
_DOI = re.compile(r'10\.\d{4,9}/(?:(?![,;]\s*(?:doi:\s*)?10\.\d{4,9}/)(?:[^\s"<>\u201c\u201d]|<(?=\d+:)|>(?=\d\.)))+', re.I)
_DOI_VIEW = re.compile(r'(?:[./](?:full|full-text|abstract|e?pdf|html|meta))+\Z|(?<=\d)/?v\d+(?:[./](?:full|full-text|abstract|e?pdf|html))*\Z')
_ARXIV_ID = r'((?:\d{4}\.\d{4,5}|[a-z][a-z-]+(?:\.[a-z]{2})?/\d{7}))(v\d+)?(?!\d)'
_ARXIV = re.compile(r'(?:arxiv\s*[:.]\s*(?:org/)?(?:(?:abs|pdf|html)/)?|\barxiv\s+(?:preprint\s+)?|\b(?:abs|pdf)/)' + _ARXIV_ID, re.I)
_PMID = re.compile(r'(?:\bpmid\s*[:#=]?\s*|\bext_id:\s*|pub-id-type="pmid"[^>]*>\s*|pubmed(?:\.ncbi\.nlm\.nih\.gov)?/)(\d{1,9})(?!\d)', re.I)
_PMCID = re.compile(r'(?<![a-z0-9])(?:PMC|pub-id-type="pmcid?"[^>]*>\s*)(\d{3,10})(?!\d)', re.I)
_TRIAL = re.compile(r'(?<![a-z0-9])(NCT\d{8})(?!\d)', re.I)
_CLOSERS = {')': '(', ']': '[', '}': '{'}
_NOTICE_WORDS = (r'(?:author\s+correction|publisher\s+correction|publisher\s+erratum|correction\s+to|corrigendum|erratum|'
                 r'retraction\s+note|expression\s+of\s+concern|comment\s+on|reply\s+to|'
                 r'(?:correction|retraction|retracted(?:\s+article)?|withdrawn)(?=\s*(?:[:\]\u2013\u2014]|--))|정정(?=[\s:：\])]|\Z))')
_NOTICE_PREFIX = re.compile(r'[\W_]*' + _NOTICE_WORDS + r'(?:\s+(?:to|for|on)\b)?[\W_]*', re.I)
_YEAR = re.compile(r'(?<!\d)(?:19|20)\d{2}(?!\d)')
_RELATIONS = {
    'is-preprint-of': 'version', 'has-preprint': 'version', 'is-version-of': 'version', 'has-version': 'version',
    'is-retracted-by': 'notice', 'has-retraction': 'notice', 'is-updated-by': 'notice', 'updated-by': 'notice',
}
_LIST_PATHS = (('message', 'items'), ('resultList', 'result'), ('results',))
_TITLE_PATHS = (
    ('title',), ('display_name',), ('attributes', 'title'), ('attributes', 'titles'), ('struct', 'title'),
    ('rcsb_primary_citation', 'title'), ('protocolSection', 'identificationModule', 'briefTitle'),
    ('protocolSection', 'identificationModule', 'officialTitle'),
)
_ID_PATHS = (
    ('doi', ('DOI',)), ('doi', ('doi',)), ('doi', ('ids', 'doi')), ('doi', ('attributes', 'doi')),
    ('doi', ('rcsb_primary_citation', 'pdbx_database_id_DOI')), ('doi', ('primary_location', 'landing_page_url')),
    ('pmid', ('pmid',)), ('pmid', ('ids', 'pmid')), ('pmid', ('rcsb_primary_citation', 'pdbx_database_id_PubMed')),
    ('pmcid', ('pmcid',)), ('pmcid', ('ids', 'pmcid')),
    ('trial', ('protocolSection', 'identificationModule', 'nctId')),
)
_FIELD_KINDS = {
    'dois': 'doi', 'doi': 'doi', 'noticeDois': 'doi', 'arxivIds': 'arxiv', 'arxivId': 'arxiv', 'arxiv': 'arxiv',
    'pmids': 'pmid', 'pmid': 'pmid', 'pmcids': 'pmcid', 'pmcid': 'pmcid',
    'trialIds': 'trial', 'trialId': 'trial', 'nctId': 'trial',
}


class FirewallBlocked(Exception):
    """A request, record or run stopped by the firewall. str(error) is the terminal status."""


# --- canonical identifiers --------------------------------------------------

def _decoded(raw):
    """The text and up to three percent/XML decodings of it."""
    levels = [str(raw or '').translate(_DASHES)]
    for _ in range(3):
        level = html.unescape(unquote(levels[-1]))
        if level == levels[-1]:
            break
        levels.append(level)
    return levels


def _trim_doi(doi):
    while True:
        cut = doi.rstrip('.,;:*\'\u2018\u2019')
        opener = _CLOSERS.get(cut[-1:])
        if opener and cut.count(cut[-1]) > cut.count(opener):
            cut = cut[:-1]
        if cut == doi:
            return doi
        doi = cut


def _dois_in(text):
    """Every reading of each DOI in one decoding: without query or fragment first, then the variants."""
    found = []
    for match in _DOI.finditer(text):
        whole = match[0].lower()
        base = _trim_doi(re.split(r'[?#]|&\w+=', whole, maxsplit=1)[0])
        found += [base, _trim_doi(whole), _trim_doi(_DOI_VIEW.sub('', base))]
    return [doi for doi in found if doi.partition('/')[2]]


def extract_dois_from_raw(raw_text):
    """All distinct DOI aliases in the text, across its encodings."""
    return list(dict.fromkeys(doi for level in _decoded(raw_text) for doi in _dois_in(level)))


def canonical_doi(raw):
    return next(iter(_dois_in(_decoded(raw)[-1])), None)


def _arxiv_in(text):
    prefixed = re.sub(r'10\.48550/arxiv\.', 'arXiv:', text, flags=re.I)
    return [(match[1].lower(), match[2].lower() if match[2] else None) for match in _ARXIV.finditer(prefixed)]


def canonical_arxiv(raw):
    """(base id, version or None), or None when the text names no arXiv paper."""
    text = _decoded(raw)[-1].strip()
    bare = re.fullmatch(_ARXIV_ID, text, re.I)
    return next(iter(_arxiv_in(f'arXiv:{text}' if bare else text)), None)


def canonical_title(raw):
    """(normalized title, its token set) without markup or notice prefixes."""
    text = unicodedata.normalize('NFKC', re.sub(r'<[^>]*>', ' ', html.unescape(str(raw or '')))).casefold()
    while match := _NOTICE_PREFIX.match(text):
        text = text[match.end():]
    tokens = re.findall(r'[^\W_]+', text)
    return ' '.join(tokens), frozenset(tokens)


def _identifiers(raw):
    found = set()
    for text in _decoded(raw):
        found.update(('doi', doi) for doi in _dois_in(text))
        found.update(('arxiv', base) for base, _version in _arxiv_in(text))
        found.update(('pmid', value.lstrip('0')) for value in _PMID.findall(text))
        found.update(('pmcid', value) for value in _PMCID.findall(text))
        found.update(('trial', value.upper()) for value in _TRIAL.findall(text))
    return found


def _identifier(kind, value):
    """Canonical (kind, value) pairs of one field whose kind is already known."""
    text = str(value or '').strip()
    if kind == 'pmid' and text.isdigit():
        text = f'PMID:{text}'
    elif kind == 'pmcid' and text.isdigit():
        text = f'PMC{text}'
    elif kind == 'arxiv' and canonical_arxiv(text):
        text = 'arXiv:' + canonical_arxiv(text)[0]
    found = _identifiers(text)
    return {pair for pair in found if pair[0] == kind or (kind == 'doi' and pair[0] == 'arxiv')}


def _values(value):
    if value is None or isinstance(value, dict):
        return []
    return list(value) if isinstance(value, (list, tuple, set, frozenset)) else [value]


def _field_identifiers(fields):
    return {pair for name, kind in _FIELD_KINDS.items() for value in _values(fields.get(name))
            for pair in _identifier(kind, value)}


# --- raw provider records ---------------------------------------------------

def _dig(node, path):
    for key in path:
        node = node.get(key) if isinstance(node, dict) else None
    return node


def _dicts(value):
    return [item for item in value if isinstance(item, dict)] if isinstance(value, list) else []


def _date_text(block):
    parts = _dig(block, ('date-parts',))
    first = parts[0] if isinstance(parts, list) and parts and isinstance(parts[0], list) else []
    numbers = [int(value) for value in first[:3] if str(value).isdigit()]
    return '-'.join(f'{value:0{4 if index == 0 else 2}d}' for index, value in enumerate(numbers)) or None


def _update_links(raw_row):
    for field, role in (('update-to', 'original'), ('updated-by', 'notice'), ('is-updated-by', 'notice')):
        for item in _dicts(raw_row.get(field)):
            yield role, 'doi', item.get('DOI') or item.get('id'), _date_text(item.get('updated'))


def _relation_links(raw_row):
    for key, role in _RELATIONS.items():
        for item in _dicts(_dig(raw_row, ('relation', key))):
            kind = str(item.get('id-type') or 'doi').lower()
            yield role, kind if kind in ('doi', 'arxiv', 'pmid', 'pmcid') else 'doi', item.get('id'), None


def _comment_role(label):
    """'... in' names the later notice, '... for/of/on' the paper it is about."""
    comment = 'comment' in label
    if label.endswith(' in'):
        return 'comment' if comment else 'notice'
    return 'commented' if comment else 'original'


def _correction_links(raw_row):
    for item in _dicts(_dig(raw_row, ('commentCorrectionList', 'commentCorrection'))):
        role = _comment_role(str(item.get('type') or '').strip().lower())
        ident = item.get('extId') or (item.get('id') if item.get('source') in (None, 'MED') else None)
        for kind, value in (('pmid', item.get('pmid') or ident), ('doi', item.get('doi') or item.get('reference'))):
            yield role, kind, value, None


def extract_closure_relations(raw_row):
    """(role, kind, canonical id, date) for each version, correction, retraction or comment link of a raw record.

    Roles: 'version', 'notice' (about this record), 'original' (this record is a notice about it),
    'comment' (on this record) and 'commented' (this record comments on it).
    """
    if not isinstance(raw_row, dict):
        return []
    links = [*_update_links(raw_row), *_relation_links(raw_row), *_correction_links(raw_row)]
    return [(role, *pair, date) for role, kind, value, date in links for pair in sorted(_identifier(kind, value))]


def _record_identifiers(record):
    found = {pair for kind, path in _ID_PATHS for pair in _identifier(kind, _dig(record, path))}
    if record.get('source') == 'MED':
        found |= _identifier('pmid', record.get('id'))
    for place in _dicts(record.get('locations')):
        found |= _identifiers(place.get('landing_page_url'))
    return found


def _record_titles(record):
    titles = []
    for path in _TITLE_PATHS:
        value = _dig(record, path)
        titles += [item.get('title') if isinstance(item, dict) else item for item in _values(value)]
    subtitles = _values(record.get('subtitle'))
    if titles and subtitles:
        titles.append(f'{titles[0]}: {subtitles[0]}')
    return [title for title in titles if isinstance(title, str) and title.strip()]


def _record_surnames(record):
    names = [item.get('family') for item in _dicts(record.get('author'))]
    names += [item.get('lastName') for item in _dicts(_dig(record, ('authorList', 'author')))]
    names += [(_dig(item, ('author', 'display_name')) or '').split(' ')[-1] for item in _dicts(record.get('authorships'))]
    names += [item.get('familyName') or str(item.get('name') or '').split(',')[0]
              for item in _dicts(_dig(record, ('attributes', 'creators')))]
    names += [part.split()[0] for part in str(record.get('authorString') or '').split(',') if part.strip()]
    return _surname_set(names)


def _record_years(record):
    values = [_date_text(record.get(key)) for key in ('published', 'published-print', 'published-online', 'issued')]
    values += [record.get('pubYear'), record.get('publication_year'), _dig(record, ('attributes', 'publicationYear'))]
    return {int(str(value)[:4]) for value in values if value and str(value)[:4].isdigit()}


def _surname_set(names):
    return {unicodedata.normalize('NFKC', str(name)).strip().casefold() for name in names if name and str(name).strip()}


# --- identity validation and closure ----------------------------------------

def _canonical_identity(identity):
    titles = {canonical_title(title)[0] for title in _values(identity.get('normTitles'))} - {''}
    return _field_identifiers(identity), titles


def validate_self_identity(identity, *, expected_file_hash=None):
    """Return the identity when it is complete and names this file, else raise blocked_missing_identity."""
    valid = isinstance(identity, dict) and identity.get('closureIncomplete') is False
    file_hash = identity.get('fileHash') if valid else None
    valid = valid and isinstance(file_hash, str) and _HEX64.match(file_hash) is not None
    if valid and expected_file_hash is not None:
        valid = file_hash.lower() == str(expected_file_hash).lower()
    if not valid or not any(_canonical_identity(identity)):
        raise FirewallBlocked('blocked_missing_identity')
    return identity


class _Closure:
    """Breadth-first walk over version, correction and retraction links until nothing new appears."""

    def __init__(self, seeds, metadata_fetcher, rw_db):
        self.fetch, self.rw_db = metadata_fetcher, rw_db
        self.nodes, self.notices, self.queue = set(), set(), deque()
        self.titles = {canonical_title(title)[0] for name in ('titles', 'normTitles') for title in _values(seeds.get(name))}
        self.surnames = _surname_set(_values(seeds.get('authorSurnames')))
        self.years = {int(year) for year in _values(seeds.get('years'))}
        self.dates = {str(date) for date in _values(seeds.get('noticeDates')) if date}
        self.incomplete = metadata_fetcher is None
        self.add(_field_identifiers(seeds))
        self.notices |= {pair for value in _values(seeds.get('noticeDois')) for pair in _identifier('doi', value)}

    def add(self, pairs, *, follow=True):
        new = set(pairs) - self.nodes
        self.nodes |= new
        if follow:
            self.queue.extend(sorted(pair for pair in new if pair[0] != 'trial'))

    def run(self):
        while self.queue:
            kind, value = self.queue.popleft()
            rows = [(row, extract_closure_relations(row)) for row in self.rows(kind, value)]
            originals = {link[1:3] for _row, links in rows for link in links if link[0] == 'original'}
            for row, links in rows:
                self.absorb(row, links, (kind, value), originals)
            if self.rw_db is not None:
                self.retraction_watch(kind, value)

    def rows(self, kind, value):
        if self.fetch is None:
            return []
        try:
            rows = self.fetch(*(('doi', f'10.48550/arxiv.{value}') if kind == 'arxiv' else (kind, value)))
        except Exception:
            rows = None
        if rows is None:
            self.incomplete = True
        return _dicts(rows)

    def absorb(self, row, links, node, originals):
        """Take in one record of node; originals are the papers any provider says node is a notice about."""
        own = _record_identifiers(row)
        roles = {link[0] for link in links if link[1:3] == node}
        if node not in own and not roles & {'version', 'notice', 'original'}:
            if 'commented' in roles:  # a comment on this paper, not a version of it
                self.add(own, follow=False)
                self.notices |= own
            return
        self.add(own)
        if originals:
            self.notices |= own
        elif node not in self.notices:
            self.surnames |= _record_surnames(row)
            self.years |= _record_years(row)
        if not self.covers_several(originals):  # a joint notice may be titled after the other paper
            self.titles |= {canonical_title(title)[0] for title in _record_titles(row)}
        self.add_originals(originals)
        for role, kind, value, date in links:
            if role in ('version', 'notice', 'comment'):
                self.add({(kind, value)}, follow=role != 'comment')
            if role in ('notice', 'comment'):
                self.notices.add((kind, value))
            if date:
                self.dates.add(date)

    @staticmethod
    def covers_several(originals):
        return any(len({_DOI_VIEW.sub('', value) for found, value in originals if found == kind}) > 1 for kind in ('doi', 'pmid'))

    def add_originals(self, originals):
        """A notice covering several papers names this one only if one of them is already known."""
        if not self.covers_several(originals):
            self.add(originals)
        elif not originals & self.nodes:
            self.incomplete = True

    def retraction_watch(self, kind, value):
        if kind not in ('doi', 'pmid'):
            return
        from retraction_watch_index import lookup_retraction_watch_closure
        rows = lookup_retraction_watch_closure(self.rw_db, **{kind + 's': [value]})
        if rows is None:
            self.incomplete = True
            return
        owners = [_identifier('doi', row['originalDoi']) | _identifier('pmid', row['originalPmid']) for row in rows]
        self.add_originals(set().union(*owners))
        for row, own in zip(rows, owners):
            if own & self.nodes:
                notice = _identifier('doi', row['retractionDoi'])
                self.add(own | notice)
                self.notices |= notice
                self.dates |= {row['retractionDate']} - {None}


def build_self_identity_closure(seeds, *, metadata_fetcher=None, rw_db=None, file_hash=None):
    """Self-identity from seed ids and every version, correction and retraction record linked to them.

    metadata_fetcher(kind, value) returns the raw records for one id ([] when there are none) and
    None, or raises, when the lookup failed.
    """
    closure = _Closure(seeds, metadata_fetcher, rw_db)
    closure.run()

    def ids(kind, pairs=closure.nodes):
        return sorted(value for found, value in pairs if found == kind)

    return {
        'schema': IDENTITY_SCHEMA, 'fileHash': file_hash or seeds.get('fileHash'),
        'dois': ids('doi'), 'noticeDois': ids('doi', closure.notices), 'arxivIds': ids('arxiv'),
        'pmids': ids('pmid'), 'pmcids': ['PMC' + value for value in ids('pmcid')], 'trialIds': ids('trial'),
        'normTitles': sorted(closure.titles - {''}), 'authorSurnames': sorted(closure.surnames),
        'years': sorted(closure.years), 'firstDisclosureDate': min(closure.dates, default=None),
        'closureIncomplete': closure.incomplete,
    }


# --- firewall ---------------------------------------------------------------

def _date_range(value):
    """(first day, last day) a YYYY, YYYY-MM or YYYY-MM-DD date can mean, else None."""
    match = re.fullmatch(r'(\d{4})(?:-(\d{2})(?:-(\d{2}))?)?', str(value or ''))
    if not match:
        return None
    year, month, day = (int(part) if part else None for part in match.groups())
    try:
        first = datetime.date(year, month or 1, day or 1)
        last_month = month or 12
        return first, datetime.date(year, last_month, day or calendar.monthrange(year, last_month)[1])
    except ValueError:
        return None


def date_exclusion(date, manuscript_date):
    """None for an event the manuscript could already know, else why it is left out."""
    event, manuscript = _date_range(date), _date_range(manuscript_date)
    if event and manuscript and event[0] > manuscript[1]:
        return 'after_manuscript'
    if event and manuscript and event[1] <= manuscript[0]:
        return None
    return 'ambiguous_date_excluded'


def _title_pattern(title):
    return re.compile(r'(?<!\w)' + r'[\W_]+'.join(map(re.escape, title.split())) + r'(?!\w)', re.I)


def _wrapped_doi_pattern(dois):
    """The blocked DOIs with a line break allowed after punctuation."""
    if not dois:
        return None
    forms = (re.sub(r'(\\?[./_()-])(?=.)', r'\1\\s*', re.escape(doi)) for doi in sorted(dois))
    return re.compile(r'(?<![\d.])(?:' + '|'.join(forms) + r')(?![^\W_]|[._/:(-][^\W_])', re.I)


_STRONG_LEFT = re.compile(r'(?:\A|[.?!)\]"\u201c\u201d\u2018]|(?:19|20)\d\d[a-z]?[.,]?)\s*\Z')
_WEAK_LEFT = re.compile(r'[,:;]\s*\Z')
_STRONG_RIGHT = re.compile(r'''\s*(?:\Z|[.?!)\]"\u201c\u201d]|\u2019(?!\w)|,["\u201d\u2019]|\(?(?:19|20)\d\d|\[|arxiv)''', re.I)
_WEAK_RIGHT = re.compile(r'\s*[,;]')
_EARLIER_TITLE = re.compile(r'\b[a-z]{2,}(?:\s+[a-z]{2,}){2}\b')
_SEGMENT = re.compile(r'[.?!:;]\s+|["\u201c\u201d]|\)\W*\s+')


def _names_in(text):
    """Capitalized words (any word in a caseless script), which is how a citation prints surnames."""
    words = re.findall(r"[^\W\d_]+(?:[-'\u2019][^\W\d_]+)*", unicodedata.normalize('NFKC', text))
    return {word.casefold() for word in words if not word[0].islower()}


def _years_in(text):
    return {int(year) for year in _YEAR.findall(text)}


class OracleFirewall:
    """Blocks one paper's own records in references, requests and raw responses."""

    def __init__(self, self_identity, *, benchmark_mode=False, manuscript_date=None, expected_file_hash=None):
        if benchmark_mode:
            validate_self_identity(self_identity, expected_file_hash=expected_file_hash)
        identity = self_identity if isinstance(self_identity, dict) else {}
        self.benchmark_mode, self.manuscript_date = benchmark_mode, manuscript_date
        self._ids, titles = _canonical_identity(identity)
        self._titles = [(title, frozenset(title.split()), _title_pattern(title)) for title in sorted(titles)]
        self._surnames = _surname_set(_values(identity.get('authorSurnames')))
        self._years = {int(year) for year in _values(identity.get('years')) if str(year).isdigit()}
        self._wrapped = _wrapped_doi_pattern({value for kind, value in self._ids if kind == 'doi'})
        self._lock = threading.Lock()
        self.blockedSelfCount = 0

    def _count(self, blocked=1):
        with self._lock:
            self.blockedSelfCount += blocked

    def block(self):
        self._count()
        raise FirewallBlocked('blocked_self')

    # titles
    def _corroborated(self, surnames, years):
        return bool(self._surnames & surnames) or any(abs(year - own) <= 1 for year in years for own in self._years)

    def _title_is_self(self, title, surnames, years):
        norm, tokens = canonical_title(title)
        for own, own_tokens, _pattern in self._titles:
            if norm == own:
                return True
            if min(len(tokens), len(own_tokens)) >= 4 and len(tokens & own_tokens) >= 0.8 * len(tokens | own_tokens):
                return _NOTICE_PREFIX.match(str(title)) is not None or self._corroborated(surnames, years)
        return False

    def _printed_title(self, raw, match, tokens):
        """Whether this occurrence is the cited title itself, not part of a longer one."""
        before, after = raw[:match.start()], raw[match.end():]
        notice = re.search(_NOTICE_WORDS + r'[\W_]*\Z', before, re.I) is not None
        left = notice or _STRONG_LEFT.search(before) is not None
        right = _STRONG_RIGHT.match(after) is not None
        if left and right and len(tokens) >= 2:
            return len(tokens) >= 4 or not _EARLIER_TITLE.search(before)
        edges = (left or _WEAK_LEFT.search(before)) and (right or _WEAK_RIGHT.match(after))
        return bool(edges and self._surnames & _names_in(before))

    def _title_in_text(self, raw):
        text = re.sub(r'^\s*(?:\[\d{1,4}\]|\d{1,4}[.)])\s*', '', unicodedata.normalize('NFKC', raw))
        for _title, tokens, pattern in self._titles:
            if any(self._printed_title(text, match, tokens) for match in pattern.finditer(text)):
                return True
        breaks = [match.span() for match in _SEGMENT.finditer(text)]
        starts, ends = [0, *(end for _start, end in breaks)], [*(start for start, _end in breaks), len(text)]
        return any(self._fuzzy_segment(text, starts[index], end)
                   for index in range(len(starts)) for end in ends[index:index + 3])

    def _fuzzy_segment(self, text, start, end):
        """A colon splits authors from a title or a title from its subtitle; only shared authors settle which."""
        rest = text[:start] + ' ' + text[end:]
        if len(canonical_title(text[start:end])[1]) < 4 or text[end:end + 1] in (':', ';'):
            return False
        if _WEAK_LEFT.search(text[:start]) and not self._surnames & _names_in(rest):
            return False
        return self._title_is_self(text[start:end], _names_in(rest), _years_in(rest))

    # references, requests and records
    def is_self_reference(self, ref):
        """Whether a bibliography entry (dict or raw line) is this paper, a version of it or a notice about it."""
        fields = ref if isinstance(ref, dict) else {'rawText': ref}
        raw = str(fields.get('rawText') or '')
        if _identifiers(raw) & self._ids or (self._wrapped and self._wrapped.search(raw)):
            return True
        if _field_identifiers(fields) & self._ids:
            return True
        years = {fields['year']} if type(fields.get('year')) is int else _years_in(raw)
        titles = [fields[name] for name in ('title', 'titleCandidate') if fields.get(name)]
        return any(self._title_is_self(title, _names_in(raw), years) for title in titles) or self._title_in_text(raw)

    def split_references(self, refs):
        """(allowed, blocked) entries; run this before any per-run reference quota."""
        allowed, blocked = [], []
        for ref in refs:
            (blocked if self.is_self_reference(ref) else allowed).append(ref)
        self._count(len(blocked))
        return allowed, blocked

    def is_self_record(self, record):
        """Whether a raw provider record is this paper, a version of it or a notice or comment about it."""
        if _record_identifiers(record) & self._ids:
            return True
        if any((kind, value) in self._ids for role, kind, value, _date in extract_closure_relations(record) if role != 'comment'):
            return True
        surnames, years = _record_surnames(record), _record_years(record)
        return any(self._title_is_self(title, surnames, years) for title in _record_titles(record))

    def _query_is_self(self, path):
        query = parse_qs(str(path).partition('?')[2])
        for text in query.get('query', []) + query.get('query.bibliographic', []) + query.get('search', []):
            quoted = re.fullmatch(r'TITLE:"(.*)"', text)
            norm = canonical_title(quoted[1] if quoted else text)[0]
            for own, _tokens, _pattern in self._titles:
                rest = norm[len(own):].split() if (norm + ' ').startswith(own + ' ') else ['?']
                if all(word in self._surnames or _YEAR.fullmatch(word) for word in rest):
                    return True
        return False

    def check_request(self, *request):
        """Raise blocked_self when a provider request names this paper."""
        text = ' '.join(map(str, request))
        if _identifiers(text) & self._ids or self._query_is_self(request[-1]):
            self.block()

    # raw responses
    def _filter_rows(self, data, path, rows, by_identifier):
        kept = [row for row in rows if not (isinstance(row, dict) and self.is_self_record(row))]
        removed = len(rows) - len(kept)
        if not removed:
            return data
        if by_identifier and not kept:
            self.block()  # the requested id is an alias of this paper
        self._count(removed)
        for key in reversed(path[1:]):
            kept = {**data[path[0]], key: kept}
        return {**data, path[0]: kept}

    def _filter_json(self, data, by_identifier):
        for path in _LIST_PATHS:
            rows = _dig(data, path)
            if isinstance(rows, list):
                data = self._filter_rows(data, path, rows, by_identifier)
        record = next((data[key] for key in ('message', 'data') if isinstance(data.get(key), dict)), data)
        if self.is_self_record(record):
            self.block()
        return data

    def _xml_is_self(self, block):
        titles = re.findall(r'<article-title\b[^>]*>(.*?)</article-title>', block, re.S)
        surnames = _surname_set(re.findall(r'<surname\b[^>]*>(.*?)</surname>', block, re.S))
        return bool(_identifiers(block) & self._ids) or any(
            self._title_is_self(title, surnames, _years_in(block)) for title in titles)

    def _filter_xml(self, raw):
        text = raw.decode('utf-8', 'surrogateescape')
        front = re.search(r'<article-meta\b.*?</article-meta>', text, re.S)
        own_ids = re.findall(r'<article-id\b.*?</article-id>', front[0], re.S) if front else []
        title = re.search(r'<title-group\b.*?</title-group>', front[0], re.S) if front else None
        if any(map(self._xml_is_self, [*own_ids, *([title[0]] if title else [])])):
            self.block()

        def strip(match):
            if not self._xml_is_self(match[0]):
                return match[0]
            self._count()
            return ''

        links = r'<(ref|related-article|related-object|ext-link)(?=[\s/>])(?:[^>]*/>|.*?</\1>)'
        text = re.sub(links, strip, text, flags=re.S)
        return _DOI.sub(strip, text).encode('utf-8', 'surrogateescape')

    def _filter(self, data, by_identifier):
        if isinstance(data, (bytes, bytearray)):
            return self._filter_xml(bytes(data))
        return self._filter_json(data, by_identifier) if isinstance(data, dict) else data

    def wrap_transport(self, transport):
        """Same call and return shape as transport, with self requests and self records blocked."""
        def guarded(*request, **options):
            self.check_request(*request)
            reply = transport(*request, **options)
            by_identifier = bool(_identifiers(' '.join(map(str, request))))
            if not isinstance(reply, tuple):
                return self._filter(reply, by_identifier)
            slot = 1 if len(reply) == 3 else 0
            return (*reply[:slot], self._filter(reply[slot], by_identifier), *reply[slot + 1:])
        return guarded

    def date_exclusion(self, date):
        """Why a benchmark run leaves out an event with this date; None keeps it."""
        return date_exclusion(date, self.manuscript_date) if self.benchmark_mode else None


def open_firewall(self_identity, *, benchmark_mode=False, manuscript_date=None, expected_file_hash=None):
    """The firewall for one run, or None when no identity was given outside benchmark mode."""
    if not benchmark_mode:
        if not self_identity:
            return None
        named = self_identity.get('fileHash') if isinstance(self_identity, dict) else ''
        if named is not None and str(named).lower() != str(expected_file_hash or named).lower():
            raise FirewallBlocked('blocked_missing_identity')  # an identity that belongs to another file
        return OracleFirewall(self_identity, manuscript_date=manuscript_date)
    firewall = OracleFirewall(self_identity, benchmark_mode=True, manuscript_date=manuscript_date,
                              expected_file_hash=expected_file_hash)
    if _date_range(manuscript_date) is None:
        raise FirewallBlocked('blocked_missing_manuscript_date')
    return firewall


# --- self-notice contamination of an input PDF ------------------------------

_BANNER = re.compile(r'\s*(?:' + _NOTICE_WORDS + r'|this\s+article\s+(?:has\s+been|was)\s+(?:corrected|retracted|withdrawn))', re.I)
_HEADING = re.compile(r'\s*(?:(?:author|publisher)\s+)?(?:correction|corrigendum|erratum|retraction(?:\s+not(?:e|ice))?|'
                      r'retracted(?:\s+article)?|expression\s+of\s+concern|정정)\s*(?::.*)?\Z', re.I)
_REFERENCES = re.compile(r'\s*(?:\d+\.?\s+)?(?:references|bibliography|works cited|literature cited|참고\s*문헌)\s*:?\s*\Z', re.I)
_BANNER_LINES = 12


def _page_lines(page):
    if isinstance(page, tuple):
        page = page[1]
    return (page if isinstance(page, str) else '\n'.join(page)).splitlines()


def _notice_banners(pages):
    """(page number, banner, following text, whether its authors count) for each notice banner.

    After the reference list starts, only a line that is just a notice heading counts, so a cited
    paper's erratum never does. A heading on the first page is read against that whole page.
    """
    in_references = False
    for number, lines in enumerate(pages, 1):
        for index, line in enumerate(lines):
            in_references = in_references or _REFERENCES.match(line) is not None
            heading = _HEADING.match(line) is not None and not (in_references and ':' in line.rstrip(': '))
            if not heading and (in_references or line.lstrip()[:1].islower() or not _BANNER.match(line)):
                continue
            window = ' '.join(lines[index:index + 1 + _BANNER_LINES])
            whole_page = heading and number == 1 and not in_references
            yield number, line.strip(), window, ' '.join(lines) if whole_page else window, heading and not in_references


def _notice_target(firewall, values, banner):
    _number, _line, window, context, authors = banner
    if _identifiers(context) & firewall._ids or any(pattern.search(context) for *_rest, pattern in firewall._titles):
        return True
    return any(value.search(window) for value in values) or bool(authors and firewall._surnames & _names_in(context))


def check_pdf_self_notice(page_texts, self_identity=None, *, after_values=()):
    """Whether the PDF already prints its own correction: {'contaminated', 'page', 'reason', 'excerpt'}."""
    identity = self_identity if isinstance(self_identity, dict) else {}
    pages, firewall = [_page_lines(page) for page in page_texts], OracleFirewall(identity)
    notices = {pair for value in _values(identity.get('noticeDois')) for pair in _identifier('doi', value)}
    for number, lines in enumerate(pages, 1):
        if notices & _identifiers('\n'.join(lines)):
            return {'contaminated': True, 'page': number, 'reason': 'self_notice_doi', 'excerpt': ''}
    values = [re.compile(r'(?<![\w.])' + r'\s+'.join(map(re.escape, str(value).split())) + r'(?!\w|\.\d)')
              for value in after_values if str(value or '').strip()]
    for banner in _notice_banners(pages):
        if _notice_target(firewall, values, banner):
            return {'contaminated': True, 'page': banner[0], 'reason': 'self_notice_banner', 'excerpt': banner[1][:200]}
    return {'contaminated': False}
