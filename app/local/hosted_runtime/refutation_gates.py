"""Typed refutations: the verifier names a kind and binds printed numbers, the host decides through gates G1 to G5.

G1 the quote occurs once in the delivered text. G2 it is not the candidate's own passage or wording. G3 the whole paper
was delivered. G4 the kind's own check, recomputed from printed numbers. G5 an optional rebuttal call.
"""
from dataclasses import dataclass, field
from fractions import Fraction
from functools import cached_property
import json
import re

import stat_exact_core as core
from paper_external_grounding import _extract_surname, _normalize_title, _surname_in_text
from red_service import MIN_NORMALIZED, _fold_quote
from . import numeric_proof as proof
from .numeric_proof import lex_numeric_tokens, parse_token_preimage

AUTO, CONTESTED, NOT_EVALUABLE = 'auto_refuted_candidate', 'contested_human_packet', 'not_evaluable'
REFUTE_KINDS = ('VALUE_SUPPORT', 'METHOD_ADJUSTMENT', 'DENOMINATOR', 'CITATION_RESOLVES', 'DEFINITION', 'SCOPE_CONDITION')
MIN_CELL = 8


class Contested(Exception):
    """The host cannot confirm the refutation, so a person decides."""


# --- G1 and G2: where the quote is ----------------------------------------------------------------

def _quote_spans(quote, text):
    """Every distinct source span of quote, exact or differing only by formatting, overlaps included."""
    spans = {(m.start(), m.start() + len(quote)) for m in re.finditer(f'(?={re.escape(quote)})', text)}
    needle, _ = _fold_quote(quote)
    if len(needle) >= MIN_NORMALIZED:
        folded, offsets = _fold_quote(text)
        spans |= {(offsets[m.start()], offsets[m.start() + len(needle) - 1] + 1)
                  for m in re.finditer(f'(?={re.escape(needle)})', folded)}
    return spans


def _find_unique_delivered_anchor(quote, delivered):
    found = {(sid, *span) for sid, texts in delivered.items() for text in texts for span in _quote_spans(quote, text)}
    return found.pop() if len(found) == 1 else None


def _own_spans(orig, sid, texts):
    """Spans in this segment that the candidate itself already quotes."""
    own = [orig['span']] if sid == orig['segmentId'] and orig.get('span') else []
    quotes = [e['quote'] for e in orig.get('evidence', []) if e['segmentId'] == sid]
    if sid == orig['segmentId'] and not own:
        quotes.append(orig['quote'])
    return own + [span for quote in quotes for text in texts for span in _quote_spans(quote, text)]


def _word_tokens(text):
    return {t for t in re.findall(r'\w+', text.lower()) if len(t) >= 2 or t.isdigit()}


def _long_enough(quote):
    """A sentence, or a shorter table cell made mostly of digits and symbols."""
    folded = _fold_quote(quote)[0]
    marks = sum(not ch.isalpha() for ch in folded)
    return len(folded) >= MIN_NORMALIZED or (len(folded) >= MIN_CELL and 2 * marks > len(folded))


def _locate_refute_anchor(quote, orig, delivered):
    """(segmentId, start, end) of a quote found once in the delivered text that the candidate does not make itself."""
    anchor = _find_unique_delivered_anchor(quote, delivered) if _long_enough(quote) else None
    if anchor is None:
        return None
    sid, start, end = anchor
    if any(start < b and a < end for a, b in _own_spans(orig, sid, delivered[sid])):
        return None
    left, right = _word_tokens(quote), _word_tokens(orig['quote'])
    return None if len(left & right) >= 0.6 * len(left | right) else anchor


# --- printed numbers ------------------------------------------------------------------------------

@dataclass(frozen=True)
class _Token:
    raw: str
    start: int
    before: str
    sentence: str

    def reads(self, value):
        return str(value).strip() in (self.raw.strip(), self.raw.strip('<>≤≥≦≧≈~=%％‰ '))

    @property
    def unit(self):
        return self.raw[-1].replace('％', '%') if self.raw[-1] in '%％‰' else ''


@dataclass(frozen=True)
class _Passage:
    """A quote inside its segment. Numbers are lexed in the segment, so a quote cannot cut 112 down to 12."""
    text: str
    start: int
    end: int

    @property
    def quote(self):
        return self.text[self.start:self.end]

    @cached_property
    def _all_sentences(self):
        return proof._sentences(self.text)

    def _sentences(self, start, end):
        spans = [(a, b) for a, b in self._all_sentences if a < end and start < b]
        return self.text[spans[0][0]:spans[-1][1]] if spans else self.text[start:end]

    @cached_property
    def context(self):
        """The whole sentences around the quote: a quote may leave out the word "no"."""
        return self._sentences(self.start, self.end)

    @cached_property
    def tokens(self):
        return [_Token(raw, a, self.text[max(0, a - 40):a], self._sentences(a, b))
                for a, b, raw in lex_numeric_tokens(self.text) if self.start <= a and b <= self.end]


