"""Correction hunks as natural-key candidates, and reconstructed twins that undo or redo a whole correction.

Commands
    classify-hunks   admit a version-pair hunk only on an author statement or two independent A-layer proofs
    validate-twin    apply every notice hunk to one copy, then look for numbers and signals that no longer agree

A hunk reads before (wrong) -> after (corrected). For a proof it carries, for each version v, vSegments, vCatalog,
vProofSpec and vRange {segmentId, start, end}. A twin request holds segments [{id, text, tableId?}] of the version to
edit and noticeHunks whose segmentId, start and end locate the text to replace. direction 'reverse' edits the
corrected version back (after -> before); 'forward' edits the original (before -> after).
"""
from __future__ import annotations

import argparse
from collections import Counter
from dataclasses import dataclass, replace
from difflib import SequenceMatcher
from fractions import Fraction
import hashlib
from itertools import product, zip_longest
import json
import math
from pathlib import Path
import re
import sys

_APP_LOCAL = Path(__file__).resolve().parents[2] / 'app' / 'local'
if str(_APP_LOCAL) not in sys.path:
    sys.path.insert(0, str(_APP_LOCAL))

from hosted_runtime import numeric_proof  # noqa: E402
from stat_exact_core import CONSISTENT, NotEvaluableError, QInterval  # noqa: E402

CLOSURE_SCHEMA = 'falsify.correction-closure.v1'
NATURAL_KIND = 'natural-partial'
TWIN_KIND = 'reconstructed_twin'
_PROOF_INPUTS = tuple(f'{v}{name}' for v in ('v1', 'v2') for name in ('Segments', 'Catalog', 'ProofSpec', 'Range'))
_FIGURE = re.compile(r'\bfig|\bcharts?\b|\bplots?\b|\bpanels?\b|그림|차트', re.I)


def _root_group(*parts) -> str:
    raw = json.dumps(parts, ensure_ascii=False, sort_keys=True)
    return 'root-' + hashlib.sha256(raw.encode('utf-8')).hexdigest()[:12]


# --- purity gate ------------------------------------------------------------------------------------------------

def _plain(text: str) -> str:
    """Text without spaces and LaTeX markup, so 45\\% and 45% are the same print."""
    return re.sub(r'\\(?=[%&#$_])|[{}$~\s]', '', text)


# A command, script or escape stays as it is (first group); any other innermost {...} only groups what it holds (second).
_HELD = r'(?:[^{}\\]|\\.)*'
_GROUPING = re.compile(rf'(\\[A-Za-z@]+\*?(?:\[[^\]]*\])*(?:\{{{_HELD}\}})+|[\^_]\{{{_HELD}\}}|\\.)|\{{({_HELD})\}}', re.S)
# $40 to $50 is money: a closing $ follows its formula directly and has no digit after it.
_MATH = re.compile(r'(?<!\\)(\${1,2})(?=\S)((?:[^$\\]|\\.)+)(?<=\S)\1(?!\d)', re.S)
# Commands that only change how their argument, or the rest of their group, looks.
_STYLES = ('textbf|textit|emph|textrm|textsf|texttt|textnormal|textmd|textup|textsl|textsc|text|mbox|hbox|'
           'mathrm|mathbf|mathit|mathsf|mathtt|mathcal|mathbb|boldsymbol|bm|underline|num')
_SWITCHES = 'bf|bfseries|it|itshape|em|rm|sf|tt|sc|sl|normalfont'
_NESTED = _HELD
for _ in range(4):
    _NESTED = rf'(?:[^{{}}\\]|\\.|\{{{_NESTED}\}})*'
_COLOR = r'\s*(?:\[[^\]]*\])?\s*\{[^{}]*\}'
# {\bf x} after the command or script whose argument it is (first group), \textbf{x} after a command or script (third), or an escape.
_STYLE = re.compile(
    rf'(\\(?!(?:begin|end)\{{)[A-Za-z@]+\*?(?:\[[^\]]*\])*(?:\{{{_NESTED}\}})*|[\^_]\s*)?'
    rf'\{{\s*(?:\\(?:(?:{_SWITCHES})(?![A-Za-z@])|color{_COLOR})\s*)+({_NESTED})\}}'
    rf'|(\\[A-Za-z@]+|[\^_]\s*)?\\(?:{_STYLES}|textcolor{_COLOR})\s*\{{({_NESTED})\}}'
    r'|\\[^A-Za-z@]', re.S)


