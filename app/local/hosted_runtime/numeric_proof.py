"""Span-locked numeric proofs: the model names catalog ids, the host reads the numbers and decides.

Every operand is an exact source span. PROVEN_INCONSISTENT_AS_REPORTED needs disjoint exact intervals, operands of
one comparison, and no excuse (one-sided test, multiplicity adjustment, exception) that the paper leaves open.
"""
from dataclasses import dataclass, field
from fractions import Fraction
from functools import lru_cache
import hashlib
import itertools
import json
import math
import re

import stat_exact_core as core
from blue_evidence_refs import NUMERIC_TOKEN
from stat_exact_core import CONSISTENT, INCONSISTENT, NOT_EVALUABLE, BudgetExceeded, NotEvaluableError, QInterval

PROVEN = 'PROVEN_INCONSISTENT_AS_REPORTED'
CONDITIONAL = 'CONSISTENT_ONLY_IF'
# Template -> (required slots, optional slots). parts holds a list of ids.
TEMPLATES = {
    'count_share': (('count', 'share'), ('total', 'rest')),
    'table_subtotal': (('parts', 'total'), ()),
    'grim_grimmer': (('mean', 'n', 'scaleMin', 'scaleMax'), ('sd', 'items')),
    'nhst_p': (('p',), ('statistic', 'rawP', 'df1', 'df2')),
    'contingency_2x2': (('events1', 'total1', 'events2', 'total2'), ('estimate', 'p')),
}
_CONTEXT_SLOTS = {'n', 'scaleMin', 'scaleMax', 'items'}


# --- catalogs -------------------------------------------------------------------------------------

def _ref(prefix, sid, start, end, text):
    raw = json.dumps([sid, start, end, text], ensure_ascii=False, separators=(',', ':'))
    return prefix + hashlib.sha256(raw.encode('utf-8')).hexdigest()[:10]


def lex_numeric_tokens(text):
    """(start, end, raw) of every whole number; F(2,45) holds two degrees of freedom, not a decimal comma."""
    tokens = []
    for m in NUMERIC_TOKEN.finditer(text):
        comma = m['mantissa'].find(',')
        if comma >= 0 and re.search(r'\bF\s?\(\s?\Z', text[max(0, m.start() - 5):m.start()]):
            cut = m.start('mantissa') + comma
            tokens += [(m.start(), cut, text[m.start():cut]), (cut + 1, m.end(), text[cut + 1:m.end()])]
        else:
            tokens.append((m.start(), m.end(), m.group()))
    return tokens


_ABBREVIATION = re.compile(r'\b(?:vs|fig|figs|no|al|e\.g|i\.e|approx|cf|ref|eq|tab|dr|st)\.\Z', re.I)
_SENTENCE_BREAK = re.compile(r'\s*\n\s*|(?<=[.!?])\s+(?=[A-Z(\[*†‡§가-힣])')
_WRAPPED = re.compile(r'[a-z,=<>(\-–]\Z')
# A comma or "and" before these words continues the same result; before anything else, digits too, it starts another.
_STAT_AHEAD = (r'(?!(?:[pPqQtFzZrdnNM]|df|SD|SE|CI|HR|a?OR|a?RR|χ2|χ²|chi\w*|9\d% CI|(?:one|two)[- ](?:sided|tailed)|(?:un)?adjusted'
               r'|(?:un)?corrected|nominal|raw|exact|[Ff]isher\S*|[Pp]earson\S*|[Yy]ates\S*|corresponding|representing)\b|[(\[<>=≤≥±])')
_CLAUSE_BREAK = re.compile(rf'\s*;\s*|,\s+(?:and\s+)?{_STAT_AHEAD}(?=\w)|\s+(?:and|whereas|while|but|although)\s+{_STAT_AHEAD}')


def _sentence_break(text, m):
    before = text[max(0, m.start() - 8):m.start()]
    if '\n' in m.group():
        # A line wrap inside a sentence is not a row boundary.
        return not (_WRAPPED.search(before) and re.match(r'[a-z\d(<>=.]', text[m.end():m.end() + 1]))
    return not _ABBREVIATION.search(before)


def _pieces(text, start, end, breaks):
    spans, at = [], start
    for a, b in [*breaks, (end, end)]:
        piece = text[at:a]
        if piece.strip():
            left = at + len(piece) - len(piece.lstrip())
            spans.append((left, left + len(piece.strip())))
        at = b
    return spans