def _candidate_passage(orig, delivered):
    for text in delivered.get(orig['segmentId'], ()):
        spans = [orig['span']] if orig.get('span') else sorted(_quote_spans(orig['quote'], text))
        if spans:
            return _Passage(text, *spans[0])
    return _Passage(orig['quote'], 0, len(orig['quote']))


def _exact(token, domain='diff'):
    """The printed value itself; a bound such as <0.05 is not a value."""
    interval = parse_token_preimage(token.raw, domain, 'exact')
    if interval.width:
        raise Contested('operand_is_a_bound')
    return interval.lo


_LABEL = re.compile(r'\b(?:tables?|fig(?:ure)?s?|sections?|eq(?:uation)?s?|appendix|page)\.?\s*\Z', re.I)
_P_BEFORE = re.compile(r'(?<![A-Za-z])[pPqQ](?:[-\s]?values?)?\s*(?:=|:|of|was|is)?\s*\Z')


@dataclass
class _Case:
    orig: dict
    refute: _Passage
    quoted: _Passage
    binds: dict
    citations: list
    used: list = field(default_factory=list)

    def bind(self, value, tokens):
        """The printed number the verifier copied; each printed number serves one operand."""
        token = next((t for t in tokens if t not in self.used and t.reads(value) and not _LABEL.search(t.before)), None)
        if token is None:
            raise Contested('operand_not_printed')
        self.used.append(token)
        return token

    def listed(self, key):
        values = self.binds.get(key)
        if not isinstance(values, list) or len(values) < 2:
            raise Contested(f'{key}_missing')
        return values

    @property
    def printed(self):
        return self.refute.tokens + self.quoted.tokens

    def reported(self, eligible):
        """The one printed result of the candidate's quote that is in dispute."""
        named = self.binds.get('reported')
        free = [t for t in self.quoted.tokens if t not in self.used and not _LABEL.search(t.before) and eligible(t)]
        if named is not None:
            free = [t for t in free if t.reads(named)][:1]
        if len(free) != 1:
            raise Contested('reported_value_not_identified')
        return free[0]

    def raw_p(self, value):
        token = self.bind(value, self.printed)
        _exact(token, 'p_value')
        return token

    def family_size(self):
        """How many tests were adjusted for, as the quote states it."""
        size, named = proof._family_size(self.refute.quote), self.binds.get('m')
        if size is None:
            size = int(_exact(self.bind(named, self.refute.tokens), 'count'))
        elif named is not None and str(named) != str(size):
            raise Contested('family_size_differs')
        if size < 2:
            raise Contested('family_size_missing')
        return size


# --- G4: one check per kind -----------------------------------------------------------------------

_OPERATIONS = {
    'sum': sum,
    'difference': lambda values: values[0] - sum(values[1:]),
    'mean': lambda values: sum(values) / len(values),
    'ratio': lambda values: Fraction(values[0], values[1]) if len(values) == 2 and values[1] else None,
}


def _value_support(case):
    operation = case.binds.get('op')
    operands = [case.bind(value, case.refute.tokens) for value in case.listed('operands')]
    reported = case.reported(lambda token: True)
    _exact(reported)
    compared = operands if operation == 'ratio' else [*operands, reported]
    if operation not in _OPERATIONS or len({token.unit for token in compared}) != 1:
        raise Contested('operation_not_supported')
    value = _OPERATIONS[operation]([_exact(token) for token in operands])
    domain = 'share' if operation == 'ratio' else 'diff'
    if value is None or not parse_token_preimage(reported.raw, domain).contains(value):
        raise Contested('recomputation_differs')


def _denominator(case):
    total = _exact(case.bind(case.binds.get('analyzedN'), case.refute.tokens), 'count')
    count = _exact(case.bind(case.binds.get('numerator'), case.printed), 'count')
    reported = case.reported(lambda t: (t.unit or '.' in t.raw) and not _P_BEFORE.search(t.before))
    _exact(reported, 'share')
    if not 0 <= count <= total or not total:
        raise Contested('numerator_exceeds_total')
    result = core.verify_count_share(core.as_interval(count), parse_token_preimage(reported.raw, 'share'),
                                     total=core.as_interval(total))
    if result['status'] != core.CONSISTENT:
        raise Contested('recomputation_differs')