def _unstyle(match: re.Match) -> str:
    """The styled text alone; an argument or script keeps its braces, and \\item\\textbf{A} reads \\item A."""
    owner, switched, before, styled = match.groups()
    if switched is not None:
        return f'{owner}{{{switched}}}' if owner else switched
    if styled is None:
        return match[0]
    if before and before[0] in '^_':
        return f'{before}{{{styled}}}'
    return (before or '') + (' ' if before and re.match('[A-Za-z]', styled) else '') + styled


def _printed(latex: str) -> str:
    """What the PDF prints: no style, text escapes, math delimiters or grouping braces; twin of printed in latex-semantic-diff.mjs."""
    text, previous = latex, None
    while text != previous:
        previous, text = text, _STYLE.sub(_unstyle, text)
        if text == previous:
            text = _GROUPING.sub(lambda m: m[1] or m[2], text)
    return re.sub(r'(\\\\)|\\([%&_#$])', lambda m: m[1] or m[2], _MATH.sub(r'\2', text))


def _printed_sides(hunk: dict) -> dict:
    """before and after as printed, with the LaTeX kept where it differs; a side that already has its LaTeX is printed."""
    sides = {}
    for name in ('before', 'after'):
        latex = hunk.get(name)
        if isinstance(latex, str) and f'{name}Latex' not in hunk and _printed(latex) != latex:
            sides |= {name: _printed(latex), f'{name}Latex': latex}
    return sides


_PER_UNIT = {'%': 100, '％': 100, '‰': 1000}
_SAME_RELATION = {'<=': '≤', '≦': '≤', '>=': '≥', '≧': '≥', '~': '≈'}


def _exact(raw: str) -> tuple[str, int, dict]:
    """(relation, parts per unit or 1, {exact value with the unit divided out: its last printed place}), one value per reading."""
    match = numeric_proof.NUMERIC_TOKEN.fullmatch(raw)
    relation, scale = match['relation'] or '', _PER_UNIT.get((match['unit'] or '').strip(), 1)
    return _SAME_RELATION.get(relation, relation), scale, {value / Fraction(scale): ulp for value, ulp in numeric_proof._readings(raw)}


def _same_numeric_value(raw_a: str, raw_b: str) -> bool:
    """Do two prints state one exact value, as 40%, 40.0% and 0.40 do? A bare 40 is not 40%, and 1 is not 100%."""
    (relation_a, scale_a, values_a), (relation_b, scale_b, values_b) = _exact(raw_a), _exact(raw_b)
    common = values_a.keys() & values_b.keys()
    if relation_a != relation_b or (scale_a == 1) == (scale_b == 1):
        return relation_a == relation_b and bool(common)
    bare, places = (raw_a, values_a) if scale_a == 1 else (raw_b, values_b)
    # The parser reads 1,0 as 1.0, so its last place tells a decimal comma from a bare 1.
    return any('.' in bare or places[value] < 1 or abs(value) < 1 for value in common)


def _bound_slots(hunk: dict, version: str, proof: dict) -> dict:
    """Slot -> its number as printed in the hunk; empty when the range does not hold the hunk's own text."""
    place, printed = hunk[f'{version}Range'], hunk.get('before' if version == 'v1' else 'after')
    sid, start, end = place['segmentId'], place['start'], place['end']
    text = next((s['text'] for s in hunk[f'{version}Segments'] if s['id'] == sid), '')
    if not printed or not 0 <= start < end <= len(text) or _plain(text[start:end]) != _plain(printed):
        return {}
    return {op['slot']: op['raw'] for op in proof['operands']
            if op['segmentId'] == sid and op['start'] < end and start < op['end']}