def _sentences(text):
    return _pieces(text, 0, len(text), [m.span() for m in _SENTENCE_BREAK.finditer(text) if _sentence_break(text, m)])


def _clauses(text, start, end):
    def top_level(m):
        head = text[start:m.start()]
        return head.count('(') <= head.count(')')
    return _pieces(text, start, end, [m.span() for m in _CLAUSE_BREAK.finditer(text, start, end) if top_level(m)])


def _delivered(delivered_spans, sid, start, end):
    return delivered_spans is None or any(a <= start and end <= b for a, b in delivered_spans.get(sid, ()))


def build_proof_catalog(segments, delivered_spans=None):
    """Host-issued ids for whole numbers and for sentences and clauses that lie inside the delivered spans."""
    numbers, clauses = [], []
    for s in segments:
        sid, text = s['id'], s['text']
        for start, end, raw in lex_numeric_tokens(text):
            if _delivered(delivered_spans, sid, start, end):
                entry = dict(refId=_ref('nt', sid, start, end, raw), segmentId=sid, start=start, end=end, raw=raw)
                readings = _mantissa_forms(NUMERIC_TOKEN.fullmatch(raw)['mantissa'])
                numbers.append(dict(entry, readings=readings) if len(readings) > 1 else entry)
        spans = sorted({span for sentence in _sentences(text) for span in (sentence, *_clauses(text, *sentence))})
        clauses += [dict(refId=_ref('cl', sid, a, b, text[a:b]), segmentId=sid, start=a, end=b, text=text[a:b])
                    for a, b in spans if _delivered(delivered_spans, sid, a, b)]
    return {'numericCatalog': numbers, 'clauseCatalog': clauses}


# --- numbers as printed ---------------------------------------------------------------------------

_SUPERSCRIPT = str.maketrans('⁰¹²³⁴⁵⁶⁷⁸⁹⁺⁻−–', '0123456789+---')
_NON_NEGATIVE = {'p_value', 'share', 'count', 'sd', 'chi2', 'F', 'ratio'}
_SIGNED = {'z', 't', 'r', 'diff', 'mean', 'integer'}
_WHOLE = {'count', 'integer'}


def _mantissa_forms(text):
    """Point-decimal readings of a printed mantissa; 1,234 is 1234 or 1.234."""
    grouped = re.fullmatch(r'\d{1,3}(?:,\d{3})+(?:\.\d+)?', text)
    forms = [text.replace(',', '')] if grouped else []
    if text.count(',') == 1 and '.' not in text:
        forms.append(text.replace(',', '.'))
    return forms or [text]


def _readings(raw):
    """(value, unit in the last place) for each reading of the printed number."""
    m = NUMERIC_TOKEN.fullmatch(raw)
    if not m:
        raise NotEvaluableError(f'not one number: {raw}')
    exponent = (m['exponent'] or '').translate(_SUPERSCRIPT)
    power = int(re.sub(r'^\s?[×xX]\s?10\^?|^[eE]|\s', '', exponent) or 0)
    sign = -1 if m['sign'] in ('-', '−', '–') else 1
    scale = Fraction(10) ** power
    return [(sign * Fraction(form) * scale, scale / 10 ** len(form.partition('.')[2]))
            for form in _mantissa_forms(m['mantissa'])]


def _preimage(value, ulp, relation, domain, policy):
    floor = Fraction(0) if domain in _NON_NEGATIVE else -math.inf
    ceiling = Fraction(1) if domain == 'p_value' else math.inf
    if not floor <= value <= ceiling:
        raise NotEvaluableError(f'{float(value)} is outside the {domain} domain')
    if domain in _WHOLE and value.denominator != 1:
        raise NotEvaluableError(f'{float(value)} is not a whole number')
    if relation in ('<', '≤', '≦', '<='):
        return QInterval(floor, value, True, relation != '<')
    if relation in ('>', '≥', '≧', '>='):
        return QInterval(value, ceiling, relation != '>', True)
    if relation:
        raise NotEvaluableError('approximate value')
    half = 0 if domain in _WHOLE or policy == 'exact' else ulp / 2
    return QInterval(max(floor, value - half), min(ceiling, value + half))


def _unit_scales(raw, unit, domain):
    if unit and domain not in ('share', 'p_value', 'diff'):
        raise NotEvaluableError(f'unexpected unit in {raw}')
    if unit and domain != 'diff':
        return [Fraction(1, 1000 if unit == '‰' else 100)]
    # A bare 25.0 beside a count may be a percentage.
    return [Fraction(1), Fraction(1, 100)] if domain == 'share' else [Fraction(1)]