def _bonferroni(case):
    size = case.family_size()
    return core.bonferroni_iv(parse_token_preimage(case.raw_p(case.binds.get('rawP')).raw, 'p_value'), size)


def _sidak(case):
    size = case.family_size()
    return core.sidak_iv(parse_token_preimage(case.raw_p(case.binds.get('rawP')).raw, 'p_value'), size)


def _holm_adjusted(ps):
    adjusted, top = [], Fraction(0)
    for rank, p in enumerate(ps):
        top = max(top, min(Fraction(1), (len(ps) - rank) * p))
        adjusted.append(top)
    return adjusted


def _bh_adjusted(ps):
    adjusted, least = [], Fraction(1)
    for rank in range(len(ps), 0, -1):
        least = min(least, ps[rank - 1] * len(ps) / rank)
        adjusted.append(least)
    return adjusted[::-1]


def _stepwise(case, adjust):
    """These methods need every raw p-value of the family and the position of this comparison."""
    size, index = case.family_size(), case.binds.get('targetIndex')
    tokens = [case.raw_p(value) for value in case.listed('rawPList')]
    if len(tokens) != size or type(index) is not int or not 0 <= index < size:
        raise Contested('p_vector_incomplete')
    printed = [_exact(token, 'p_value') for token in tokens]
    if printed != sorted(printed):
        raise Contested('p_vector_not_sorted')
    ranges = [parse_token_preimage(token.raw, 'p_value') for token in tokens]
    return core.QInterval(adjust([p.lo for p in ranges])[index], adjust([p.hi for p in ranges])[index])


def _statistic_kind(token):
    named = proof._STATISTIC.search(token.before)
    return named and {'T': 't', 'Z': 'z', 'R': 'r'}.get(named[1], named[1])


def _one_sided(case):
    binds = case.binds
    if binds.get('rawP') is not None:
        token = case.raw_p(binds['rawP'])
        if not proof._TWO_SIDED.search(token.sentence) or binds.get('direction') != 'matching':
            raise Contested('two_tailed_p_not_stated')
        p = parse_token_preimage(token.raw, 'p_value')
        return core.QInterval(p.lo / 2, p.hi / 2)
    kind, tail = binds.get('statKind'), binds.get('tail')
    token = case.bind(binds.get('statValue'), case.printed)
    if kind not in core.SIGNED_KINDS or _statistic_kind(token) != kind or tail not in ('left', 'right'):
        raise Contested('statistic_not_identified')
    if proof._TWO_SIDED.search(case.refute.context):
        raise Contested('test_direction_unclear')
    df = None if kind == 'z' else int(_exact(case.bind(binds.get('df1'), case.printed), 'count'))
    _exact(token, kind)
    return core.nhst_p_iv(kind, parse_token_preimage(token.raw, kind), df, tail=tail)


# method -> (how the paper names it, the adjusted p-value). Holm–Šidák names two of them and is left to a person.
_METHODS = {
    'bonferroni': (proof._METHODS['bonferroni'], _bonferroni),
    'sidak': (proof._METHODS['sidak'], _sidak),
    'holm': (re.compile(r'\bholm\b', re.I), lambda case: _stepwise(case, _holm_adjusted)),
    'bh': (re.compile(r'\bbenjamini(?:\s*[-–]\s*|\s+(?:and|&)\s+)hochberg\b|(?-i:\bBH\b)', re.I),
           lambda case: _stepwise(case, _bh_adjusted)),
    'one_sided': (proof._ONE_SIDED, _one_sided),
}
_OTHER_ADJUSTMENT = re.compile(r'\btukey|\bdunnett|\bscheff|games-howell|\bhommel|\byekutieli', re.I)
_EXCEPTION = re.compile(rf'{proof._EXCEPTION.pattern}|\bexceptions?\b|\bunless\b', re.I)
_GENERIC_WORDS = frozenset(
    'the and for was were are with that this from not all any each has have had been its their which than when where '
    'test tests tested testing value values pvalue pvalues significant significance statistical statistically analysis '
    'analyses adjusted adjustment adjustments corrected correction corrections multiple multiplicity comparison '
    'comparisons compare compared applied using used reported report reports stated bonferroni holm sidak šidák '
    'benjamini hochberg fdr one two sided tailed raw across these those numbers number paper table results result'.split())


def _context_words(text):
    return set(re.findall(r'[^\W\d_]{3,}', text.lower())) - _GENERIC_WORDS