def _prove_pair(hunk: dict) -> tuple[str, dict]:
    """(why the pair is refused or '', both decisions)."""
    if not all(isinstance(hunk.get(name), (dict, list)) for name in _PROOF_INPUTS):
        return 'no_author_statement_or_proof', {}
    proofs = {v: numeric_proof.evaluate_span_locked_proof(hunk[f'{v}ProofSpec'], hunk[f'{v}Catalog'], hunk[f'{v}Segments'])
              for v in ('v1', 'v2')}
    found = {f'{v}{name[0].upper()}{name[1:]}': proof[name] for v, proof in proofs.items() for name in ('decision', 'reason')}
    if (proofs['v1']['decision'], proofs['v2']['decision']) != (numeric_proof.PROVEN, CONSISTENT):
        return 'proof_pair_not_inconsistent_then_consistent', found
    old, new = (_bound_slots(hunk, v, proofs[v]) for v in ('v1', 'v2'))
    # A number with the same value in both versions is not what the hunk corrected, however it is printed.
    corrected = any(not _same_numeric_value(old[slot], new[slot]) for slot in old.keys() & new.keys())
    if not corrected or proofs['v1']['templateId'] != proofs['v2']['templateId']:
        return 'proof_not_bound_to_hunk', found
    return '', found


def _origin(provenance) -> dict:
    """The hunk's own provenance as hand-off fields; an object that already names its source is not nested again."""
    return provenance if isinstance(provenance, dict) and 'source' in provenance else {'source': provenance}


def _classify(hunk: dict) -> dict:
    hunk = {**hunk, **_printed_sides(hunk)}
    stated = hunk.get('authorStatedCorrection') is True
    refused, found = ('', {}) if stated else _prove_pair(hunk)
    twin = hunk.get('keyKind') == TWIN_KIND
    sealed_out = hunk.get('sealedNaturalEligible') is False
    admitted = not refused and not twin and not sealed_out
    basis = 'author_statement' if stated else None if refused else 'a_layer_proof'
    return {
        **{key: value for key, value in hunk.items() if key not in _PROOF_INPUTS},
        'status': 'natural_candidate' if admitted else 'clarification_or_extension',
        'reason': TWIN_KIND if twin else refused or ('sealed_natural_ineligible' if sealed_out else None),
        'admitted': admitted,
        'keyKind': TWIN_KIND if twin else NATURAL_KIND,
        'sealedNaturalEligible': admitted,
        'sharedRootGroup': hunk.get('sharedRootGroup') or _root_group(hunk.get('hunkId'), hunk.get('before'), hunk.get('after')),
        'provenance': {**_origin(hunk.get('provenance')), 'basis': basis, **found},
        'humanConfirmationRequired': True,
    }


def classify_version_pair_hunks(hunks: list[dict]) -> dict:
    """Candidate document for natural_key_builder verify-candidates; only admitted rows may become natural keys."""
    rows = [_classify(hunk) for hunk in hunks]
    return {'schema': CLOSURE_SCHEMA, 'admittedCount': sum(row['admitted'] for row in rows), 'candidates': rows}


# --- applying a notice ------------------------------------------------------------------------------------------

def _apply_hunks(segments: list[dict], hunks: list[dict], direction: str):
    """(twin segments, edits per segment) with every hunk applied to one copy, or None if any does not fit."""
    old, new = ('after', 'before') if direction == 'reverse' else ('before', 'after')
    texts, edits = {s['id']: s['text'] for s in segments}, {}
    for hunk in sorted(hunks, key=lambda h: (h['start'], h['end'])):
        sid, start, end = hunk['segmentId'], hunk['start'], hunk['end']
        placed = edits.setdefault(sid, [])
        clash = placed and (start < placed[-1][1] or start == placed[-1][0])
        if clash or sid not in texts or start < 0 or texts[sid][start:end] != hunk[old] or end - start != len(hunk[old]):
            return None
        placed.append((start, end, hunk[new]))
    return [dict(s, text=_edited(s['text'], edits.get(s['id'], ()))) for s in segments], edits


def _edited(text: str, edits) -> str:
    for start, end, new in reversed(edits):
        text = text[:start] + new + text[end:]
    return text


# --- numbers and their relations --------------------------------------------------------------------------------

_LABEL_BEFORE = re.compile(r'(?:\b(?:table|tab|fig|figs|figure|section|sec|eq|equation|ref|appendix)\.?\s*|\[)\Z', re.I)
_FRACTION_GAP = re.compile(r'\s*/\s*|\s+(?:out\s+)?of\s+(?:the\s+|all\s+)?', re.I)
_SAMPLE_BEFORE = re.compile(r'(?:\b[nN]\s*=|\b(?:Of|Among)(?:\s+(?:the|all))?)\s*\Z')
# Words beside a number that name it as a difference or a ratio of two others.
_CUES = {'diff': re.compile(r'\b(?:differ\w*|increas\w*|decreas\w*|reduc\w*|more|fewer|less|chang\w*|gap|remain\w*|points?)\b|차이|증가|감소', re.I),
         'ratio': re.compile(r'\b(?:ratio|fold|times|relative|RR)\b|배', re.I)}