def token_preimages(raw, domain, policy='rounded'):
    """Every interval of true values that the printed token can stand for, one per reading."""
    if domain not in _NON_NEGATIVE | _SIGNED or policy not in ('rounded', 'exact'):
        raise NotEvaluableError('unknown domain or rounding policy')
    m, readings = NUMERIC_TOKEN.fullmatch(raw), _readings(raw)
    scales = _unit_scales(raw, (m['unit'] or '').strip(), domain)
    if domain in _WHOLE:
        readings = [r for r in readings if r[0].denominator == 1][:1] or readings[:1]
    return [_preimage(v * k, ulp * k, m['relation'], domain, policy) for v, ulp in readings for k in scales]


def parse_token_preimage(raw, domain, policy='rounded'):
    """The first reading of token_preimages: grouped thousands, and the value as printed."""
    return token_preimages(raw, domain, policy)[0]


# --- binding --------------------------------------------------------------------------------------

@dataclass
class _Bound:
    template: str
    slots: dict
    scopes: list
    excuses: list
    source: dict
    texts: dict = field(default_factory=dict)

    def sentence(self, entry):
        """(sid, start, end) of the sentence that holds this entry."""
        sid = entry['segmentId']
        spans = self.texts.setdefault(sid, _sentences(self.source[sid]))
        return next(((sid, a, b) for a, b in spans if a <= entry['start'] < b), (sid, entry['start'], entry['end']))

    def clause(self, entry):
        sid, start, end = self.sentence(entry)
        spans = _clauses(self.source[sid], start, end)
        return next(((sid, a, b) for a, b in spans if a <= entry['start'] < b), (sid, start, end))

    def text(self, span):
        return self.source[span[0]][span[1]:span[2]]

    def before(self, slot):
        entry = self.slots[slot]
        return self.source[entry['segmentId']][max(0, entry['start'] - 40):entry['start']]

    @property
    def notes(self):
        """Clauses that the proof may cite for test direction, method, adjustment or exceptions."""
        spans = [self.sentence(e) if 'raw' in e else (e['segmentId'], e['start'], e['end'])
                 for e in [*self.slots.values(), *self.scopes, *self.excuses]]
        return '\n'.join(dict.fromkeys(map(self.text, spans)))


def _flat_bindings(template, bindings):
    if template not in TEMPLATES or not isinstance(bindings, dict):
        raise NotEvaluableError('unknown template or bindings')
    required, optional = TEMPLATES[template]
    if not set(required) <= set(bindings) <= {*required, *optional}:
        raise NotEvaluableError(f'{template} slots are {", ".join((*required, *optional))}')
    flat = {}
    for slot, ref in bindings.items():
        many = slot == 'parts'
        if many != isinstance(ref, list) or (many and len(ref) < 2):
            raise NotEvaluableError(f'wrong value for {slot}')
        flat.update({f'parts.{i}': r for i, r in enumerate(ref)} if many else {slot: ref})
    if len(set(map(str, flat.values()))) != len(flat):
        raise NotEvaluableError('one number is bound to two slots')
    return flat


def _bind(spec, catalog, segments, delivered_spans):
    source = {s['id']: s['text'] for s in segments}
    numbers = {e['refId']: e for e in catalog['numericCatalog']}
    known = {**{e['refId']: e for e in catalog['clauseCatalog']}, **numbers}

    def look_up(ref, table):
        entry = table.get(ref) if isinstance(ref, str) else None
        if entry is None:
            raise NotEvaluableError(f'unknown id {ref}')
        sid, start, end = entry['segmentId'], entry['start'], entry['end']
        printed = entry['raw'] if 'raw' in entry else entry['text']
        if source.get(sid, '')[start:end] != printed or not _delivered(delivered_spans, sid, start, end):
            raise NotEvaluableError(f'{ref} does not match the delivered source')
        return entry
    slots = {slot: look_up(ref, numbers) for slot, ref in
             _flat_bindings(spec.get('templateId'), spec.get('bindings')).items()}
    scopes, excuses = ([look_up(ref, known) for ref in spec.get(key) or ()] for key in ('scopeRefIds', 'excuseRefIds'))
    return _Bound(spec['templateId'], slots, scopes, excuses, source)


# --- scope: do the operands belong to one comparison? ---------------------------------------------