def _check_method_statement(case, method):
    """The quoted sentence applies this one method, without a negation or an exception, to this comparison."""
    pattern, context = _METHODS[method][0], case.refute.context
    adjustments = {name for name, (words, _) in _METHODS.items() if name != 'one_sided' and words.search(context)}
    if not pattern.search(case.refute.quote) or adjustments - {method} or _OTHER_ADJUSTMENT.search(context):
        raise Contested('method_not_stated')
    if proof._NO_ADJUSTMENT.search(context) or any(proof._negated(context, m) for m in pattern.finditer(context)):
        raise Contested('method_negated')
    if _EXCEPTION.search(context):
        raise Contested('exception_stated')
    if not _context_words(case.refute.quote) & _context_words(f"{case.orig['quote']} {case.orig['rationale']}"):
        raise Contested('other_comparison')


def _method_adjustment(case):
    method = case.binds.get('method')
    if method not in _METHODS:
        raise Contested('method_not_recomputable')
    _check_method_statement(case, method)
    adjusted = _METHODS[method][1](case)
    reported = case.reported(lambda token: _P_BEFORE.search(token.before))
    if not adjusted.meets(parse_token_preimage(reported.raw, 'p_value')):
        raise Contested('recomputation_differs')


_NOT_ABOUT_EXISTENCE = re.compile(r'retract|withdr[ae]w|expression of concern|support|철회|뒷받침', re.I)


def _cites(text, record):
    title = _normalize_title(record.get('title'))
    return bool(title and record.get('year') and f' {title} ' in f' {_normalize_title(text)} '
                and _surname_in_text(_extract_surname(record.get('authors')), text)
                and re.search(rf"(?<!\d){record['year']}(?!\d)", text))


def _citation_resolves(case):
    """The work exists as cited. Whether it was retracted or supports the claim is another question."""
    text = ' '.join([case.orig['quote'], *(e['quote'] for e in case.orig.get('evidence', []))])
    text = re.sub(r'(?<=[A-Za-z])-\r?\n(?=[a-z])', '', text)  # a word split at a line end
    if _NOT_ABOUT_EXISTENCE.search(case.orig['rationale']) or not any(_cites(text, r) for r in case.citations):
        raise Contested('citation_not_verified')


def _human_only(case):
    raise Contested('needs_human_judgement')


_CHECKS = dict(VALUE_SUPPORT=_value_support, METHOD_ADJUSTMENT=_method_adjustment, DENOMINATOR=_denominator,
               CITATION_RESOLVES=_citation_resolves)


# --- evaluation -----------------------------------------------------------------------------------

def _parsed_binds(raw):
    try:
        binds = json.loads(raw or '{}')
    except ValueError:
        return {}
    return binds if isinstance(binds, dict) else {}


def _rebuttal(rebuttal_fn, orig, found, delivered):
    """G5: a rebuttal counts only with a quote that occurs once in the delivered text."""
    if rebuttal_fn is None:
        return {}
    quote = ((rebuttal_fn(orig, found) or {}).get('rebuttalQuote') or '').strip()
    if _long_enough(quote) and _find_unique_delivered_anchor(quote, delivered):
        return dict(status=CONTESTED, rebuttalStatus='rebutted', rebuttalQuote=quote)
    return dict(rebuttalStatus='no_rebuttal')


def evaluate_refutation(ref, orig, delivered, *, full_document_delivered, verified_citations=None, rebuttal_fn=None):
    """Refutation metadata for the candidate, or None when the quote is not grounded (G1, G2).

    status is auto_refuted_candidate, contested_human_packet or not_evaluable; gateReason says why it is not the first.
    rebuttal_fn(orig, refutation) may return {'rebuttalQuote': text}.
    """
    quote, reason = ref['refuteQuote'].strip(), ref['reason'].strip()
    anchor = _locate_refute_anchor(quote, orig, delivered) if reason else None
    if anchor is None:
        return None
    sid, start, end = anchor
    found = dict(status=AUTO, refuteKind=ref['refuteKind'], refuteQuote=quote, refuteSegmentId=sid,
                 refuteSpan=[start, end], bindsJson=ref.get('bindsJson'), reason=reason, rebuttalStatus='not_run')
    if not full_document_delivered:
        return dict(found, status=NOT_EVALUABLE, gateReason='full_document_not_delivered')
    text = next(t for t in delivered[sid] if (start, end) in _quote_spans(quote, t))
    case = _Case(orig, _Passage(text, start, end), _candidate_passage(orig, delivered),
                 _parsed_binds(ref.get('bindsJson')), verified_citations or [])
    try:
        _CHECKS.get(ref['refuteKind'], _human_only)(case)
    except (Contested, core.NotEvaluableError, core.BudgetExceeded) as error:
        return dict(found, status=CONTESTED, gateReason=str(error))
    return dict(found, **_rebuttal(rebuttal_fn, orig, found, delivered))