# A whole number is a ratio in "ratio of 3", "3-fold" and "3:1", but not the 4 of "ratio of 12 to 4".
_WHOLE_RATIO_AFTER = re.compile(r'[\s-]*(?:fold|times)\b|\s*배|\s*:\s*1(?![\d.,:])', re.I)
_WHOLE_RATIO_BEFORE = re.compile(r'(?:\b(?:ratio|fold|relative|RR)\b|배)(?!.*(?:\b(?:to|and|vs\.?|versus|for|in|from|between)|:)\s*\Z)'
                                 r'|(?<![\d.,:])1\s*:\s*\Z', re.I | re.S)


def _values(raw: str) -> tuple[str, bool, list[QInterval]]:
    """(unit, whole, intervals) of a printed number; a whole count is exact, anything else is rounded."""
    match = numeric_proof.NUMERIC_TOKEN.fullmatch(raw)
    unit = (match['unit'] or '').strip()
    for domain in ('integer', 'diff') if not unit and re.fullmatch(r'\D*\d[\d,]*', raw) else ('diff',):
        try:
            readings = numeric_proof.token_preimages(raw, domain)
        except NotEvaluableError:
            continue
        return unit, domain == 'integer', [iv for iv in readings if not math.isinf(iv.width)]
    return unit, False, []


def _is_label(text: str, start: int, end: int, raw: str) -> bool:
    """The 3 of Table 3 or [3] and the 95% of a confidence interval name something; they are no result."""
    return (raw.isdigit() and bool(_LABEL_BEFORE.search(text[max(0, start - 12):start]))
            or bool(re.match(r'\s*(?:CI\b|confidence)', text[end:end + 12])))


@dataclass(eq=False)
class _Number:
    """One printed number: old is its value in the edited version, new its value once every edit is carried through."""
    segment: str
    table: str | None
    unit_id: tuple     # sentence or table row
    index: int         # position in that sentence or row
    start: int
    end: int
    raw: str
    unit: str
    whole: bool
    old: list          # intervals, one per reading of the print
    new: list
    cues: set          # relations that the words beside it name
    changed: bool = False
    twin_start: int | None = None   # where an edit reprints the same value
    twin_raw: str | None = None     # what an edit prints here, as 45.0% or 40% for 45%
    denominators: tuple = ()
    sample: bool = False   # a denominator, or printed as n = 20 or Of 20 patients


def _cues(before: str, after: str, whole: bool) -> set:
    beside = before + ' | ' + re.match(r'(?:[\s-]*\w+)?', after).group()
    cues = {name for name, words in _CUES.items() if words.search(beside)}
    if whole:
        cues.discard('ratio')
        if _WHOLE_RATIO_AFTER.match(after) or (_WHOLE_RATIO_BEFORE.search(before) and not re.match(r'\s*:\s*\d', after)):
            cues.add('ratio')
    return cues


def _segment_numbers(segment: dict) -> list[_Number]:
    text, numbers = segment['text'], []
    tokens = numeric_proof.lex_numeric_tokens(text)
    for row, (left, right) in enumerate(numeric_proof._sentences(text)):
        inside = [t for t in tokens if left <= t[0] < right and not _is_label(text, *t)]
        first = len(numbers)
        for index, (start, end, raw) in enumerate(inside):
            unit, whole, old = _values(raw)
            cues = _cues(text[max(left, start - 25):start], text[end:right], whole)
            numbers.append(_Number(segment['id'], segment.get('tableId'), (segment['id'], row), index, start, end, raw,
                                   unit, whole, old, old, cues))
        _bind_denominators(text, numbers[first:])
    return numbers


def _bind_denominators(text: str, row: list[_Number]) -> None:
    """9/20 and 9 of 20 bind their own pair; a sample size such as n = 20 serves the other counts of the sentence."""
    counts = [n for n in row if n.whole]
    for number, following in zip(row, row[1:]):
        if number.whole and following.whole and _FRACTION_GAP.fullmatch(text[number.end:following.start]):
            number.denominators, following.sample = (following,), True
    samples = [n for n in counts if not n.denominators and _SAMPLE_BEFORE.search(text[max(0, n.start - 14):n.start])]
    for number in samples:
        number.sample = True
    for number in counts:
        if not number.denominators and not number.sample:
            number.denominators = tuple(samples)