_GROUP = re.compile(
    r'(?i:\b(?:group|arm|cohort|subgroup|stratum|site|model|dataset|experiment|trial)\s+)(?:[A-Z]|\d+|[IVX]+)\b'
    r'|(?i:\b(?!(?:the|each|this|both|per|a|in|of|all|between|treatment|control|placebo)\b)\w+[ -](?:group|arm|cohort)\b)'
    r'|(?i:\b(?:placebo|controls?|treatment|intervention|men|women|males?|females?|boys|girls)\b)')
_TIME = re.compile(r'\b(?:week|month|day|year|visit|wave|phase|stage|session)\s+\d+\b|\b(?:baseline|follow-up)\b', re.I)
_P_TEXT = r'\b[pPqQ]\s*[=<>≤≥]\s*[\d.]+'
_RIVALS = {
    'count_share': r'\d+\s*/\s*\d+|\d+(?:\.\d+)?\s*%(?!\s*(?:CI|confidence))',
    'table_subtotal': r'\d[\d.,]*',   # an unbound number may be an omitted part
    'grim_grimmer': r'(?:\bSD\s*[=:]?|±|\+/-)\s*[\d.]+|\b[nN]\s*=\s*\d+',
    'nhst_p': _P_TEXT + r'|(?<![A-Za-z])(?:[tFzZr]|χ2|χ²|chi2)\s*(?:\([^)]*\))?\s*[=<>]\s*[-−]?[\d.]+',
    'contingency_2x2': _P_TEXT + r'|\d+\s*/\s*\d+|\b(?:OR|RR)\s*[=:]?\s*[\d.]+',
}


def _marks(text):
    return [{' '.join(m.group().lower().split()) for m in pattern.finditer(text)} for pattern in (_GROUP, _TIME)]


def _has_rival(bound, span):
    """Does this text name another arm or time point, or print a competing number that is not bound?"""
    sid, start, end = span
    groups, times = _marks(bound.text(span))
    if len(groups) > (2 if bound.template in ('nhst_p', 'contingency_2x2') else 1) or len(times) > 1:
        return True
    own = [(e['start'], e['end']) for e in bound.slots.values() if e['segmentId'] == sid]
    return any(not any(a < m.end() and m.start() < b for a, b in own)
               for m in re.finditer(_RIVALS[bound.template], bound.source[sid]) if start <= m.start() and m.end() <= end)


def _within(entry, span):
    return entry['segmentId'] == span[0] and span[1] <= entry['start'] and entry['end'] <= span[2]


def _shared_scope(bound, operands, scopes):
    """Operands from several clauses: each needs a cited clause, and all of those must name the same arm or time."""
    cited = [next((s for s in scopes if _within(e, s) and not _has_rival(bound, s)), None) for e in operands]
    if None in cited:
        return False
    marks = [_marks(bound.text(s)) for s in cited]
    return any(marks[0]) and all(m == marks[0] for m in marks)


def _scope_verified(bound):
    entries = bound.slots.items()
    operands = [e for slot, e in entries if slot not in _CONTEXT_SLOTS]
    everyone = [e for _, e in entries]
    scopes = [(s['segmentId'], s['start'], s['end']) for s in bound.scopes if 'text' in s]
    homes = {bound.clause(e) for e in operands}
    if len(homes) > 1:
        return _shared_scope(bound, everyone, scopes)
    sentence = bound.sentence(operands[0])
    if all(_within(e, sentence) for e in everyone) and not _has_rival(bound, sentence):
        return True
    return any(all(_within(e, s) for e in everyone) and not _has_rival(bound, s) for s in scopes)


# --- excuses stated in the text -------------------------------------------------------------------

_METHODS = {
    'bonferroni': re.compile(r'(?<!holm[-–])\bbonferroni\b(?![-–]holm)', re.I),
    'sidak': re.compile(r'\b[sš]id[aá]k\b', re.I),
    'stepwise': re.compile(r'\bholm\b|hochberg|benjamini|false discovery|\bfdr\b|tukey|dunnett|scheff|games-howell', re.I),
}
_NO_ADJUSTMENT = re.compile(
    r'\bunadjusted\b|\buncorrected\b|\bnot\s+(?:adjusted|corrected)\s+for\s+multipl'
    r'|\b(?:no|without)\s+(?:any\s+)?(?:multipl\w*[- ]?\w*\s+(?:adjustment|correction)|(?:adjustment|correction)s?\b[^.;]{0,25}\bmultipl)',
    re.I)