def _mark_edits(numbers: list[_Number], twin_segments: list[dict], edits: dict) -> None:
    """Pair the numbers an edit touches with the numbers printed there in the twin."""
    texts = {s['id']: s['text'] for s in twin_segments}
    for sid, placed in edits.items():
        shift, tokens = 0, numeric_proof.lex_numeric_tokens(texts[sid])
        for start, end, new in placed:
            left, right = start + shift, start + shift + len(new)
            shift += len(new) - (end - start)
            touched = [n for n in numbers if n.segment == sid and n.start < end and start < n.end]
            printed = [t for t in tokens if t[0] < right and left < t[1]]
            for number, token in _pair_tokens(touched, printed):
                if token and _same_numeric_value(number.raw, token[2]):
                    number.twin_start, number.twin_raw, number.new = token[0], token[2], _reprinted(number, token[2])
                else:
                    number.changed, number.twin_raw, number.new = True, token and token[2], _values(token[2])[2] if token else []


def _reprinted(number: _Number, raw: str) -> list:
    """Intervals of the twin's print of an unchanged value, in the unit of the edited version."""
    factor = Fraction(_exact(number.raw)[1], _exact(raw)[1])
    return [iv if factor == 1 else iv * factor for iv in _values(raw)[2]]


def _pair_tokens(touched: list[_Number], printed: list[tuple]) -> list[tuple]:
    """(number, its token in the twin or None): by position, or around the common values when the count changes."""
    if len(touched) == len(printed):
        return list(zip(touched, printed))
    raws = [n.raw for n in touched]
    old, new = ([next((r for r in raws if _same_numeric_value(r, raw)), raw) for raw in side] for side in (raws, [t[2] for t in printed]))
    blocks = SequenceMatcher(None, old, new, autojunk=False).get_opcodes()
    return [pair for _, a, b, c, d in blocks for pair in zip_longest(touched[a:b], printed[c:d]) if pair[0]]


def _twin_offset(number: _Number, edits: dict) -> int:
    if number.twin_start is not None:
        return number.twin_start
    return number.start + sum(len(new) - (end - start) for start, end, new in edits.get(number.segment, ()) if end <= number.start)


# Each relation yields (name, operands, function of one interval per operand) for a printed number t and a changed x.

def _divide(a: QInterval, b: QInterval, scale: int = 1):
    return a / b * scale if b.lo > 0 else None


def _gap(a: QInterval, b: QInterval):
    gap = a - b
    return QInterval(max(gap.lo, -gap.hi, 0), max(gap.hi, -gap.lo))


def _total(*parts: QInterval):
    return sum(parts[1:], parts[0])


def _samples(number: _Number) -> set:
    return {(iv.lo, iv.hi) for d in number.denominators for iv in d.old}


class _Layout:
    """Sentences, table rows and table columns of the edited version."""

    def __init__(self, segments: list[dict]):
        self.numbers = [n for s in segments for n in _segment_numbers(s)]
        self.rows, self.columns = {}, {}
        for n in self.numbers:
            self.rows.setdefault(n.unit_id, []).append(n)
            self.columns.setdefault((n.table, n.index), []).append(n)
        self.samples = {key: {(iv.lo, iv.hi) for n in row if n.sample for iv in n.old} for key, row in self.rows.items()}

    def near(self, t: _Number, x: _Number) -> bool:
        """Same sentence, same table, or two passages about the same denominator."""
        return (t.unit_id == x.unit_id or (t.table is not None and t.table == x.table)
                or bool(self.samples[t.unit_id] & self.samples[x.unit_id]))

    def line(self, t: _Number, x: _Number) -> list:
        """The sentence, table row or table column that t shares with x."""
        if t.unit_id == x.unit_id:
            return self.rows[t.unit_id]
        same_column = t.table is not None and (t.table, t.index) == (x.table, x.index)
        return self.columns[t.table, t.index] if same_column else []

    def relations(self, t: _Number, x: _Number):
        if self.near(t, x):
            yield from _identity(t, x)
            yield from _fractions(t, x, self.rows[x.unit_id])
        if t.table is not None and t.unit_id == x.unit_id:
            yield from _cells(t, x, self.rows[t.unit_id])
        line = self.line(t, x)
        if line:
            yield from _comparisons(t, x, line)
            yield from _sums(t, x, line)


def _identity(t, x):
    if t.unit != x.unit or t.whole != x.whole:
        return
    if _samples(t) == _samples(x) if t.denominators else t.unit_id == x.unit_id or not x.whole:
        yield 'identity', (x,), lambda a: a
    if t.unit == '%':
        yield 'N-x', (x,), lambda a: 100 - a


def _share_scales(t) -> tuple:
    if t.unit:
        return (100,) if t.unit in '%％' else (1000,)
    if t.whole:
        return (100,) if t.table is not None else ()   # a whole number under a % heading
    return (100, 1)


def _fractions(t, x, row):
    """x/N and N-x for a printed denominator, with x or N changed."""
    for count, total in [(n, d) for n in row for d in n.denominators if x in (n, d) and t not in (n, d)]:
        yield from _shares(t, count, total)
        if t.whole:
            yield 'N-x', (total, count), lambda a, b: _gap(a, b) if a.lo >= b.hi else None


def _cells(t, x, row):
    """x/N in a table row without slashes: two counts right beside t, or anywhere to its left if t is not whole itself."""
    for side in (row[max(0, t.index - 2) if t.whole else 0:t.index], row[t.index + 1:t.index + 3]):
        for y in side if x in side and x.whole and not x.denominators else ():
            if y.whole and y is not x and not _other_share_holds(t, x, y):
                yield from _shares(t, x, y)
                yield from _shares(t, y, x)


def _other_share_holds(t, a, b) -> bool:
    """Is t a count of the row 60 | 27 | 45, so that 27 of 60 is 45% before and after the edit, and not itself 27 of 45?"""
    return t.whole and any(
        _agrees(share, 'x/N', function, [op.old for op in operands])
        and (share.twin_raw or not share.changed)
        and _agrees(_in_twin(share), 'x/N', function, [op.new for op in operands])
        for share, other in ((a, b), (b, a)) for pair in ((other, t), (t, other))
        for _, operands, function in _shares(share, *pair))


def _shares(t, count, total):
    for scale in _share_scales(t):
        yield 'x/N', (count, total), lambda a, b, k=scale: _divide(a, b, k)


def _comparisons(t, x, line):
    """Difference and ratio of two alike numbers: neighbours of t in a table, or in a sentence that names the relation."""
    at, table = line.index(t), t.table is not None
    for group in (line[max(0, at - 2):at], line[at + 1:at + 3]) if table else (line,):
        for y in group if x in group else ():
            if y in (t, x) or (y.unit, y.whole) != (x.unit, x.whole):
                continue
            if (table or 'diff' in t.cues) and t.unit in ('', x.unit) and t.whole >= x.whole:
                yield 'diff', (x, y), _gap
            if ('ratio' in t.cues or table and not t.whole) and not t.unit:
                yield 'ratio', (x, y), _divide
                yield 'ratio', (y, x), _divide


def _sums(t, x, line):
    """Two or more neighbours next to t, x among them, that add up to t."""
    at = line.index(t)
    for side in (line[:at][::-1], line[at + 1:]):
        for size, part in enumerate(side, 1):
            if (part.unit, part.whole) != (t.unit, t.whole):
                break
            if size > 1 and x in side[:size]:
                yield 'sum', tuple(side[:size]), _total


def _agrees(t: _Number, name: str, function, readings) -> bool:
    """Can some reading of the operands give the number t prints?"""
    rounded = t.whole and name in ('x/N', 'ratio')
    printed = numeric_proof.token_preimages(t.raw, 'diff') if rounded else t.old
    results = [function(*combo) for combo in product(*readings)]
    return any(r.meets(p) for r in results if r for p in printed)


def _distance(t: _Number, others) -> float:
    """Characters between t and the nearest of the others in its segment."""
    return min((max(n.start - t.end, t.start - n.end) for n in others if n.segment == t.segment), default=math.inf)


def _in_twin(number: _Number) -> _Number:
    return replace(number, raw=number.twin_raw or number.raw, old=number.new)


def _gives(t: _Number, count: _Number, total: _Number) -> bool:
    """Do two untouched numbers give the share t prints?"""
    return not (count.changed or total.changed) and any(
        _agrees(t, name, function, [op.old for op in operands]) for name, operands, function in _shares(t, count, total))