_NEGATED_BEFORE = re.compile(r'\b(?:no|not|without|never|neither|nor)\b[^.;\n]*\Z', re.I)
_NEGATED_AFTER = re.compile(r'\A[^.;,\n]{0,40}\bnot\b', re.I)
_ONE_SIDED = re.compile(r'\bone[- ]?(?:sided|tailed)\b|단측', re.I)
_TWO_SIDED = re.compile(r'\btwo[- ]?(?:sided|tailed)\b|양측', re.I)
_EXCEPTION = re.compile(r'\bexcept\b|\bexcluding\b|\bother than\b|\bapart from\b|\b(?:secondary|exploratory)\b[^.;]{0,30}\bonly\b'
                        r'|\bonly\b[^.;]{0,30}\b(?:secondary|exploratory)\b', re.I)
_NUMBER_WORDS = {w: i for i, w in enumerate('two three four five six seven eight nine ten'.split(), 2)}
_FAMILY = re.compile(rf'\b(\d+|{"|".join(_NUMBER_WORDS)})\s+(?:[\w-]+\s+){{0,2}}?(?:comparisons?|tests?|endpoints?|outcomes?|hypotheses|contrasts)\b'
                     r'|\bm\s*=\s*(\d+)', re.I)


def _negated(text, m):
    return bool(_NEGATED_BEFORE.search(text[max(0, m.start() - 40):m.start()]) or _NEGATED_AFTER.search(text[m.end():m.end() + 60]))


def _family_size(text):
    m = _FAMILY.search(text)
    size = m and (m[1] or m[2]).lower()
    return size and int(_NUMBER_WORDS.get(size, size))


@dataclass
class _Notes:
    """What the cited text says about test direction and multiplicity."""
    tail: str | None
    stated: dict       # method -> family size, or None when the text gives none
    excluded: set
    unadjusted: bool


def _read_notes(text):
    stated, excluded = {}, set()
    for method, pattern in _METHODS.items():
        for m in pattern.finditer(text):
            if _negated(text, m):
                excluded.add(method)
            else:
                stated[method] = _family_size(text)
    sides = [any(not _negated(text, m) for m in p.finditer(text)) for p in (_ONE_SIDED, _TWO_SIDED)]
    tail = {(True, False): 'one', (False, True): 'two'}.get(tuple(sides))
    return _Notes(tail, stated, excluded, bool(_NO_ADJUSTMENT.search(text)))


def _tail_options(notes, directional):
    if not directional or notes.tail == 'two':
        return [('two', ())]
    if notes.tail == 'one':
        return [('right', ()), ('left', ())]
    return [('two', ()), ('right', ('one_sided',)), ('left', ('one_sided',))]


def _adjustment_options(notes):
    """(method, family size, open excuses); a method the text rules out is not offered."""
    options = [(m, size, () if size else (m,)) for m, size in notes.stated.items()]
    if notes.unadjusted or not options:
        options.insert(0, (None, None, ()))
    else:
        options.append((None, None, ('unadjusted_p',)))
    if not notes.unadjusted and not notes.stated:
        options += [(m, None, (m,)) for m in _METHODS if m not in notes.excluded]
    return options


def _family_candidates(method, p_top, reported_low):
    """Family sizes at which the largest adjusted p first reaches the reported interval."""
    if reported_low <= 0 or p_top >= 1:
        return [2]
    p, goal = float(p_top), float(reported_low)
    if not p or goal >= 1:
        return []
    size = goal / p if method == 'bonferroni' else math.log1p(-goal) / math.log1p(-p)
    return sorted({max(2, int(size) + k) for k in (-1, 0, 1, 2)}) if math.isfinite(size) else []


def _try_adjustment(range_at, reported, method, size):
    """(status, family size) of the reported p under one multiplicity adjustment."""
    if method is None:
        return core.decide_p(range_at, reported), None
    if method == 'stepwise':
        # Holm, FDR and Tukey-type p-values are at least the raw p-value.
        return core.decide_p(lambda bits: (range_at(bits)[0], core.as_interval(1)), reported), None
    adjust = core.bonferroni_iv if method == 'bonferroni' else core.sidak_iv
    sizes = [size] if size else _family_candidates(method, range_at(core.PRECISION_BITS[0])[1].hi, reported.lo)
    for m in sizes:
        if core.decide_p(range_at, reported, lambda p, m=m: adjust(p, m)) == CONSISTENT:
            return CONSISTENT, m
    return INCONSISTENT, None


def _outcome(decision, kind=None, params=None, used=(), **extra):
    hint = kind and dict(kind=kind, params=params or {}, humanQuestionKind=_QUESTIONS[kind])
    return dict(decision=decision, excuseHint=hint, used=tuple(used), **extra)