def _explicit_own_fraction(t: _Number, row: list[_Number]) -> float:
    """Distance to the nearest untouched count and denominator that already give the share t prints, as in 18/40 (45%)."""
    pairs = [(n, d) for n in row for d in n.denominators if t not in (n, d)]
    return min((_distance(t, pair) for pair in pairs if _gives(t, *pair)), default=math.inf)


def _table_row_own_fraction(t: _Number, row: list[_Number]) -> bool:
    """Do two untouched counts right beside t in its table row already give the share t prints, as in 18 | 40 | 45%?"""
    sides = (row[max(0, t.index - 2):t.index], row[t.index + 1:t.index + 3]) if t.table is not None else ()
    return any(_gives(t, *pair) for side in sides if len(side) == 2 and all(n.whole for n in side) for pair in (side, side[::-1]))


def _is_explained(t: _Number, name: str, operands, own: float, own_row: bool) -> bool:
    """Does t follow from its own fraction rather than from these operands? A row speaks only against other rows."""
    if own < _distance(t, operands) and not (name == 'diff' and name in t.cues):
        return True
    return own_row and name in ('identity', 'x/N', 'N-x') and all(op.unit_id != t.unit_id for op in operands)


def _stale(t: _Number, layout: _Layout, wave: list[_Number]):
    """The first relation that gives t from the replaced values but not from the new ones."""
    row, twin = layout.rows[t.unit_id], _in_twin(t)
    own, own_row = _explicit_own_fraction(t, row), _table_row_own_fraction(t, row)
    for name, operands, function in (r for x in wave for r in layout.relations(t, x)):
        if _is_explained(t, name, operands, own, own_row):
            continue
        new = [op.new for op in operands]
        if _agrees(t, name, function, [op.old for op in operands]) and not _agrees(twin, name, function, new):
            carried = [r for r in [function(*(values[0] for values in new)) if all(new) else None] if r]
            return name, operands, carried
    return None


def scan_cascade(segments: list[dict], twin_segments: list[dict], edits: dict) -> list[dict]:
    """Unedited numbers that follow from the replaced values and contradict the new ones, to a fixed point."""
    layout, found = _Layout(segments), []
    _mark_edits(layout.numbers, twin_segments, edits)
    wave = [n for n in layout.numbers if n.changed]
    while wave:
        stale = [(t, _stale(t, layout, wave)) for t in layout.numbers if not t.changed]
        stale = [(t, relation) for t, relation in stale if relation]
        for t, (name, operands, carried) in stale:
            t.changed, t.new = True, carried
            found.append({'segmentId': t.segment, 'start': _twin_offset(t, edits), 'raw': t.twin_raw or t.raw, 'operation': name,
                          'operands': [op.raw for op in operands]})
        wave = [t for t, _ in stale]
    return found


# --- sensor invariance ------------------------------------------------------------------------------------------

def signal_key(signal: dict) -> tuple:
    return (signal.get('pageIndex'), signal.get('family'), signal.get('kind'), signal.get('subtype'), signal.get('itemId') or '',
            ' '.join(str(signal.get('excerpt') or '').split())[:120],
            json.dumps(signal.get('reported'), sort_keys=True, ensure_ascii=False))


def sensor_report(pdf_bytes: bytes) -> dict:
    """Offline Layer-0 report of one PDF from its own evidence store."""
    from paper_blue_sensor import run_blue_sensor
    from paper_evidence import EvidenceStore
    store, file_hash = EvidenceStore(), hashlib.sha256(pdf_bytes).hexdigest()
    paper_id = store.prepare(pdf_bytes, file_hash)['paperId']
    return run_blue_sensor(paper_id, file_hash, include_external_oracle=False, store=store)


def _report_of(request: dict, name: str) -> dict | None:
    """The sensor report for p1, twin or validationP0: from its PDF, or as given (a report or a list of signals)."""
    if request.get(f'{name}Pdf') is not None:
        return sensor_report(request[f'{name}Pdf'])
    given = request.get(f'{name}Signals')
    return {'signals': given} if isinstance(given, list) else given


def compare_sensors(request: dict) -> dict:
    twin, original = _report_of(request, 'twin'), _report_of(request, 'validationP0')
    base = original or _report_of(request, 'p1')
    if twin is None and base is None:
        return {'sensorChecked': False, 'sensorTruncated': False, 'unexpectedSignals': []}
    if twin is None or base is None:
        raise ValueError('the sensor check needs the twin and either p1 or validationP0')
    truncated = any(report.get('truncated') is True for report in (twin, base))
    allowed = Counter(map(signal_key, base['signals']))
    if original is None:
        allowed += Counter(map(signal_key, request.get('expectedEditSignals') or ()))
    unexpected = []
    for signal in twin['signals']:
        if allowed[signal_key(signal)]:
            allowed[signal_key(signal)] -= 1
        else:
            unexpected.append(signal)
    # A cut baseline may have held the signal, so only a complete one can show that it is new.
    return {'sensorChecked': True, 'sensorTruncated': truncated, 'unexpectedSignals': unexpected,
            'artifact': bool(unexpected) and base.get('truncated') is not True}


# --- twins ------------------------------------------------------------------------------------------------------

def _touches_figure(hunk: dict) -> bool:
    return any(_FIGURE.search(str(hunk.get(name) or '')) for name in ('surface', 'kind', 'locationLabel', 'location'))


def validate_reconstructed_twin(request: dict) -> dict:
    """Build and check one twin. It is always a synthetic artefact and never enters the sealed natural layer."""
    hunks, direction = request.get('noticeHunks') or [], request.get('direction', 'reverse')
    if direction not in ('reverse', 'forward'):
        raise ValueError(f'direction must be reverse or forward: {direction!r}')
    result = {
        'schema': CLOSURE_SCHEMA, 'direction': direction, 'accepted': False, 'rejected': True, 'reason': None,
        'admitted': False, 'keyKind': TWIN_KIND, 'sealedNaturalEligible': False, 'humanConfirmationRequired': True,
        'sharedRootGroup': request.get('sharedRootGroup') or _root_group([[h.get(k) for k in ('hunkId', 'before', 'after')] for h in hunks]),
        'provenance': request.get('provenance'), 'figureCheckRequired': any(map(_touches_figure, hunks)),
    }
    if request.get('hasOriginalP0') is True:
        return dict(result, reason='use_original_p0')
    applied = _apply_hunks(request['segments'], hunks, direction) if hunks else None
    if applied is None or request.get('appliedCount', len(hunks)) != len(hunks):
        return dict(result, reason='partial_inversion_rejected')
    twin_segments, edits = applied
    residual, sensors = scan_cascade(request['segments'], twin_segments, edits), compare_sensors(request)
    artifact = sensors.pop('artifact', False)
    return dict(result, **sensors, rejected=artifact, reason='cascade_artifact' if artifact else None,
                accepted=not (artifact or residual or sensors['sensorTruncated']),
                appliedCount=len(hunks), twinSegments=twin_segments, cascadeIncomplete=bool(residual), residualTokens=residual)


# --- command line -----------------------------------------------------------------------------------------------

def _cmd_classify(args) -> dict:
    document = json.loads(args.input.read_text(encoding='utf-8'))
    return classify_version_pair_hunks(document if isinstance(document, list) else document['hunks'])


def _cmd_twin(args) -> dict:
    request = json.loads(args.input.read_text(encoding='utf-8'))
    pdfs = {'p1Pdf': args.p1_pdf, 'twinPdf': args.twin_pdf, 'validationP0Pdf': args.p0_pdf}
    return validate_reconstructed_twin({**request, **{name: path.read_bytes() for name, path in pdfs.items() if path}})


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    commands = parser.add_subparsers(dest='command', required=True)
    classify = commands.add_parser('classify-hunks', help='purity gate for version-pair hunks')
    classify.set_defaults(run=_cmd_classify)
    twin = commands.add_parser('validate-twin', help='atomic closure check for a reconstructed twin')
    twin.set_defaults(run=_cmd_twin)
    for name in ('--p1-pdf', '--twin-pdf', '--p0-pdf'):
        twin.add_argument(name, type=Path)
    for command in (classify, twin):
        command.add_argument('--input', type=Path, required=True)
        command.add_argument('--out', type=Path)
    args = parser.parse_args(argv)
    try:
        text = json.dumps(args.run(args), ensure_ascii=False, indent=2) + '\n'
    except (ValueError, OSError, KeyError) as exc:
        print(f'{args.command}: {type(exc).__name__}: {exc}', file=sys.stderr)
        return 2
    if args.out:
        args.out.write_text(text, encoding='utf-8')
    else:
        print(text, end='')
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