_QUESTIONS = dict(
    one_sided='confirm_one_sided_test', bonferroni='confirm_multiplicity_adjustment',
    sidak='confirm_multiplicity_adjustment', stepwise='confirm_multiplicity_adjustment',
    unadjusted_p='confirm_p_is_unadjusted', p_method='confirm_test_used', reference_arm='confirm_reference_arm',
    haldane='confirm_zero_cell_correction', multi_item='confirm_items_per_score',
    scope='confirm_same_comparison', exception='confirm_exception_applies')


def _solve_p(range_for_tail, reported, notes, directional=True):
    """Try every reading of the test that the text leaves open, those with the fewest open excuses first."""
    options = [(tail, method, size, (*open_method, *open_tail))
               for tail, open_tail in _tail_options(notes, directional)
               for method, size, open_method in _adjustment_options(notes)]
    blocked = False
    for tail, method, size, excuses in sorted(options, key=lambda o: len(o[3])):
        try:
            status, found = _try_adjustment(range_for_tail(tail), reported, method, size)
        except BudgetExceeded:
            blocked = True
            continue
        if status != CONSISTENT:
            continue
        used = [method] * bool(method) + ['one_sided'] * (tail != 'two')
        params = {**({'m': found} if found else {}), **({'tail': tail} if tail != 'two' else {})}
        if excuses:
            return _outcome(CONDITIONAL, excuses[0], params, used)
        return _outcome(CONSISTENT, used=used)
    return _outcome(NOT_EVALUABLE, reason='BUDGET_EXCEEDED') if blocked else _outcome(PROVEN)


# --- templates ------------------------------------------------------------------------------------

_LENIENT_FIRST = (CONSISTENT, CONDITIONAL, NOT_EVALUABLE, PROVEN)


def _lenient(outcomes):
    """The most favourable of several readings of the same report."""
    return min(outcomes, key=lambda o: _LENIENT_FIRST.index(o['decision']))


def _strict(outcomes):
    """All statements must hold, so the least favourable one decides."""
    return min(outcomes, key=lambda o: (PROVEN, CONDITIONAL, NOT_EVALUABLE, CONSISTENT).index(o['decision']))


def _each_reading(bound, domains, check):
    """Run check(slot -> interval) for every combination of readings of the printed numbers."""
    slots = [slot for slot in domains if slot in bound.slots]
    choices = [token_preimages(bound.slots[slot]['raw'], domains[slot]) for slot in slots]
    return _lenient([check(dict(zip(slots, combo))) for combo in itertools.product(*choices)])


def _shown(iv, scale=1):
    return ' to '.join(dict.fromkeys(f'{float(x * scale):.6g}' for x in (iv.lo, iv.hi)))


def _from_core(result, scale=1):
    decision = PROVEN if result['status'] == INCONSISTENT else result['status']
    return _outcome(decision, computed=_shown(result['range'], scale))


def _count_share(bound):
    def check(v):
        return _from_core(core.verify_count_share(v['count'], v['share'], total=v.get('total'), rest=v.get('rest')))
    return _each_reading(bound, dict(count='count', total='count', rest='count', share='share'), check)


def _table_subtotal(bound):
    def domain(raw):
        whole = not re.search(r'[%％‰]', raw) and _readings(raw)[0][1] == 1
        return 'integer' if whole else 'diff'
    if len({bool(re.search(r'[%％‰]', e['raw'])) for e in bound.slots.values()}) > 1:
        raise NotEvaluableError('parts and total use different units')

    def check(v):
        return _from_core(core.verify_table_subtotal([iv for slot, iv in v.items() if slot != 'total'], v['total']))
    return _each_reading(bound, {slot: domain(e['raw']) for slot, e in bound.slots.items()}, check)


def _point(iv, name):
    if iv.width:
        raise NotEvaluableError(f'{name} is not one exact number')
    return int(iv.lo)


def _fits_continuous(mean, sd, n, a, b):
    """Could non-integer scores in [a, b] give this mean and SD?"""
    mu = min(max((a + b) / 2, mean.lo), mean.hi)
    return a <= mu <= b and (sd is None or sd.lo ** 2 <= Fraction(n, n - 1) * (b - mu) * (mu - a))


def _grim_grimmer(bound):
    notes = bound.notes
    summed = bool(re.search(r'\b(?:sum|total)[- ]?(?:med)?\s+scores?\b', notes, re.I))
    single = bool(re.search(r'\b(?:single|one|1)[- ]item\b', notes, re.I))

    def check(v):
        n, a, b = (_point(v[k], k) for k in ('n', 'scaleMin', 'scaleMax'))
        items = _point(v['items'], 'items') if 'items' in v else 1
        result = core.verify_grim_grimmer(v['mean'], v.get('sd'), n, a, b, items=items,
                                          scale_mode='sum' if summed and 'items' in v else 'item_mean')
        span = result['variance'] and QInterval(*(math.sqrt(x) for x in result['variance']))
        shown = dict(computed=f'SD {_shown(span)}' if span else 'no integer sum gives this mean')
        if result['status'] != INCONSISTENT:
            return _outcome(result['status'], reason=result['reason'], **shown)
        if 'items' not in v and not summed and not single and _fits_continuous(v['mean'], v.get('sd'), n, a, b):
            return _outcome(CONDITIONAL, 'multi_item', reason=result['reason'], **shown)
        return _outcome(PROVEN, reason=result['reason'], **shown)
    return _each_reading(bound, dict(mean='mean', sd='sd', n='count', scaleMin='integer', scaleMax='integer',
                                     items='count'), check)


_STATISTIC = re.compile(r'(?<![A-Za-z])(χ2|χ²|chi2|chi\^2|chi-squared?|[tFzZr])\s*(?:\([^()]*\)|[\d.,\s]*)\s*[=:]?\s*\Z', re.I)


def _statistic_kind(bound):
    m = _STATISTIC.search(bound.before('statistic'))
    if not m:
        raise NotEvaluableError('the text does not name the test statistic')
    name = m[1]
    return 'chi2' if len(name) > 1 else {'T': 't', 'f': 'F', 'Z': 'z', 'R': 'r'}.get(name, name)


def _raw_p_range(raw, tail):
    ends = {'two': (raw.lo, raw.hi), 'right': (raw.lo / 2, raw.hi / 2), 'left': (1 - raw.hi / 2, 1 - raw.lo / 2)}[tail]
    ends = tuple(map(core.as_interval, ends))
    return lambda bits: ends


def _p_ends(range_at):
    least, greatest = range_at(core.PRECISION_BITS[0])
    return _shown(QInterval(least.lo, greatest.hi))


def _nhst_p(bound):
    if ('statistic' in bound.slots) == ('rawP' in bound.slots):
        raise NotEvaluableError('bind either a statistic or a raw p')
    kind = _statistic_kind(bound) if 'statistic' in bound.slots else 'p_value'
    notes = _read_notes(bound.notes)

    def check(v):
        @lru_cache(maxsize=None)
        def range_for_tail(tail):
            if kind == 'p_value':
                return _raw_p_range(v['rawP'], tail)
            df = [_point(v[k], k) if k in v else None for k in ('df1', 'df2')]
            return lru_cache(maxsize=None)(lambda bits: core.nhst_p_range(kind, v['statistic'], *df, tail, bits))
        outcome = _solve_p(range_for_tail, v['p'], notes, directional=kind not in ('chi2', 'F'))
        return dict(outcome, computed=_p_ends(range_for_tail('two')))
    return _each_reading(bound, dict(statistic=kind, rawP='p_value', df1='count', df2='count', p='p_value'), check)


_MEASURE = re.compile(r'(?<![A-Za-z])(OR|RR|odds ratio|risk ratio|relative risk)\s*(?:=|:|of|was)?\s*\Z', re.I)
_OTHER_MODEL = re.compile(r'\baOR\b|\baRR\b|(?i:\badjusted\s+(?:odds|risk|relative|OR|RR|for\s+(?!multipl))|multivaria|logistic'
                          r'|\bcox\b|mantel|stratif|mcnemar|\bpaired\b|propensity|weighted)')
_TESTS = {'fisher': re.compile(r'\bfisher', re.I), 'yates': re.compile(r'\byates|continuity[- ]correct', re.I),
          'pearson': re.compile(r'\bpearson\S*\s+(?:chi|χ)', re.I)}


def _check_ratio(bound, table, reported):
    m = _MEASURE.search(bound.before('estimate'))
    if not m:
        raise NotEvaluableError('the text does not name the ratio')
    measure = 'OR' if m[1].upper() in ('OR', 'ODDS RATIO') else 'RR'
    stated = bool(re.search(r'haldane|anscombe|(?:added|adding)\s+0\.5', bound.notes, re.I))
    ratio = core.ratio_2x2(*table, measure, stated)
    if ratio is None:
        raise NotEvaluableError(f'{measure} is 0/0')
    shown = dict(computed=f'{measure} {float(ratio):.6g}')
    if reported.contains(ratio):
        return _outcome(CONSISTENT, used=['haldane'] * stated, **shown)
    if ratio and ratio != math.inf and reported.contains(1 / ratio):
        return _outcome(CONDITIONAL, 'reference_arm', **shown)
    if not stated and ratio in (0, math.inf) and reported.contains(core.ratio_2x2(*table, measure, True)):
        return _outcome(CONDITIONAL, 'haldane', **shown)
    return _outcome(PROVEN, **shown)


def _check_method_p(table, method, reported, notes):
    def range_for_tail(tail):
        return core.contingency_p_range(*table, method, tail)
    try:
        outcome = _solve_p(range_for_tail, reported, notes, directional=method == 'fisher')
        shown = dict(computed=f'{method} p {_p_ends(range_for_tail("two"))}')
    except BudgetExceeded:
        return _outcome(NOT_EVALUABLE, reason='BUDGET_EXCEEDED')
    if outcome['decision'] == PROVEN and notes.tail == 'one' and method != 'fisher':
        return _outcome(CONDITIONAL, 'one_sided', **shown)
    return dict(outcome, **shown)


def _check_table_p(bound, table, reported):
    text = bound.notes
    named = [m for m, pattern in _TESTS.items() if pattern.search(text)]
    notes = _read_notes(text)
    outcome = _lenient([_check_method_p(table, method, reported, notes) for method in named or _TESTS])
    if outcome['decision'] == PROVEN and len(named) != 1:
        return _outcome(CONDITIONAL, 'p_method', computed=outcome['computed'])
    return outcome


def _contingency_2x2(bound):
    if not {'estimate', 'p'} & set(bound.slots):
        raise NotEvaluableError('bind an estimate or a p-value')
    if _OTHER_MODEL.search(bound.notes):
        raise NotEvaluableError('the text reports an adjusted or paired analysis')

    def check(v):
        table = tuple(_point(v[k], k) for k in ('events1', 'total1', 'events2', 'total2'))
        if table[0] > table[1] or table[2] > table[3]:
            raise NotEvaluableError('events exceed totals')
        found = [_check_ratio(bound, table, v['estimate'])] if 'estimate' in v else []
        return _strict(found + ([_check_table_p(bound, table, v['p'])] if 'p' in v else []))
    counts = dict.fromkeys(('events1', 'total1', 'events2', 'total2'), 'count')
    return _each_reading(bound, dict(counts, estimate='ratio', p='p_value'), check)


_CHECKS = dict(count_share=_count_share, table_subtotal=_table_subtotal, grim_grimmer=_grim_grimmer, nhst_p=_nhst_p,
               contingency_2x2=_contingency_2x2)


def _capped(bound, outcome):
    """A mismatch stays conditional while the comparison or a stated exception is unsettled."""
    decision = outcome['decision']
    excepted = _EXCEPTION.search(bound.notes)
    if excepted and (decision == PROVEN or decision == CONSISTENT and outcome['used']):
        return dict(outcome, **_outcome(CONDITIONAL, 'exception', {'text': excepted.group()}))
    if decision == PROVEN and not _scope_verified(bound):
        return dict(outcome, **_outcome(CONDITIONAL, 'scope'))
    return outcome


def evaluate_span_locked_proof(spec, catalog, segments, delivered_spans=None):
    """Decide one proof: spec holds templateId, bindings (slot -> catalog id), scopeRefIds and excuseRefIds."""
    result = dict(templateId=spec.get('templateId'), decision=NOT_EVALUABLE, excuseHint=None, reason=None, computed=None,
                  reported=None, operands=[])
    try:
        bound = _bind(spec, catalog, segments, delivered_spans)
    except NotEvaluableError as error:
        return dict(result, reason=f'INVALID_BINDING: {error}')
    claimed = [bound.slots[k]['raw'] for k in ('p', 'estimate', 'share', 'sd', 'mean', 'total') if k in bound.slots]
    result.update(reported=claimed[0] if claimed else None, operands=[
        dict(slot=slot, **{k: e[k] for k in ('refId', 'segmentId', 'start', 'end', 'raw')}) for slot, e in bound.slots.items()])
    try:
        outcome = _capped(bound, _CHECKS[bound.template](bound))
    except (BudgetExceeded, NotEvaluableError) as error:
        return dict(result, reason=str(error))
    outcome.pop('used')
    return {**result, **outcome}
