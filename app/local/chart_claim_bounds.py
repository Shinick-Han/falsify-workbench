"""Outward value bounds for native PDF chart marks, and checks of reported numbers against them.

Only vector drawings are measured. Each tick contributes a box of possible positions; every pair of ticks gives an
affine enclosure of the axis, and their intersection bounds the value of a mark. A claim is
PROVEN_INCONSISTENT_AS_REPORTED only when every reading of the printed number is disjoint from that bound.

Public API:
  extract_vector_chart_bounds(raw_pdf, figure_items) -> one panel per figure item (display-space bbox)
  parse_error_bar_spec(text, panel_letter=None) -> 'SD:1', 'SE:2', 'CI:95', ..., 'ambiguous' or None
  verify_chart_claim(claim, panels, require_error_type=False) -> {'verdict', 'reason', 'panelId', 'readings'}
    claim: {valueRaw, seriesLabel?, barLabel?, xValue?, panelId?, axisSide?, errorMarginRaw?, errorType?, metricKind?}
"""
from bisect import bisect_left
from collections import Counter
from dataclasses import dataclass
from fractions import Fraction
from functools import lru_cache
import itertools
import math
import re

import pymupdf

from hosted_runtime.numeric_proof import PROVEN, token_preimages
from paper_chart_geometry import _value, fit_axis
from paper_chart_vectors import _bboxlog, _clip_uncertain, _dist, _flatten_cubic, _freeze, _split, _unique_coords
from paper_vector_chart_audit import _clusters, _figure_label, _unrotated
from stat_exact_core import CONSISTENT, NOT_EVALUABLE, NotEvaluableError, QInterval, as_interval, exp_iv, ln_iv

CONDITIONAL = 'CONDITIONAL'
# Search distances in points. They pick candidates; the verdict rests on the intervals alone.
_TICK_LENGTH = 12
_TICK_GAP = 15
_TOUCH = 2.0
_IMAGES = ('fill-image', 'fill-imgmask', 'fill-shade')
_IDENTITY = (1, 0, 0, 1, 0, 0)
_SCALE = r'(?:hundreds|thousands|millions|billions)'
_MULTIPLIERS = (
    # scientific: x10^3, a lone 1e6, (10^3)
    re.compile(r'(?<!\w)[×x]\s*10(?:\s*\^?\s*[+\-−]?\d+)?|^\s*1e[+\-−]?\d+\s*$'
               r'|\(\s*(?:[×x]\s*)?(?:10\s*\^|1e)[+\-−]?\d+\s*\)', re.I),
    # a unit set apart: (in millions of USD), "Revenue, millions", "USD / thousands", a lone "Millions"
    re.compile(rf'(?:\(\s*|,\s*)(?:in\s+)?{_SCALE}\b|/\s*{_SCALE}\b|^\s*{_SCALE}\s*$', re.I),
    # running words: "income in thousands", "in millions of USD", but not "in hundreds of hospitals"
    re.compile(rf'\bin\s+{_SCALE}\b(?:\s*$|\s+of\s+(?:USD|EUR|GBP|KRW|JPY|CAD|AUD|dollars?|euros?|pounds?|won|yen'
               r'|rupees?|yuan)\b)', re.I))
_CAPTION = re.compile(r'\s*(?:Figure|Fig\.?|Table)\s*S?\d', re.I)


class _Refusal(NotEvaluableError):
    """A named reason why the chart cannot decide the claim."""


# --- calibrated axes ------------------------------------------------------------------------------

def _around(center, eps):
    center, eps = Fraction(center), Fraction(eps)
    return QInterval(center - eps, center + eps)


def _through_pairs(x, anchors):
    """Intersect y_i + (y_j - y_i) * (x - x_i) / (x_j - x_i) over every pair whose x intervals do not overlap."""
    lo, hi = -math.inf, math.inf
    for (xi, yi), (xj, yj) in itertools.permutations(anchors, 2):
        if xi.meets(xj):
            continue
        part = yi + (yj - yi) * ((x - xi) / (xj - xi))
        lo, hi = max(lo, part.lo), min(hi, part.hi)
    if lo > hi or lo == -math.inf:
        raise _Refusal('axis_inconsistent')
    return QInterval(lo, hi)


def _log10_iv(value):
    power = round(math.log10(value))
    if Fraction(10) ** power == value:
        return as_interval(power)
    return ln_iv(value) / ln_iv(Fraction(10))


@dataclass(frozen=True)
class Axis:
    scale: str
    ticks: tuple     # (pixel QInterval, linear or log10 value QInterval)
    rising: bool     # the value grows with the page coordinate
    percent: bool
    proportion: bool
    origin: float    # page coordinate of zero, or of the tick nearest to it
    slack: float     # largest tick position error
    span: tuple
    align: float     # where the tick labels sit across the axis

    def value(self, pixel):
        """Every axis value that the page interval can stand for."""
        scaled = _through_pairs(pixel, self.ticks)
        return exp_iv(scaled * ln_iv(Fraction(10))) if self.scale == 'log' else scaled

    def pixel(self, value):
        value = Fraction(str(value))
        if self.scale == 'log' and value <= 0:
            raise _Refusal('nonpositive_on_log_axis')
        target = _log10_iv(value) if self.scale == 'log' else as_interval(value)
        return _through_pairs(target, [(t, p) for p, t in self.ticks])


def _tick_dict(word):
    value, explicit = _value(word['text'].rstrip('%'))
    if value is None or not word['upright']:
        return None
    x0, y0, x1, y1 = word['box']
    return dict(value=value, explicitLog=explicit, word=word, low=(x0, y0), high=(x1, y1),
                mid=((x0 + x1) / 2, (y0 + y1) / 2))


def _axis_fits(words, dim, extent):
    """Disjoint tick groups that calibrate one page direction; labels may share either edge or their center."""
    ticks = [t for t in map(_tick_dict, words) if t]
    fits = []
    for edge in ('low', 'high', 'mid') if dim else ('mid',):
        rows = [dict(t, pixel=t['mid'][dim], align=t[edge][1 - dim]) for t in ticks]
        fits += filter(None, (fit_axis(group, extent) for group in _clusters(rows, 'align', 3)))
    fits.sort(key=lambda f: len(f['usedTicks']) - len(f['rejectedTicks']), reverse=True)
    chosen, taken = [], set()
    for fit in fits:
        ids = {id(t['word']) for t in fit['ticks']}
        if not ids & taken:
            chosen.append(fit)
            taken |= ids
    return chosen


def _tick_position(tick, segments, dim):
    """The unique tick line beside the label, or the label center with its full half extent as error."""
    low, high, center, across = tick['low'], tick['high'], tick['mid'][dim], 1 - dim
    half = (high[dim] - low[dim]) / 2
    found = {}
    for a, b, width in segments:
        near, far = sorted((a[across], b[across]))
        if abs(a[dim] - b[dim]) > .1 or not 0 < far - near <= _TICK_LENGTH or abs(a[dim] - center) > half:
            continue
        if -1 <= max(near - high[across], low[across] - far) <= _TICK_GAP:
            line = round((a[dim] + b[dim]) / 2, 2)
            found[line] = max(found.get(line, 0), width)
    if len(found) == 1:
        (line, width), = found.items()
        return _around(line, max(width / 2, .25)), max(width / 2, .25)
    return _around(center, max(half, 1.0)), max(half, 1.0)


def _origin(centers, values, log):
    """Page coordinate of zero, or of the tick nearest to it, from the measured ticks and not the label centers."""
    (low, first), (high, last) = min(zip(values, centers)), max(zip(values, centers))
    return first if log else first + float((min(max(0, low), high) - low) / (high - low)) * (last - first)


def _build_axis(fit, segments, words, dim):
    if fit['rejectedTicks']:
        raise _Refusal('axis_inconsistent')
    ticks, log = fit['usedTicks'], fit['scale'] == 'log'
    placed = [_tick_position(t, segments, dim) for t in ticks]
    exact = [Fraction(str(t['value'])) for t in ticks]
    pairs = tuple((p, _log10_iv(v) if log else as_interval(v)) for (p, _), v in zip(placed, exact))
    for pixel, value in pairs:
        if not _through_pairs(pixel, pairs).meets(value):
            raise _Refusal('axis_inconsistent')
    centers = [float((p.lo + p.hi) / 2) for p, _ in placed]
    percent = all(t['word']['text'].endswith('%') for t in ticks) or _percent_title(ticks, words, dim)
    return Axis(fit['scale'], pairs, fit['slope'] > 0, percent, not percent and min(exact) >= 0 and max(exact) <= 1,
                _origin(centers, exact, log), max(eps for _, eps in placed),
                (min(centers), max(centers)), sum(t['mid'][1 - dim] for t in ticks) / len(ticks))


def _percent_title(ticks, words, dim):
    """A vertical axis title such as "Accuracy (%)" within 40 pt of the tick labels."""
    low, high = min(t['low'][1 - dim] for t in ticks), max(t['high'][1 - dim] for t in ticks)
    return any('%' in w['text'] and not w['upright'] and low - 40 <= w['box'][0] and w['box'][2] <= high + 40
               for w in words)


# --- page content ---------------------------------------------------------------------------------

def _word(chars, upright, line):
    text, raised = '', False
    for char, _, superscript in chars:
        text += '^' + char if superscript and not raised and text else char
        raised = superscript
    boxes = [box for _, box, _ in chars]
    box = (min(b[0] for b in boxes), min(b[1] for b in boxes), max(b[2] for b in boxes), max(b[3] for b in boxes))
    return dict(text=text, box=box, upright=upright, line=line)


def _page_words(page):
    """Words with their direction. A raised exponent reads 10^2; plain extraction would print 102."""
    words = []
    for block in page.get_text('rawdict', flags=pymupdf.TEXTFLAGS_WORDS)['blocks']:
        for line in block.get('lines', ()):
            chars = [(c['c'], c['bbox'], bool(span['flags'] & 1)) for span in line['spans'] for c in span['chars']]
            for blank, group in itertools.groupby(chars, key=lambda c: c[0].isspace()):
                if not blank:
                    words.append(_word(list(group), line['dir'][0] > .99, line['bbox']))
    return _words_in(words, page.rect)


def _middle(box):
    return pymupdf.Point((box[0] + box[2]) / 2, (box[1] + box[3]) / 2)


def _words_in(words, area):
    return [w for w in words if area.contains(_middle(w['box']))]


def _phrases(words):
    out = []
    for word in (w for w in words if w['upright']):
        x0, y0, x1, y1 = word['box']
        if out and out[-1]['line'] == word['line'] and 0 <= x0 - out[-1]['box'][2] <= .5 * (y1 - y0):
            last = out[-1]
            box = last['box']
            last['text'] += ' ' + word['text']
            last['box'] = (box[0], min(box[1], y0), x1, max(box[3], y1))
        else:
            out.append(dict(word))
    return out


def _rgb(color):
    return tuple(round(c, 3) for c in color) if color else None


def _paint(raw, key, opacity):
    """The visible color; paint without a stated opacity is opaque."""
    alpha = raw.get(opacity)
    return _rgb(raw.get(key)) if alpha is None or alpha > 0 else None


def _drawings(page, area):
    """Visible drawings that touch the figure, each marked when a clip may cut it."""
    out, stack = [], []
    for raw in page.get_drawings(extended=True):
        item = _freeze(raw)
        while stack and stack[-1]['level'] >= item['level']:
            stack.pop()
        if item['type'] == 'clip':
            stack.append(item)
        elif item['type'] in ('s', 'f', 'fs') and item['rect']:
            alpha = raw.get('fill_opacity')
            item.update(fill=_paint(raw, 'fill', 'fill_opacity'), color=_paint(raw, 'color', 'stroke_opacity'),
                        alpha=1 if alpha is None else alpha,
                        clipped=_clip_uncertain(stack, item['rect']), eps=(raw.get('width') or 0) / 2)
            if item['fill'] or item['color']:
                out.append(item)
    return [d for d in out if _overlaps(d['rect'], area)]


def _overlaps(box, area):
    return box[0] <= area.x1 and box[2] >= area.x0 and box[1] <= area.y1 and box[3] >= area.y0


def _covers(drawings, page):
    """(paint order, inset box, kind) of opaque fills, then of images and shadings."""
    found = [(d['seqno'], d['rect'], 'fill') for d in drawings if d['fill'] and d['alpha'] >= .999]
    found += [(seq, box, 'image') for seq, (code, box) in enumerate(_bboxlog(page)) if code in _IMAGES]
    inset = [(seq, (b[0] + .5, b[1] + .5, b[2] - .5, b[3] - .5), kind) for seq, b, kind in found]
    return [c for c in inset if c[1][0] < c[1][2] and c[1][1] < c[1][3]]


def _crosses(a, b, box):
    """The segment runs through the inside of the box."""
    start, end = 0.0, 1.0
    for dim in (0, 1):
        step, low, high = b[dim] - a[dim], box[dim], box[dim + 2]
        if step == 0:
            if not low < a[dim] < high:
                return False
            continue
        first, last = sorted(((low - a[dim]) / step, (high - a[dim]) / step))
        start, end = max(start, first), min(end, last)
    return start < end


def _hidden(path, seq, covers, *, own=(), whole_edge=False):
    """Later opaque paint, of any color, lies on the path; own holds the paint orders of the path's own markers.

    A bar end stays readable until paint spans its whole width."""
    for order, box, kind in covers:
        if order <= seq or order in own:
            continue
        if whole_edge and kind != 'image' and (box[0] > path[0][0] + 1.5 or box[2] < path[-1][0] - 1.5):
            continue
        if any(_crosses(a, b, box) for a, b in zip(path, path[1:])):
            return True
    return False


# --- strokes and legend ---------------------------------------------------------------------------

def _polyline(part):
    """Vertices of one connected path and the largest distance from its cubics."""
    points, bound = [part[0][1][0]], 0.0
    for op, controls in part:
        if op == 'l':
            points.append(controls[1])
            continue
        flat, error = _flatten_cubic(controls, _IDENTITY, (0, 0, 0, 0), 72, 64)
        points += [p for p, _, _ in flat[1:]]
        bound = max(bound, error)
    return points, bound


def _strokes(drawings):
    """Connected strokes; a line drawn as consecutive separate segments becomes one stroke."""
    out, last = [], {}
    for index, d in enumerate(drawings):
        if d['type'] != 's' or not d['color']:
            continue
        style = (d['color'], _dash(d))
        for part in _split(d['items']) or ():
            points, bound = _polyline(part)
            stroke = dict(points=points, eps=d['eps'] + bound, half=d['eps'], style=style, seq=d['seqno'],
                          clipped=d['clipped'], ids={index})
            before = last.get(style)
            vertical = len(points) == 2 and abs(points[0][0] - points[1][0]) <= .1
            if before and not vertical and _dist(before['points'][-1], points[0]) <= .05:
                before['points'] += points[1:]
                before['ids'].add(index)
                before.update(eps=max(before['eps'], stroke['eps']), clipped=before['clipped'] or d['clipped'])
                continue
            out.append(stroke)
            last[style] = None if vertical else stroke
    return out


def _normal(label):
    return ' '.join(str(label).replace('^', '').split()).casefold()


def _same_label(a, b):
    numbers = _value(str(a))[0], _value(str(b))[0]
    return _normal(a) == _normal(b) or (None not in numbers and numbers[0] == numbers[1])


def _legend(phrases, drawings):
    """Entries {label, styles} from small swatches directly left of a text phrase, and the swatch drawings."""
    entries, used = [], set()
    for phrase in phrases:
        x0, y0, _, y1 = phrase['box']
        if _value(phrase['text'].rstrip('%'))[0] is not None:
            continue
        near = {i for i, d in enumerate(drawings) if 0 <= x0 - d['rect'][2] <= 20
                and d['rect'][2] - d['rect'][0] <= 45 and d['rect'][3] - d['rect'][1] <= y1 - y0 + 2
                and y0 <= (d['rect'][1] + d['rect'][3]) / 2 <= y1}
        styles = {_style(drawings[i]) for i in near}
        if len({color for color, _ in styles}) == 1:
            entries.append(dict(label=phrase['text'], styles=styles))
            used |= near
    return entries, used


def _dash(d):
    """The dash pattern, or '' for a solid stroke, which PyMuPDF reports as '[] 0' or None."""
    dashes = d['dashes'] or ''
    return '' if dashes.startswith('[]') else dashes


def _style(d):
    return (d['fill'], None) if d['fill'] else (d['color'], _dash(d))


def _style_match(a, b):
    return a[0] == b[0] and (None in (a[1], b[1]) or a[1] == b[1])


# --- horizontal lines -----------------------------------------------------------------------------

def _is_flat(stroke, dim):
    values = [p[dim] for p in stroke['points']]
    return max(values) - min(values) <= .75


def _ends(stroke, dim=0):
    values = [p[dim] for p in stroke['points']]
    return min(values), max(values)


def _near(a, b):
    return all(abs(x - y) <= _TOUCH for x, y in zip(a, b))


def _on_tick(y, axes):
    return any(p.lo - .5 <= y <= p.hi + .5 for a in axes for p, _ in a.ticks)


def _at_edge(y, axes):
    """At or beyond the outermost ticks, or at the axis origin."""
    return any(y <= min(p.hi for p, _ in a.ticks) + .5 or y >= max(p.lo for p, _ in a.ticks) - .5
               or abs(y - a.origin) <= a.slack + .5 for a in axes)


def _is_spine(line, same, axes):
    """The axis line at the origin, or a frame edge: its ends meet the outer tall lines of its paint, none between."""
    y, (left, right) = line['points'][0][1], _ends(line)
    if any(abs(y - a.origin) <= a.slack + .5 for a in axes):
        return True
    tall = .9 * min(a.span[1] - a.span[0] for a in axes)
    xs = [s['points'][0][0] for s in same if _is_flat(s, 0) and _ends(s, 1)[1] - _ends(s, 1)[0] >= tall]
    return (_at_edge(y, axes) and bool(xs) and _near((left, right), (min(xs), max(xs)))
            and not any(left + _TOUCH < x < right - _TOUCH for x in xs))


def _evenly_repeated(y, ys):
    """y is in a run of three or more lines at one spacing, and most lines of the set keep that spacing."""
    gaps = [b - a for a, b in zip(ys, ys[1:])]
    return any(ys[i] - .5 <= y <= ys[i + 2] + .5 and abs(gaps[i] - gaps[i + 1]) <= 1
               and 2 * sum(abs(gap - gaps[i]) <= 1 for gap in gaps) > len(gaps) for i in range(len(gaps) - 1))


def _rows(line, lines):
    """The flat lines with the x range of this one."""
    return [s for s in lines if _is_flat(s, 1) and _near(_ends(s), _ends(line))]


def _paint_ys(line, lines, axes):
    """Heights of the lines in the paint and x range of this one, apart from spines and frame edges."""
    same = [s for s in lines if (s['style'], s['half']) == (line['style'], line['half'])]
    return sorted(_unique_coords([s['points'][0][1] for s in _rows(line, same) if not _is_spine(s, same, axes)]))


def _is_grid(line, lines, axes):
    """One of several lines of the same paint and x range that stand on ticks or repeat at an even spacing."""
    y, ys = line['points'][0][1], _paint_ys(line, lines, axes)
    return _on_tick(y, axes) and sum(_on_tick(other, axes) for other in ys) > 1 or _evenly_repeated(y, ys)


def _tick_placements(axis, drawn):
    """Where the ticks may stand: on lines drawn beside them, or moved together from their label centers.

    The labels of an axis share one offset from their ticks, so one shift places them all, up to _TOUCH past the label
    box. A tick line (position error below 1 pt, unlike a label) stays in place."""
    ticks = [(p, float((p.lo + p.hi) / 2)) for p, _ in axis.ticks]
    yield [next((d for d in drawn if p.lo - .5 <= d <= p.hi + .5), mid) for p, mid in ticks]
    reach = [float(p.width) / 2 + _TOUCH if p.width >= 2 else 0 for p, _ in ticks]
    steps = math.ceil(2 * max(reach))
    for shift in (n / 2 for n in range(-steps, steps + 1)):
        yield [mid + max(-r, min(r, shift)) for (_, mid), r in zip(ticks, reach)]


def _is_minor_grid(line, lines, axes):
    """One of several lines of one paint between the ticks that repeat evenly once the ticks of an axis fill the gaps.

    Each axis decides alone: a tick or the origin of the other axis says nothing about the grid of this one. A line on
    a tick of the axis itself is left to _is_grid: evenly spaced ticks would make a grid of any baseline there. Wide
    gaps left over mean that no grid is there."""
    y, drawn = line['points'][0][1], [s['points'][0][1] for s in _rows(line, lines)]

    def even(rows):
        gaps = sorted(b - a for a, b in zip(rows, rows[1:]))
        return _evenly_repeated(y, rows) and gaps[3 * len(gaps) // 4] <= gaps[len(gaps) // 2] + 1

    def filled(axis):
        ys = _paint_ys(line, lines, [axis])
        return len(ys) > 1 and not _on_tick(y, [axis]) and any(
            even(sorted(_unique_coords(ys + ticks))) for ticks in _tick_placements(axis, drawn))
    return any(map(filled, axes))


@lru_cache(maxsize=None)
def _log10_digit(k):
    return _log10_iv(Fraction(k))


def _near_log_minor(line, axis):
    """The strip around the line can show a value k * 10^d, k = 2..9, of a log axis."""
    if axis.scale != 'log':
        return False
    scaled = _through_pairs(_around(line['points'][0][1], line['half'] + _TOUCH), axis.ticks)
    return any((_log10_digit(k) + d).meets(scaled)
               for d in range(math.floor(scaled.lo), math.floor(scaled.hi) + 1) for k in range(2, 10))


def _is_x_spine(line, lines, axis):
    """A line across the whole plot, beyond every tick of the axis, that carries an x tick."""
    y, (left, right) = line['points'][0][1], _ends(line)
    if any(p.lo <= y for p, _ in axis.ticks) and any(p.hi >= y for p, _ in axis.ticks):
        return False
    widest = max(b - a for a, b in (_ends(s) for s in lines if _is_flat(s, 1)))

    def tick(s):
        low, high = _ends(s, 1)
        return (_is_flat(s, 0) and 0 < high - low <= _TICK_LENGTH and left - .5 <= s['points'][0][0] <= right + .5
                and min(abs(low - y), abs(high - y)) <= line['half'] + .5)
    return right - left >= .98 * widest and any(map(tick, lines))


def _on_decade(line, lines, axis):
    """The line stands on 10^d at the origin tick or as the x spine, and on none of the minor values.

    The position error is that of the origin tick itself: a loose label elsewhere on the axis says nothing here."""
    narrow = _around(line['points'][0][1], line['half'] + .5)
    scaled = _through_pairs(narrow, axis.ticks)
    decades = range(math.floor(scaled.lo) - 1, math.floor(scaled.hi) + 1)
    if any(axis.pixel(k * Fraction(10) ** d).meets(narrow) for d in decades for k in range(2, 10)):
        return False
    origin, power = min(axis.ticks, key=lambda tick: tick[1].lo)
    if power.lo == power.hi and power.lo.denominator == 1 and origin.meets(narrow):
        return True
    return math.ceil(scaled.lo) <= scaled.hi and _is_x_spine(line, lines, axis)


def _is_log_minor(line, lines, axes):
    """The line may be a minor grid line of a log axis, which has no even spacing to give it away."""
    return any(_near_log_minor(line, a) and not _on_decade(line, lines, a) for a in axes)


# --- bars -----------------------------------------------------------------------------------------

def _bar_paint(d):
    """A visible fill; plain white without an outline is a mask, not a bar."""
    return bool(d['fill']) and (d['fill'] != (1, 1, 1) or d['color'] is not None)


def _filled_rects(drawings, skip, axes):
    xs = [x for d in drawings for x in (d['rect'][0], d['rect'][2])] + [a.align for a in axes]
    width = max(xs) - min(xs)
    height = min(a.span[1] - a.span[0] for a in axes)
    rects = []
    for d in (d for index, d in enumerate(drawings) if index not in skip and _bar_paint(d)):
        for box in (points[0] for op, points in d['items'] if op == 're'):
            wide, tall = box[2] - box[0], box[3] - box[1]
            background = tall >= .9 * height and wide >= .5 * width
            if wide > 0 and tall > 0 and not background:
                rects.append(dict(box=box, eps=d['eps'], style=(d['fill'], None), seq=d['seqno'], clipped=d['clipped']))
    return rects


def _columns(rects):
    columns = []
    for rect in rects:
        x0, _, x1, _ = rect['box']
        home = next((c for c in columns if max(abs(c[0]['box'][0] - x0), abs(c[0]['box'][2] - x1)) <= _TOUCH), None)
        if home:
            home.append(rect)
        else:
            columns.append([rect])
    return columns


def _drawn_baseline(y, columns, axes, lines):
    """A line drawn inside the plot, other than the tick grid, runs along y under every column of two or more."""
    if len(columns) < 2 or not all(a.span[0] + _TOUCH < y < a.span[1] - _TOUCH for a in axes):
        return False
    left, right = min(c[0]['box'][0] for c in columns), max(c[0]['box'][2] for c in columns)
    return any(_is_flat(s, 1) and abs(s['points'][0][1] - y) <= _TOUCH and _ends(s)[0] <= left + _TOUCH
               and _ends(s)[1] >= right - _TOUCH and not _is_grid(s, lines, axes)
               and not _is_minor_grid(s, lines, axes) for s in lines)


def _dash_gap(ends):
    """The widest gap inside a dashed line. Three or more dashes show their own spacing, if it is small in the row.

    The upper quartile of the gaps sees the long gap of a dash-dot pattern and passes over dashes drawn twice."""
    gaps = sorted(b[0] - a[1] for a, b in zip(ends, ends[1:]))
    usual = gaps[3 * len(gaps) // 4] if len(gaps) > 1 else math.inf
    return max(_TICK_LENGTH, 1.5 * usual) if usual <= .4 * (ends[-1][1] - ends[0][0]) else _TICK_LENGTH


def _dash_runs(flat):
    """One line for each row of short strokes with short or regular gaps: a dashed line that was drawn dash by dash."""
    runs, reach = [], -math.inf
    dashes = sorted((s for s in flat if _ends(s)[1] - _ends(s)[0] <= _TICK_LENGTH), key=lambda s: _ends(s)[0])
    widest = _dash_gap([_ends(s) for s in dashes]) if dashes else 0
    for dash in dashes:
        left, right = _ends(dash)
        if left - reach > widest:   # the tick marks on two sides of a plot are no line
            runs.append([])
            reach = right
        runs[-1].append(dash)
        reach = max(reach, right)
    lines = []
    for run in runs:
        xs, ys = ([p[dim] for s in run for p in s['points']] for dim in (0, 1))
        y = (min(ys) + max(ys)) / 2
        lines.append(dict(points=[(min(xs), y), (max(xs), y)], half=max(s['half'] for s in run)))
    return lines


def _lines_under(y, columns, lines):
    """Lines along y, longer than a tick mark, that pass under one of the columns."""
    flat = [s for s in lines if _is_flat(s, 1) and abs(s['points'][0][1] - y) <= _TOUCH]
    return [s for s in flat + _dash_runs(flat) for left, right in [_ends(s)] if right - left > _TICK_LENGTH
            and any(left < c[0]['box'][2] and right > c[0]['box'][0] for c in columns)]


def _baseline(columns, axes, lines):
    """The edge most columns share, top or bottom; ties go to the axis origin. None unless the axis allows it.

    A shared edge between two inner ticks, without a drawn baseline, belongs to floating boxes (box plots, ranges)."""
    def reach(y):
        return min(max(0, abs(y - a.origin) - a.slack) for a in axes)

    def allowed(y):
        """At an axis origin, beyond the ticks on the side of that origin, or on a drawn baseline."""
        base = (reach(y) <= _TOUCH or any(not a.span[0] <= y <= a.span[1]
                                          and abs(y - a.origin) <= abs(y - sum(a.span) + a.origin) for a in axes)
                or _drawn_baseline(y, sharing(y), axes, lines))
        return base and not any(_is_log_minor(s, lines, axes) for s in _lines_under(y, sharing(y), lines))

    def sharing(y):
        return [c for c in columns if any(abs(e - y) <= _TOUCH for r in c for e in (r['box'][1], r['box'][3]))]
    edges = {y for c in columns for r in c for y in (r['box'][1], r['box'][3])}
    best = max(edges, key=lambda y: (len(sharing(y)), allowed(y), -reach(y), -abs(y - axes[0].origin)), default=None)
    return best if best is not None and allowed(best) else None


def _stack(column, base, sign):
    """Bars of one column on one side of the baseline, ordered from the baseline outward."""
    outward = []
    for rect in column:
        near, far = (rect['box'][3], rect['box'][1]) if sign < 0 else (rect['box'][1], rect['box'][3])
        if sign * (near - base) >= -_TOUCH and sign * (far - base) > 0:
            outward.append(dict(rect, near=near, far=far))
    outward.sort(key=lambda r: sign * r['far'])
    chain, layered, cursor = [], [], base
    for rect in outward:
        if abs(rect['near'] - cursor) <= _TOUCH:
            chain.append(rect)
            cursor = rect['far']
        elif abs(rect['near'] - base) <= _TOUCH:
            layered.append(rect)
    return [dict(r, stacked=len(chain) > 1) for r in chain] + [dict(r, stacked=False) for r in layered]


def _bars(rects, axes, covers, lines):
    columns = _columns(rects)
    base = _baseline(columns, axes, lines) if axes else None
    if base is None:
        return []
    bars = []
    for column, sign in itertools.product(columns, (-1, 1)):
        for bar in _stack(column, base, sign):
            x0, _, x1, _ = bar['box']
            edge = [(x0, bar['far']), (x1, bar['far'])]
            hidden = _hidden(edge, bar['seq'], covers, whole_edge=True)
            bars.append(dict(bar, kind='bar', x=(x0, x1), base=base, sign=sign, occluded=bar['clipped'] or hidden))
    return bars


def _distance(high, low):
    """high - low for two values whose order is known, so never negative."""
    gap = high - low
    return QInterval(max(Fraction(0), gap.lo), max(Fraction(0), gap.hi))


def _bar_values(bar, axis, whiskers):
    far, near, base = (axis.value(_around(bar[k], bar['eps'])) for k in ('far', 'near', 'base'))
    grows = axis.rising == (bar['sign'] > 0)
    center = (sum(bar['x']) / 2,) * 2
    return dict(cumVal=far, segment=_distance(far, near) if grows else _distance(near, far),
                netFromBaseline=_distance(far, base) if grows else _distance(base, far),
                **_error_values(axis, whiskers, center, (bar['far'], bar['far']), far))


# --- error bars -----------------------------------------------------------------------------------

def _whiskers(strokes, axes, covers):
    """Free vertical strokes. Grid lines, axis ticks and stems reach the axis origin or span the plot."""
    out = []
    for s in strokes:
        if len(s['points']) != 2 or abs(s['points'][0][0] - s['points'][1][0]) > .1:
            continue
        top, bottom = sorted(p[1] for p in s['points'])
        grid = any(bottom - top >= .9 * (a.span[1] - a.span[0])
                   or min(abs(top - a.origin), abs(bottom - a.origin)) <= a.slack + 1 for a in axes)
        if bottom - top >= _TOUCH and not grid:
            x = s['points'][0][0]   # only the ends are measured; a marker may sit on the middle
            hidden = any(_hidden([(x, y - .1), (x, y + .1)], s['seq'], covers) for y in (top, bottom))
            out.append(dict(x=x, top=top, bottom=bottom, eps=s['eps'], occluded=s['clipped'] or hidden))
    return out


def _whisker_at(whiskers, x, y):
    """The merged whisker through x at height y, or None when there is none or several side by side."""
    here = [w for w in whiskers if x[0] - _TOUCH <= w['x'] <= x[1] + _TOUCH
            and w['top'] <= y[0] + _TOUCH and w['bottom'] >= y[1] - _TOUCH]
    if not here or max(w['x'] for w in here) - min(w['x'] for w in here) > _TOUCH:
        return None
    return dict(top=min(w['top'] for w in here), bottom=max(w['bottom'] for w in here),
                eps=max(w['eps'] for w in here), occluded=any(w['occluded'] for w in here))


def _error_values(axis, whiskers, x, y, center):
    """upperErr and lowerErr by axis value, for the whisker through x at height y; an undrawn side is None."""
    whisker = _whisker_at(whiskers, x, y)
    if whisker is None:
        return dict(upperErr=None, lowerErr=None, errorOccluded=False)
    above, below = (axis.value(_around(whisker[end], whisker['eps'])) if drawn >= _TOUCH else None
                    for end, drawn in (('top', y[0] - whisker['top']), ('bottom', whisker['bottom'] - y[1])))
    high, low = (below, above) if axis.rising else (above, below)
    return dict(upperErr=high and _distance(high, center), lowerErr=low and _distance(center, low),
                errorOccluded=whisker['occluded'])


# --- curves and points ----------------------------------------------------------------------------

def _points(drawings, skip, covers):
    """Round markers; other marker shapes do not put the datum at the center of their box."""
    out = []
    for index, d in enumerate(drawings):
        x0, y0, x1, y1 = d['rect']
        round_shape = len(d['items']) >= 4 and all(op == 'c' for op, _ in d['items'])
        if index in skip or not d['fill'] or not round_shape or abs((x1 - x0) - (y1 - y0)) > .2 or x1 - x0 > 12:
            continue
        cx, cy = (x0 + x1) / 2, (y0 + y1) / 2
        out.append(dict(kind='point', style=(d['fill'], None), x=(cx, cx), y=cy, eps=d['eps'], seq=d['seqno'],
                        occluded=d['clipped']
                        or _hidden([(cx - .1, cy), (cx + .1, cy)], d['seqno'], covers)))
    return out


def _corners(points):
    """The polyline without the vertices inside its horizontal and vertical runs."""
    out = points[:1]
    for b, c in zip(points[1:], points[2:]):
        if not any(abs(out[-1][dim] - b[dim]) <= .1 and abs(b[dim] - c[dim]) <= .1 for dim in (0, 1)):
            out.append(b)
    return out + points[-1:]


def _is_curve(stroke, skip, width):
    xs = [p[0] for p in stroke['points']]
    if stroke['ids'] & skip or max(xs) - min(xs) < max(10, .15 * width):
        return False
    # A straight horizontal line, an L of two axes and a frame carry no data shape, however many segments draw them.
    corners = _corners(stroke['points'])
    columns, rows = (len(_unique_coords([p[dim] for p in corners])) for dim in (0, 1))
    return rows > 1 and (columns > 2 or rows > 2 or len(corners) == 2)


def _flat_series(lines, legend, axes, width):
    """Horizontal lines in a legend stroke style inside the plot; axis spines and tick grid lines are not series.

    A line on a tick may be a grid line when it is solid, in the paint of the axes or in that of a vertical line
    across the plot, or a minor grid line of a log axis: it can hide other curves but decides no claim."""
    styles = {style for entry in legend for style in entry['styles']}
    flat = [s for s in lines if _is_flat(s, 1)] if axes else []
    lengths = [right - left for left, right in map(_ends, flat)]
    tall = .9 * min((a.span[1] - a.span[0] for a in axes), default=0)
    grid_styles = {s['style'] for s in flat if _at_edge(s['points'][0][1], axes)} | {
        s['style'] for s in lines if _is_flat(s, 0) and _ends(s, 1)[1] - _ends(s, 1)[0] >= tall}

    def named(style):
        return any(color == style[0] and (dash is None or bool(dash) == bool(style[1])) for color, dash in styles)

    def lone_grid(stroke, length):
        """A dashed line across the plot on a tick, in a dash pattern that the legend does not show."""
        return (stroke['style'][1] and stroke['style'] not in styles and length >= .98 * max(lengths)
                and _on_tick(stroke['points'][0][1], axes))

    def unclear(stroke, length):
        on_tick = _on_tick(stroke['points'][0][1], axes) and (not stroke['style'][1] or stroke['style'] in grid_styles)
        return on_tick or length >= .98 * max(lengths) and any(_near_log_minor(stroke, a) for a in axes)
    return [dict(s, unclear=unclear(s, length))
            for s, length in zip(flat, lengths) if length >= max(10, .15 * width) and named(s['style'])
            and not _at_edge(s['points'][0][1], axes) and not lone_grid(s, length) and not _is_grid(s, lines, axes)]


def _own_markers(style, pieces, points):
    """Paint orders of the round markers of this style that sit on a vertex of the curve."""
    vertices = [p for s in pieces for p in s['points']]
    return {m['seq'] for m in points if _style_match(m['style'], style)
            and any(_dist((m['x'][0], m['y']), p) <= .5 for p in vertices)}


def _curve(style, pieces, covers, points):
    """One series from all strokes of a style; strokes over the same x range could be two series."""
    spans = sorted((min(p[0] for p in s['points']), max(p[0] for p in s['points'])) for s in pieces)
    own = _own_markers(style, pieces, points)
    return dict(kind='curve', style=style, pieces=[s['points'] for s in pieces],
                x=(spans[0][0], max(b for _, b in spans)),
                eps=max(s['eps'] for s in pieces), half=max(s['half'] for s in pieces),
                ambiguous=any(s.get('unclear') for s in pieces)
                or any(b[0] < a[1] - .5 for a, b in zip(spans, spans[1:])),
                occluded=any(s['clipped'] or _hidden(s['points'], s['seq'], covers, own=own) for s in pieces))


def _curves(series, covers, points):
    groups = {}
    for stroke in series:
        groups.setdefault(stroke['style'], []).append(stroke)
    curves = [_curve(style, pieces, covers, points) for style, pieces in groups.items()]
    for a, b in itertools.combinations(curves, 2):
        if _curves_touch(a, b):
            a['occluded'] = b['occluded'] = True
    return curves


def _segments(curve):
    return sorted(tuple(sorted(pair)) for piece in curve['pieces'] for pair in zip(piece, piece[1:]))


def _curves_touch(a, b):
    """The painted strokes meet: a crossing, a shared vertex or an overlap."""
    reach, others = a['half'] + b['half'], _segments(b)
    starts = [s[0][0] for s in others]
    longest = max(s[1][0] - s[0][0] for s in others)
    for p, q in _segments(a):
        for index in range(bisect_left(starts, p[0] - reach - longest), len(others)):
            r, s = others[index]
            if r[0] > q[0] + reach:
                break
            if _segment_gap(p, q, r, s) <= reach:
                return True
    return False


def _segment_gap(p, q, r, s):
    def turn(a, b, c):
        return (b[0] - a[0]) * (c[1] - a[1]) - (b[1] - a[1]) * (c[0] - a[0])
    if turn(p, q, r) * turn(p, q, s) < 0 and turn(r, s, p) * turn(r, s, q) < 0:
        return 0.0
    return min(_point_gap(p, r, s), _point_gap(q, r, s), _point_gap(r, p, q), _point_gap(s, p, q))


def _point_gap(p, a, b):
    dx, dy = b[0] - a[0], b[1] - a[1]
    length = dx * dx + dy * dy
    t = min(1, max(0, ((p[0] - a[0]) * dx + (p[1] - a[1]) * dy) / length)) if length else 0
    return math.hypot(p[0] - a[0] - t * dx, p[1] - a[1] - t * dy)


def _curve_heights(curve, window):
    """Lowest and highest page y drawn inside the x window, which must hold a source vertex."""
    vertices = [p for piece in curve['pieces'] for p in piece]
    if not any(window.lo <= p[0] <= window.hi for p in vertices):
        raise _Refusal('x_between_points')
    heights = []
    for (x0, y0), (x1, y1) in _segments(curve):
        if x1 < window.lo or x0 > window.hi:
            continue
        x0, y0, x1, y1 = map(Fraction, (x0, y0, x1, y1))
        if x0 == x1:
            heights += [y0, y1]
        else:
            heights += [y0 + (y1 - y0) * (x - x0) / (x1 - x0) for x in (max(x0, window.lo), min(x1, window.hi))]
    if not heights:
        raise _Refusal('x_outside_curve')
    return min(heights), max(heights)


# --- panels ---------------------------------------------------------------------------------------

def _category_row(phrases, left, right, top, bottom):
    """(x center, text) of the nearest text row below the plot, or else above it."""
    centers = [((p['box'][0] + p['box'][2]) / 2, (p['box'][1] + p['box'][3]) / 2, p['text']) for p in phrases]
    inside = [c for c in centers if left <= c[0] <= right]
    row = ([(y - bottom, x, text) for x, y, text in inside if 0 < y - bottom <= 40]
           or [(top - y, x, text) for x, y, text in inside if 0 < top - y <= 40])
    return [(x, text) for gap, x, text in row if gap <= min(row)[0] + 3]


def _nameable(mark, text):
    """A number under a point is an x position, not a name: a point at 8 is not the category 10."""
    return mark['kind'] == 'bar' or _value(text)[0] is None


def _label_marks(marks, phrases, axis):
    """Give each bar and point its nearest category when that text stands within the marks it names."""
    marks = [m for m in marks if m['kind'] != 'curve']
    if not marks:
        return
    ys = [y for m in marks if m['kind'] == 'bar' for y in (m['near'], m['far'])] + list(axis.span)
    row = _category_row(phrases, min(m['x'][0] for m in marks) - 5, max(m['x'][1] for m in marks) + 5, min(ys), max(ys))
    groups = {}
    for mark in marks if row else ():
        center = sum(mark['x']) / 2
        groups.setdefault(min(row, key=lambda c: abs(c[0] - center)), []).append(mark)
    for (x, text), group in groups.items():
        if min(m['x'][0] for m in group) - 3 <= x <= max(m['x'][1] for m in group) + 3:
            for mark in filter(lambda m: _nameable(m, text), group):
                mark['label'] = text


def _sides(axes, marks):
    """Name each axis by the side of the data it stands on; labels between marks mean several plots."""
    centers = [sum(m['x']) / 2 for m in marks]
    sides = {}
    for axis in axes:
        side = 'left' if axis.align < min(centers) else 'right' if axis.align > max(centers) else None
        if side is None or side in sides:
            raise _Refusal('multiple_panels')
        sides[side] = axis
    return sides


def _x_fit(words, axis, width):
    rows = [f for f in _axis_fits(words, 0, width) if not axis.span[0] < f['usedTicks'][0]['align'] < axis.span[1]]
    return min(rows, key=lambda f: min(abs(f['usedTicks'][0]['align'] - y) for y in axis.span), default=None)


def _x_axis(fit, words, segments):
    try:
        return fit and _build_axis(fit, segments, words, 0)
    except _Refusal:
        return None


def _has_multiplier(words, fits, padded):
    """A line of text around the axes, other than ticks and captions, scales the printed tick values.

    A title can stand further out than the labels that calibrate the axis, so the search reaches 44 pt from the ticks."""
    ticks = {(t['word']['box'], t['word']['text']) for f in fits for t in f['usedTicks']}
    left, top, right, bottom = zip(*(box for box, _ in ticks))
    area = padded | pymupdf.Rect(min(left) - 44, min(top) - 44, max(right) + 44, max(bottom) + 44)
    near = {w['line'] for w in _words_in(words, area)}
    lines = {}
    for word in words:
        if word['line'] in near and (word['box'], word['text']) not in ticks:
            lines.setdefault(word['line'], []).append(word['text'])
    texts = [text for text in map(' '.join, lines.values()) if not _CAPTION.match(text)]
    return any(rule.search(text) for rule in _MULTIPLIERS for text in texts)


def _measure(page, area):
    padded = (area + (-32, -32, 32, 32)) & page.rect
    page_words, drawings = _page_words(page), _drawings(page, area)
    words = _words_in(page_words, padded)
    if not drawings:
        raise _Refusal('no_native_vector_geometry')
    phrases, covers, strokes = _phrases(words), _covers(drawings, page), _strokes(drawings)
    legend, swatches = _legend(phrases, drawings)
    segments = [(p[0], p[1], 2 * d['eps']) for d in drawings for op, p in d['items'] if op == 'l']
    fits = _axis_fits(words, 1, padded.height)
    axes = [_build_axis(f, segments, words, 1) for f in fits]
    lines = [s for s in strokes if not s['ids'] & swatches]
    bars = _bars(_filled_rects(drawings, swatches, axes), axes, covers, lines) if axes else []
    points = _points(drawings, swatches, covers)
    series = [s for s in strokes if _is_curve(s, swatches, area.width)]
    series += _flat_series(lines, legend, axes, area.width)
    marks = bars + _curves(series, covers, points) + points
    if not marks:
        raise _Refusal('no_native_vector_geometry')
    if not axes:
        raise _Refusal('axis_unavailable')
    x_fit = _x_fit(words, axes[0], padded.width)
    if _has_multiplier(page_words, fits + [x_fit] * bool(x_fit), padded):
        raise _Refusal('axis_multiplier')
    sides, whiskers = _sides(axes, marks), _whiskers(strokes, axes, covers)
    _label_marks(marks, phrases, axes[0])
    for bar in bars:
        bar['values'] = {side: _bar_values(bar, axis, whiskers) for side, axis in sides.items()}
    return dict(leftAxis=sides.get('left'), rightAxis=sides.get('right'), dualAxis=len(sides) == 2, marks=marks,
                xAxis=_x_axis(x_fit, words, segments), legend=legend, whiskers=whiskers)


# --- captions: panel letters and what the error bars show ------------------------------------------

_AND = r'\s*(?:,(?:\s*and\b)?|and|&|[-–])\s*(?:\d{1,3})?'
_LETTERS = rf'[A-Za-z]\b(?:{_AND}\(?[A-Za-z]\b\)?|\){_AND}\([A-Za-z]\b\)?)*'
_PANEL_REF = re.compile(rf'(?:\b(?:Figures?|Figs?\.?)|그림)\s*(\d{{1,3}})(?:\s*\()?({_LETTERS})', re.I)
# (a) ..., ( A ), [A], (panel A), explicit "Panel A ...", or any standalone letter + panel delimiter (:, ), ,, ., -, –, —)
_PANEL_MARK = re.compile(
    rf'\(\s*(?:(?i:panels?\s+))?({_LETTERS})\s*\)'
    rf'|\[\s*(?:(?i:panels?\s+))?({_LETTERS})\s*\]'
    rf'|(?<!\w)(?:(?i:\bpanels?\s+))?({_LETTERS})\s*[,;:.)–—-]'
    rf'|(?i:\bpanels?\s+)({_LETTERS})(?!\w)')
_SENTENCE_START = re.compile(r'(?:^|[;:|]|(?<!\bcf)(?<!\bvs)(?<!\be\.g)(?<!\bi\.e)(?<!\bref)(?<!\betc)\.)\s*\Z', re.I)
# What stands before a definite panel mark: a sentence boundary (any whitespace after), optionally followed by Fig. N / Panel on the same line.
_MARK_CUE = re.compile(
    r'(?:^|[;:|]|(?<!\bcf)(?<!\bvs)(?<!\be\.g)(?<!\bi\.e)(?<!\bref)(?<!\betc)\.)\s*'
    r'(?:(?:\b(?:figs?|figures?)\.?\s*\d+|\bpanels?)[^\S\n\r\u2028\u2029]*)?\Z', re.I)
_LINE_BREAK = re.compile(r'[\n\r\u2028\u2029][^\S\n\r\u2028\u2029]*\Z')
# Trailing/mid-sentence panel references ("SD in (A)", "SD in panel A") cannot be safely forward-split.
_TRAILING_MARK = re.compile(rf'\b(?:for|in|of|see)\s+(?:(?:panels?\s+)?\({_LETTERS}\)|panels?\s+{_LETTERS}(?!\w))', re.I)
_LEVEL = re.compile(
    r'(?P<level>\d{2}(?:\.\d+)?)\s*%?\s*(?:CIs?\b|CrIs?\b|(?i:confidence|credible)\s+(?i:intervals?|limits?))'
    r'|(?:\b(?:CIs?|CrIs?)\b|(?i:\b(?:confidence|credible)\s+(?:intervals?|limits?)))'
    r'(?:\s*[(,:]?\s*(?P<after>\d{2}(?:\.\d+)?)\s*%)?')
_SPREAD = re.compile(
    r'(?:(?P<value>\d\s*(?:%|(?!mean|median)[A-Za-zµ/]{1,6})?\s*\(?)?(?:±|\+/[-−])\s*)?'
    r'(?:(?P<times>(?<![\d.])\d+(?:\.\d+)?|\b(?i:one|two|three|twice|double))\s*(?P<unit>%)?\s*(?:[×x*]|times)?\s*(?:the\s+)?)?'
    r'(?<![A-Za-z])(?P<kind>SDs?|SEMs?|SEs?|[sS]\.\s?[dD]\.|[sS]\.\s?[eE]\.(?:\s?[mM]\.)?|(?i:standard\s+(?:deviation|error)s?))(?!\w)')
_ASYMMETRIC = re.compile(r'\bIQRs?\b|\b(?i:interquartile|quartiles?|min(?:imum)?\s*(?:[-–/]|to|and)\s*max(?:imum)?)\b'
                         r'|(?i:\b(?:error\s+bars?|whiskers?|mean|median)\b[^.;]*\brange\b)')
_TIMES = dict(one=1, two=2, three=3, twice=2, double=2)


def _spread_code(match):
    """SD:k or SE:k. In 50 +- 5 SD the 5 is a measured error, not a multiple."""
    kind = 'SE' if re.match(r's\W*e|standard\s+e', match['kind'], re.I) else 'SD'
    times = match['times']
    if times is None or match['value'] or match['unit']:
        return f'{kind}:1'
    return f'{kind}:{float(_TIMES.get(times.lower(), times)):g}'


def _error_codes(text):
    codes = {f"CI:{m['level'] or m['after'] or 'unspecified'}" for m in _LEVEL.finditer(text)}
    codes |= {_spread_code(m) for m in _SPREAD.finditer(_LEVEL.sub(' ', text))}
    return codes | ({'INTERVAL_NON_SYMMETRIC'} if _ASYMMETRIC.search(text) else set())


def _letters(text):
    """A, B and C from "A, B", "a and b" or "A-C"."""
    found, last, spread = set(), None, False
    for part in re.findall(r'(?<![A-Za-z])[A-Za-z](?![A-Za-z])|[-–]', text):
        if part in '-–':
            spread = True
            continue
        letter = part.upper()
        found |= {chr(c) for c in range(ord(last), ord(letter))} if spread and last else set()
        found.add(letter)
        last, spread = letter, False
    return found


_DOTTED_ABBREV = re.compile(
    r'(?:\b(?:s\.d|s\.e(?:\.m)?|S\.D|S\.E(?:\.M)?|e\.g|i\.e|a\.m|p\.m)\.'
    r'|(?:±|\+/[-−])\s*s\.\s?(?:d|e(?:\.\s?m)?)\.)\s*\Z')
_DOTTED_ABBREV_START = re.compile(r'(?:s\.d|s\.e(?:\.m)?|S\.D|S\.E(?:\.M)?|e\.g|i\.e|a\.m|p\.m)\.')
_SPACED_STAT_START = re.compile(r's\.\s?(?:d|e(?:\.\s?m)?)\.')


def _is_abbrev(caption, mark):
    """Non-panel dotted abbreviations (s.d., s.e.m., e.g., i.e., a.m., p.m.) and unit fractions inside '(m/s)'."""
    if not mark[3] or re.search(r'\bpanels?\s', mark[0], re.I):
        return False
    if mark[0].endswith(')') and re.search(r'\([^()]*[/⁄∕·⋅∙•*×]\s*\Z', caption[:mark.start(3)]):
        return True
    if not mark[0].rstrip().endswith('.'):
        return False
    if _DOTTED_ABBREV.search(caption, 0, mark.end()) or _DOTTED_ABBREV_START.match(caption, mark.start(3)):
        return True
    return bool(re.search(r'(?:±|\+/[-−])\s*\Z', caption[:mark.start(3)]) and _SPACED_STAT_START.match(caption, mark.start(3)))


def _is_cued(caption, mark):
    """Definite sentence/panel cue: not mid-sentence, bare newline, cf./vs./e.g., bare 'X.', or tight 'X-word'."""
    if mark[3] and not re.search(r'\bpanels?\s', mark[0], re.I):
        if mark[0].rstrip().endswith('.'):
            return False
        if mark[0].endswith('-') and not re.match(r'\s', caption[mark.end():]):
            return False
    pos = mark.start(3) if mark[3] else mark.start()
    return bool(_MARK_CUE.search(caption, 0, pos))


def _is_line_mark(caption, mark):
    pos = mark.start(3) if mark[3] else mark.start()
    return bool(_LINE_BREAK.search(caption, 0, pos))


def _mark_text(mark):
    return next(g for g in mark.groups() if g)


def _mark_letters(mark):
    return _letters(_mark_text(mark))


_BARE_VERB_COMMON = (
    r'represents?|depicts?|illustrates?|summari[sz]es?|compares?|contains?|gives?|indicates?|demonstrates?'
    r'|denotes?|reflects?|corresponds?|is|are|was|were|has|have')
_BARE_PANEL_VERB = re.compile(
    rf'(?<!\w)(?:([A-Za-z])\s+(?:shows|displays|plots|presents|reports|{_BARE_VERB_COMMON})'
    rf'|([B-Zb-z])\s+(?:show|display|plot|present|report)'
    rf'|\b(?:in|for|of|from|with|to)\s+([A-Za-z])\s+(?:show|display|plot|present|report)(?!\s+of\b)'
    rf'|([A-Za-z])\s+(?:(?:error\s+)?bars|whiskers))\b', re.I)
_BARE_PANEL_PREP = re.compile(
    r'(?i:\b(?:in|for|of|from|with|to|than|like|as|versus|vs\.?)\s+)([A-Za-z])(?!\w|\s*[=<>≤≥])')
_ARTICLE_IDIOM = re.compile(
    r'[Aa]\s+(?:total|number|sample|subset|set|series|group|cohort|pair|range|fraction|majority|minimum|maximum'
    r'|population|pool|batch|report|study|trial|experiment|plot|summary|comparison)\s+of\b', re.I)
_FIG_LEAD = re.compile(r'^\s*(?:(?:Figures?|Figs?\.?|그림)\s*S?\d+[.:]?\s*)?\Z', re.I)
_SHOWS_NOT_OBJ = frozenset({
    'in', 'of', 'from', 'for', 'on', 'at', 'by', 'to', 'with', 'and', 'or',
    'are', 'were', 'have', 'show', 'compare', 'use', 'include', 'describe', 'focus'})
_A_FIG_NOUN = (
    r'(?:(?:bar|box|scatter|line|violin|forest|dot|strip|pie|flow|funnel|volcano|kaplan[-‐‑]meier)\s*[-‐‑]?\s*)?'
    r'(?:chart|plot|graph|diagram|histogram|curve|heatmap|map|distribution|profile|schematic|panel|figure)')
_A_STUDY_NOUN = r'(?:experiment|study|trial|assay|cohort|model|summary|comparison|overview)'
_A_SING_VERB = (
    r'(?:is|was|has|depicts|illustrates|represents|summarizes|summarises|compares|contains|gives'
    r'|indicates|demonstrates|denotes|reflects|corresponds|varies|differs|reaches|remains|includes|excludes)')
_A_FIG_PART = r'(?:showing|displaying|presenting|depicting|illustrating|representing|summarizing|summarising|comparing)'
_A_ADJ = (
    r'(?!data\b|media\b|criteria\b|mice\b|spectra\b|indices\b|analyses\b)'
    r'(?![a-z-]*[^suia]s\b)[a-z]+(?:[-‐‑][a-z]+)*')
_A_CONSONANT = r'(?=(?:[bcdfghjklmnpqrstvwxyz]|u(?:nit|nif|niq|ser|til|sag|nivers)))'
_A_ALLOW_FIG = re.compile(
    rf'A\s+{_A_CONSONANT}(?:{_A_ADJ}\s+){{0,2}}{_A_FIG_NOUN}'
    r'(?:\s+with\s+(?:error\s+bars|whiskers|SD|SE|SEM|CI))?'
    rf'(?P<cont>\s*[,(]|\s+(?:of|{_A_SING_VERB}|shows|{_A_FIG_PART})\b)')
_A_ALLOW_STUDY = re.compile(
    rf'A\s+{_A_CONSONANT}(?:{_A_ADJ}\s+){{0,2}}{_A_STUDY_NOUN}(?P<cont>\s*[,(]|\s+(?:of|{_A_SING_VERB}|shows)\b)')
_A_INF_VERB = re.compile(r'\b(?:to|can|could|may|might|must|shall|should|will|would)\s+[a-z]+\b', re.I)
_A_PLURAL_PRED = re.compile(r'\b(?:are|were|have|do|show|differ|vary|remain|occur|exceed|depend)\b', re.I)
_A_SUBORD = re.compile(r'\b(?:that|which|who|where|when|while|whereas|if|because|although|though)\b|[,;:()\[\]±=.!?]', re.I)


def _is_non_article_a(caption, pos):
    """True unless sentence-head 'A' explicitly opens a singular figure/study caption (fail-closed)."""
    m = _A_ALLOW_FIG.match(caption, pos) or _A_ALLOW_STUDY.match(caption, pos)
    if not m:
        return True
    cont = m['cont'].strip()
    if cont in (',', '(') or re.fullmatch(_A_SING_VERB, cont):
        return False
    tail = caption[m.end():]
    if cont == 'shows':
        nxt = re.match(r'\s+(\S+)', tail)
        return not nxt or nxt[1].rstrip(',.;:()[]').lower() in _SHOWS_NOT_OBJ
    cut = _A_SUBORD.search(tail)
    span = _A_INF_VERB.sub('', tail[:cut.start()] if cut else tail)
    return bool(_A_PLURAL_PRED.search(span))
_LOWER_A_NON_ARTICLE = re.compile(
    r'a(?:\s*(?:[,;:!?)\]]|\.(?!\w)|\Z)|\s+(?:only|alone|and|or|but|while|whereas|versus|vs\.?|to|for|of|in|on|at|by|from|with'
    r'|[A-Z]|(?:error\s+)?bars|whiskers)\b)')
_LOWER_SI_OR_VAR = frozenset('smghlnktpxyz')
_STAT_UPPER = frozenset('NPFRTZUWHQ')
_GROUP_BEFORE = re.compile(
    r'\b(?:groups?|arms?|cohorts?|classes?|types?|strains?|models?|methods?|conditions?|treatments?|drugs?|variants?|clusters?|categories?|series)\s+\Z',
    re.I)
_STAT_NUM = r'(?P<num>[-‐‑−–+]?\s*(?:\d+(?:,\d{3})*(?:\.\d+)?|\.\d+))(?![\d%]|\.\d|,\d)'
_STAT_REL = re.compile(rf'\s*[=<>≤≥]\s*{_STAT_NUM}', re.I)
_STAT_APPROX = re.compile(rf'\s*[=<>≤≥≈~∼≃≅≊]\s*{_STAT_NUM}', re.I)
_STAT_TAIL_OK = re.compile(
    r'\s*(?:[;:\])]|\.(?!\d)|\Z'
    r'|\b(?:and|or|for|per|in|of|at|on|from|with|while|whereas|where|when|if|as|by|to|each|total'
    r'|subjects?|patients?|samples?|runs?|trials?|replicates?|groups?|mice|cells|animals?|observations?|measurements?|pairs?|points?)\b)',
    re.I)
_ABBR_BEFORE_DOT = re.compile(
    r'\b(?:approx|ca|vs|cf|std|avg|est|min|max|figs?|tabs?|eqs?|refs?|secs?|e\.g|i\.e|s\.d|s\.e|s\.e\.m)\Z', re.I)
_SENTENCE_BREAK = re.compile(r'[;]|\.(?=\s*(?:(?!(?:SDs?|SEMs?|SEs?|CIs?|CrIs?|IQRs?)(?!\w))[A-Z]|\Z))')
_DIRECT_ERR_NUM = re.compile(
    r'(?:±|\+/[-−])\s*(?:[≈~∼≃≅≊]\s*)?(?:\d|\.\d)'
    r'|\b(?:SDs?|SEMs?|SEs?|s\.\s?d\.|s\.\s?e\.(?:\s?m\.)?|standard\s+(?:deviation|error)s?|IQRs?)(?!\w)'
    r'\s*(?:[=<>≤≥≦≧:≈~∼≃≅≊]|\bof\b|\bequals?\b)\s*(?:[≈~∼≃≅≊(\[]\s*)*[-‐‑−–+]?(?:\d|\.\d)', re.I)
_NON_ERR_NUM = re.compile(
    r'\b(?:\d+(?:\.\d+)?|\.\d+)\s*%\s*(?=(?:CIs?|CrIs?|confidence|credible)\b)'
    r'|\b[nN]\s*=\s*\d+(?:,\d{3})*'
    r'|\b(?:for|across|in|per|during|after|before|at|on)\s+(?:'
    r'(?:day|week|month|year|hour|minute|second|epoch|step|time|dose|trial|run|experiment|group|panel|batch|cohort|session)s?\s*\d+(?:\.\d+)?'
    r'|[tx]\s*=\s*\d+(?:\.\d+)?'
    r'|\d+(?:\.\d+)?\s+(?:days?|weeks?|months?|years?|hours?|minutes?|seconds?'
    r'|replicates?|samples?|groups?|trials?|runs?|experiments?|mice|animals?|patients?|subjects?'
    r'|cells|independent|biological|technical|repeats?|measurements?|observations?))\b'
    r'|\bfrom\s+\d+(?:\.\d+)?\s+(?:independent\s+)?(?:experiments?|replicates?|runs?|trials?|batches?)(?!\s+to\b)\b'
    r'|\b(?:Figs?|Tables?|Panels?|Eqs?)\.?\s*S?\d+\b', re.I)
_PREP_BEFORE = re.compile(r'\b(?:in|for|of|from|with|to|than|like|as|versus|vs\.?|see)\s+\Z', re.I)
_LOWER_PANEL_FOLLOW = re.compile(
    r'[a-z]\s+(?:only|alone|and\s+[a-z]\b|or\s+[a-z]\b|versus|vs\.?|(?:error\s+)?bars|whiskers)\b', re.I)
_INLINE_COMMA_PRE = re.compile(r'(?:[,;:]|\band|\bwhereas|\bwhile|[–—])\s*\Z', re.I)


def _exact_chars(text):
    return set(re.findall(r'(?<![A-Za-z])[A-Za-z](?![A-Za-z])', text))


def _is_hyphen_word(caption, mark):
    return bool(mark[3] and mark[0].endswith('-') and re.match(r'[A-Za-z]-[a-z]', caption[mark.start(3):]))


def _is_sentence_mark(caption, mark):
    return bool(mark[3] and not _is_hyphen_word(caption, mark)
                and (_SENTENCE_START.search(caption, 0, mark.start(3)) or _is_line_mark(caption, mark)))


def _is_inline_mark(caption, mark):
    """Explicit inline panel marker ('Growth, B: ...', 'Growth, b, ...'), excluding 'in s,' / 'group A.'."""
    if mark[2]:
        return True
    if not mark[3] or _is_hyphen_word(caption, mark):
        return False
    sep = mark[0][-1]
    if sep in ':;)–—' or (sep == '-' and re.match(r'\s', caption[mark.end():])):
        return True
    return bool(sep == ',' and _INLINE_COMMA_PRE.search(caption, 0, mark.start(3)))


def _is_prep_mark(caption, mark, known_letters, has_lower_panel):
    pos = mark.start(3) if mark[3] else mark.start()
    if not _PREP_BEFORE.search(caption, 0, pos):
        return False
    if not mark[3]:
        return True
    text = mark[3].strip()
    return len(text) != 1 or _is_prep_panel(caption, mark.start(3), text, known_letters, has_lower_panel)


def _has_explicit_panel(caption, found, known_letters, has_lower_panel):
    return any(_is_sentence_mark(caption, m) or _is_inline_mark(caption, m)
               or _is_prep_mark(caption, m, known_letters, has_lower_panel)
               or re.search(r'\bpanels?\s', m[0], re.I) or len(_mark_letters(m)) >= 2 for m in found)


def _covered(pos, spans):
    return any(a <= pos < b for a, b in spans)


def _balanced_paren(text):
    """Split leading '(...)' with balanced nested parentheses from its trailing text."""
    depth = 0
    for idx, ch in enumerate(text):
        depth += (ch == '(') - (ch == ')')
        if depth == 0:
            return text[:idx + 1], text[idx + 1:]
    return text, ''


def _parse_stat_num(raw):
    cleaned = re.sub(r'[,\s]+', '', raw).translate(str.maketrans('−–‐‑', '----'))
    try:
        return float(cleaned)
    except ValueError:
        return None


def _sentence_prefix(body):
    for m in _SENTENCE_BREAK.finditer(body):
        if m[0] == ';' or not _ABBR_BEFORE_DOT.search(body, 0, m.start()):
            return body[:m.start()]
    return body


def _has_direct_comma_error(rest):
    """True when a comma clause in the same sentence attaches a numeric error bound (e.g. ', SD <= .1', ', 95% CI from .5 to .9')."""
    sentence = _sentence_prefix(rest[1:].lstrip())
    if sentence.startswith('('):
        inner, tail = _balanced_paren(sentence)
        sentence = f'{inner[1:-1]}, {tail}' if inner.endswith(')') else inner[1:]
    for seg in re.split(r',(?!\d{3}(?!\d))', sentence):
        if _DIRECT_ERR_NUM.search(seg):
            return True
        cleaned = _NON_ERR_NUM.sub('', seg)
        if (_error_codes(cleaned) or re.search(r'±|\+/[-−]', cleaned)) and re.search(r'\d', cleaned):
            return True
    return False


def _is_stat_var(caption, end, ch):
    upper = ch.upper()
    if upper not in _STAT_UPPER:
        return False
    m = (_STAT_APPROX if upper in 'NP' else _STAT_REL).match(caption, end)
    if not m:
        return False
    val = _parse_stat_num(m['num'])
    if val is None or (upper == 'P' and not 0 <= val <= 1) or (upper == 'N' and val < 0):
        return False
    rest = caption[m.end():].lstrip()
    for _ in range(4):
        if not rest.startswith('('):
            break
        inside, rest = _balanced_paren(rest)
        if _error_codes(inside) or re.search(r'±|\+/[-−]', inside):
            return False
        rest = rest.lstrip()
    if rest.startswith(','):
        return not _has_direct_comma_error(rest)
    return bool(_STAT_TAIL_OK.match(rest))


def _is_sentence_head_panel(caption, pos, end, ch):
    if ch == 'I' or not (_SENTENCE_START.search(caption, 0, pos) or _LINE_BREAK.search(caption, 0, pos)):
        return False
    if ch == 'A':
        if _ARTICLE_IDIOM.match(caption, pos):
            return False
        return not _FIG_LEAD.match(caption[:pos]) or _is_non_article_a(caption, pos)
    if ch == 'a':
        return not _ARTICLE_IDIOM.match(caption, pos)
    return not _is_stat_var(caption, end, ch)


def _bare_verb_barriers(caption, spans):
    """Unpunctuated narrative verb/noun mentions ('B shows ...', 'a denote', 'B error bars', 'b/A estimates') as barriers."""
    barriers = []
    for m in _BARE_PANEL_VERB.finditer(caption):
        idx = next(i for i in (1, 2, 3, 4) if m[i])
        if not _covered(m.start(idx), spans):
            barriers.append((m.start(idx), m.end(idx), set(), {m[idx].upper()}))
            spans.append((m.start(idx), m.end(idx)))
    for m in re.finditer(r'(?<!\w)([A-Za-z])(?=\s+\S|\s*[=<>≤≥≈~∼≃≅≊])', caption):
        if not _covered(m.start(1), spans) and _is_sentence_head_panel(caption, m.start(1), m.end(1), m[1]):
            barriers.append((m.start(1), m.end(1), set(), {m[1].upper()}))
            spans.append((m.start(1), m.end(1)))
    return barriers


def _is_prep_panel(caption, pos, ch, known_letters, has_lower_panel):
    if ch.isupper():
        return True
    if ch == 'a':
        if _ARTICLE_IDIOM.match(caption, pos):
            return False
        return bool(known_letters or _LOWER_A_NON_ARTICLE.match(caption, pos))
    if ch.upper() in known_letters or _LOWER_PANEL_FOLLOW.match(caption, pos):
        return True
    return ch not in _LOWER_SI_OR_VAR or bool(has_lower_panel and ch not in 'smghl')


def _bare_prep_barriers(caption, spans, known_letters, has_lower_panel):
    """Prepositional bare panel mentions ('in B', 'in b only', 'in a show/denote') as neutral barriers."""
    barriers = []
    for m in _BARE_PANEL_PREP.finditer(caption):
        if not _covered(m.start(1), spans) and _is_prep_panel(caption, m.start(1), m[1], known_letters, has_lower_panel):
            barriers.append((m.start(1), m.end(1), set(), {m[1].upper()}))
            spans.append((m.start(1), m.end(1)))
    return barriers


def _is_bare_article(caption, pos, ch):
    if ch == 'A':
        return bool(_SENTENCE_START.search(caption, 0, pos) and _ARTICLE_IDIOM.match(caption, pos))
    return ch == 'a' and bool(_ARTICLE_IDIOM.match(caption, pos))


def _is_bare_ref_panel(caption, pos, end, ch, known_letters, has_cued):
    if _is_bare_article(caption, pos, ch):
        return False
    if ch.upper() in known_letters:
        return True
    if ch == 'a':
        return bool(_LOWER_A_NON_ARTICLE.match(caption, pos))
    if not (has_cued and ch.isupper() and ch != 'I'):
        return False
    return not (re.search(r'\d\s*\Z', caption[:pos]) or _GROUP_BEFORE.search(caption, 0, pos) or _is_stat_var(caption, end, ch))


def _bare_ref_barriers(caption, spans, known_letters, has_cued):
    """Unpunctuated references to known figure panel letters or non-idiom 'A'/'a' as neutral barriers."""
    return [(m.start(), m.end(), set(), {m[1].upper()})
            for m in re.finditer(r'(?<!\w)([A-Za-z])(?!\w|\.[A-Za-z])', caption)
            if not _covered(m.start(), spans) and _is_bare_ref_panel(caption, m.start(), m.end(), m[1], known_letters, has_cued)]


def _is_multi_panel(caption, found, bare_signals, ref_letters, panel_letter, cued, known, has_lower):
    if ref_letters or panel_letter or cued or bare_signals or _has_explicit_panel(caption, found, known, has_lower):
        return True
    loose = set().union(*(_mark_letters(m) for m in found if m.start() not in cued))
    return len(loose) >= 2 or sum(_is_line_mark(caption, m) for m in found) >= 2


def _mixed_case(found, cued):
    """True when cued marks mix uppercase and lowercase panel letters (e.g. '(A)...(B)... a, ...')."""
    cases = {ch.isupper() for m in found if m.start() in cued for ch in _exact_chars(_mark_text(m))}
    return len(cases) > 1


def _declared_panel_chars(caption, own_refs, found, cued):
    explicit = [m for m in found if m.start() in cued or _is_inline_mark(caption, m)
                or re.search(r'\bpanels?\s', m[0], re.I) or len(_mark_letters(m)) >= 2]
    return set().union(*(_exact_chars(ref[2]) for ref, _ in own_refs), *(_exact_chars(_mark_text(m)) for m in explicit))


def _panel_marks(caption, refs, own_refs, panel_letter=None):
    """(start, end, owned_letters, raw_letters) of each panel mark.

    Only explicitly cued marks open an owned panel; every uncued or narrative mark in a multi-panel caption opens a
    neutral barrier (owned_letters=set()) so ambiguous boundaries never leak an error type to either panel."""
    ref_letters = set().union(*(letters for _, letters in own_refs))
    found = [m for m in _PANEL_MARK.finditer(caption)
             if not _is_abbrev(caption, m) and not any(r.start() <= m.start() < r.end() for r, _ in refs)]
    cued = {m.start() for m in found if _is_cued(caption, m)}
    chars = _declared_panel_chars(caption, own_refs, found, cued)
    known, has_lower = {ch.upper() for ch in chars}, any(ch.islower() for ch in chars)
    spans = [(r.start(), r.end()) for r, _ in refs] + [(m.start(), m.end()) for m in found]
    bare_signals = _bare_verb_barriers(caption, spans) + _bare_prep_barriers(caption, spans, known, has_lower)
    if not _is_multi_panel(caption, found, bare_signals, ref_letters, panel_letter, cued, known, has_lower):
        return []
    if _mixed_case(found, cued):
        cued = set()
    marks = [(m.start(), m.end(), _mark_letters(m) if m.start() in cued else set(), _mark_letters(m)) for m in found]
    return sorted(marks + bare_signals + _bare_ref_barriers(caption, spans, known, bool(cued or own_refs)), key=lambda x: x[0])


def _own_refs(caption, refs):
    figure = re.search(r'\d+', caption)
    return [(ref, letters) for ref, letters in refs if figure and ref[1] == figure[0]]


def _hold_reopened(marks, caption):
    """A panel letter opened a second time inside a caption (e.g. '(B) Note: (A)...') becomes a neutral barrier."""
    seen, out = set(), []
    for start, end, owned, raw in marks:
        leading_header = len(owned) > 1 and not caption[:start].strip()
        if owned and not leading_header and (owned & seen):
            out.append((start, end, set(), raw))
            continue
        if not leading_header:
            seen |= owned
        out.append((start, end, owned, raw))
    return out


def _part_marks(caption, refs, own_refs, panel_letter=None):
    """The panel marks and the references to the figure itself, in order: what opens the parts of the caption."""
    marks = _panel_marks(caption, refs, own_refs, panel_letter)
    # Without preceding sentence punctuation, a mid-caption or line-wrapped "Fig. 1B." is held as a neutral barrier
    # so neither the preceding panel nor the named panel can inherit ambiguous text.
    own = [(ref.start(), ref.end(), letters if _SENTENCE_START.search(caption, 0, ref.start()) else set(), letters)
           for ref, letters in own_refs]
    if not marks and len(own) == 1 and not caption[:own[0][0]].strip():
        return []   # "Fig. 1A and 1B. Mean ± SD." has one part
    return _hold_reopened(sorted(marks + own, key=lambda mark: mark[0]), caption)


def _panel_parts(caption, panel_letter=None):
    """(letters, text) of each lettered part; the text before the first letter belongs to every panel.

    A caption that names one panel at most, counting the given one, has no parts unless a neutral barrier splits it."""
    refs = [(m, _letters(m[2])) for m in _PANEL_REF.finditer(caption)]
    own_refs = _own_refs(caption, refs)
    marks = _part_marks(caption, refs, own_refs, panel_letter)
    named = set(panel_letter.upper() if panel_letter else '').union(*(letters for _, letters in own_refs), *(m[3] for m in marks))
    if not marks or (len(named) < 2 and not any(not m[2] for m in marks)):
        return [(None, caption)]
    ends = [start for start, _, _, _ in marks[1:]] + [len(caption)]
    return [(None, caption[:marks[0][0]])] + [(letters, caption[at:end]) for (_, at, letters, _), end in zip(marks, ends)]


def parse_error_bar_spec(text, *, panel_letter=None):
    """What the text says its error bars show, as one code; 'ambiguous' for several, None for nothing.

    With a panel letter only the shared text and that panel's part count. A type named for another panel alone
    or inside a neutral barrier section may or may not hold here, so it is ambiguous."""
    text = str(text or '')
    codes = everything = _error_codes(text)
    if panel_letter:
        if _TRAILING_MARK.search(text):
            return 'ambiguous' if everything else None
        parts = _panel_parts(text, panel_letter)
        if any(letters == set() for letters, _ in parts):
            return 'ambiguous' if everything else None
        own = [part for letters, part in parts if letters is None or panel_letter.upper() in letters]
        codes = set().union(*map(_error_codes, own))
    if len(codes) == 1:
        return min(codes)
    return 'ambiguous' if everything else None


def _panel_letters(caption):
    refs = [(m, _letters(m[2])) for m in _PANEL_REF.finditer(caption)]
    own_refs = _own_refs(caption, refs)
    marks = _part_marks(caption, refs, own_refs)
    return set().union(*(letters for _, letters in own_refs), *(m[3] for m in marks))


def _corner_letter(page, item, matrix, letters):
    """The one panel letter of the caption that stands alone in an upper corner of the figure box, as displayed."""
    x0, y0, x1, y1 = item['bbox']
    words = _page_words(page)
    lines = [w['line'] for w in words]
    found = set()
    for word in words:
        letter, at = re.fullmatch(r'\(?([A-Za-z])[.):]?', word['text']), _middle(word['box']) * matrix
        beside = min(at.x - x0, x1 - at.x)
        if (letter and lines.count(word['line']) == 1 and 0 <= beside <= .2 * (x1 - x0)
                and 0 <= at.y - y0 <= .2 * (y1 - y0)):
            found.add(letter[1])
    return found.pop() if len(found) == 1 and {f.upper() for f in found} <= letters else None


def _identity(page, item, matrix):
    """Figure label and error bar type. In a caption for several panels the first label may be another panel's."""
    caption, letter = str(item.get('caption') or ''), item.get('panelLetter')
    letters, label = _panel_letters(caption), _figure_label(item)
    if letter or len(letters) > 1 or (letters and label and not label[-1].isalpha()):
        letter = letter or _corner_letter(page, item, matrix, letters)
        number = label and re.match(r'\d+', label)[0]
        if not letter or not number:
            return dict(figureLabel=None, ambiguousLabel=True, errorBarSpec='ambiguous')
        label = number + letter
    return dict(figureLabel=label, ambiguousLabel=False, errorBarSpec=parse_error_bar_spec(caption, panel_letter=letter))


def _hold_shared_labels(panels):
    """Two panels under one label cannot be told apart by it."""
    counts = Counter(p['figureLabel'].upper() for p in panels if p['figureLabel'])
    for panel in panels:
        if panel['figureLabel'] and counts[panel['figureLabel'].upper()] > 1:
            panel.update(figureLabel=None, ambiguousLabel=True, errorBarSpec='ambiguous')


def extract_vector_chart_bounds(raw_pdf, figure_items):
    """One panel per figure item; status 'not_evaluable' carries the reason."""
    panels = []
    with pymupdf.open(stream=raw_pdf, filetype='pdf') as doc:
        for item in figure_items:
            page = doc[item['pageIndex']]
            panel = dict(panelId=item.get('id'), pageIndex=item['pageIndex'], status='ready', reason=None)
            with _unrotated(page) as (matrix, inverse):
                panel.update(_identity(page, item, matrix))
                try:
                    panel.update(_measure(page, pymupdf.Rect(item['bbox']) * inverse))
                except _Refusal as refusal:
                    panel.update(status='not_evaluable', reason=str(refusal))
            panels.append(panel)
    _hold_shared_labels(panels)
    return panels


# --- claims ---------------------------------------------------------------------------------------

def _printed_center(preimage):
    ends = [e for e in (preimage.lo, preimage.hi) if abs(e) != math.inf]
    return sum(ends) / len(ends)


def _token_preimages(axis, token):
    """Readings of one printed token in axis units; only its own % sign counts."""
    percent = '%' in token
    if '‰' in token or percent and not (axis.percent or axis.proportion):
        raise _Refusal('unit_mismatch')
    return token_preimages(token, 'share' if percent and axis.proportion else 'diff')


def _bare_unit_unclear(axis, token, readings):
    """A bare 0.5 on a percent axis, or 50 on a 0-1 axis, could be meant in either unit."""
    sizes = [abs(_printed_center(r)) for r in readings]
    return '%' not in token and any(axis.percent and 0 < c <= 1 or axis.proportion and c > 1 for c in sizes)


def _claim_preimages(axis, claim):
    """(value readings, error readings) of the printed tokens in axis units."""
    value, margin = str(claim['valueRaw']).strip(), claim.get('errorMarginRaw')
    values = _token_preimages(axis, value)
    if _bare_unit_unclear(axis, value, values):
        raise _Refusal('unit_mismatch')
    if axis.scale == 'log' and min(map(_printed_center, values)) <= 0:
        raise _Refusal('nonpositive_on_log_axis')
    if margin is None:
        return values, None
    margin = str(margin).strip()
    margins = _token_preimages(axis, margin)
    # 62.4 ± 0.8 on a percent axis is in points throughout; 62.4% ± 0.8 leaves the unit of 0.8 open.
    if (axis.proportion or '%' in value) and _bare_unit_unclear(axis, margin, margins):
        raise _Refusal('unit_mismatch')
    return values, margins


def _select_panel(claim, panels):
    wanted = claim.get('panelId')
    if wanted is not None:
        panels = [p for p in panels if str(wanted) in (p['panelId'], p['figureLabel'])]
    if len(panels) != 1:
        raise _Refusal('ambiguous_panel' if panels else 'unmatched_panel' if wanted is not None
                       else 'no_native_vector_geometry')
    if panels[0]['status'] != 'ready':
        raise _Refusal(panels[0]['reason'])
    return panels[0]


def _in_series(panel, label):
    entries = [e for e in panel['legend'] if _same_label(e['label'], label)]
    if not entries:
        raise _Refusal('unmatched_series')
    sharing = [e for e in panel['legend'] if any(_style_match(a, b) for a in e['styles'] for b in entries[0]['styles'])]
    if len(entries) > 1 or len(sharing) > 1:
        raise _Refusal('ambiguous_series')
    return [m for m in panel['marks'] if any(_style_match(m['style'], s) for s in entries[0]['styles'])]


def _marks_at(marks, x, panel):
    """Marks at xValue. On a calibrated numeric x-axis each must stand at the value: a bar by its center,
    not by its width. A category name is not enough."""
    numeric = panel['xAxis'] is not None and _value(str(x))[0] is not None

    def reached(mark):
        center = sum(map(Fraction, mark['x'])) / 2
        return _x_window(panel, x).meets(_around(center, mark['eps'] if mark['kind'] == 'bar' else 0))
    found = [m for m in marks if m['kind'] == 'curve' or _has_label(m, x)
             or (numeric or m['kind'] == 'point') and reached(m)]
    if numeric and marks and not (found and all(m['kind'] == 'curve' or reached(m) for m in found)):
        raise _Refusal('x_between_points')
    return found


def _has_label(mark, label):
    return mark.get('label') is not None and _same_label(mark['label'], label)


def _x_window(panel, x):
    value = _value(str(x))[0]
    if panel['xAxis'] is None or value is None:
        raise _Refusal('x_axis_unavailable')
    return panel['xAxis'].pixel(value)


def _matching_marks(panel, claim):
    marks = panel['marks']
    if claim.get('seriesLabel') is not None:
        marks = _in_series(panel, claim['seriesLabel'])
    if claim.get('barLabel') is not None:
        marks = [m for m in marks if _has_label(m, claim['barLabel'])]
    if claim.get('xValue') is not None:
        marks = _marks_at(marks, claim['xValue'], panel)
    lines = [m['style'] for m in marks if m['kind'] == 'curve']   # markers on a curve are the same series
    return [m for m in marks if m['kind'] != 'point' or not any(_style_match(m['style'], s) for s in lines)]


def _select_marks(panel, claim, kind):
    marks = _matching_marks(panel, claim)
    if not marks:
        raise _Refusal('unmatched_series')
    several = len(marks) > 1 if kind == 'value' else len({(m['kind'], m['style']) for m in marks}) > 1
    if several or any(m.get('ambiguous') for m in marks):
        raise _Refusal('ambiguous_series')
    if any(m['occluded'] for m in marks):
        raise _Refusal('occluded_curve')
    return marks


def _extreme(intervals, kind):
    pick = max if kind == 'max' else min
    return QInterval(pick(i.lo for i in intervals), pick(i.hi for i in intervals))


def _bar_readings(bar, axis, side):
    """A stacked segment can be reported by its own size or by the height it reaches."""
    values = bar['values'][side]
    if not bar['stacked']:
        return dict(value=values['cumVal'])
    readings = dict(segment=values['segment'], cumulative=values['cumVal'])
    if axis.scale == 'linear':
        readings['netFromBaseline'] = values['netFromBaseline']
    return readings


def _line_reading(mark, axis, panel, claim):
    """(value, page y range) of a point, or of a curve at xValue."""
    if mark['kind'] == 'point':
        low = high = mark['y']
    elif claim.get('xValue') is None:
        raise _Refusal('missing_x_value')
    else:
        low, high = _curve_heights(mark, _x_window(panel, claim['xValue']))
    eps = Fraction(mark['eps'])
    return axis.value(QInterval(Fraction(low) - eps, Fraction(high) + eps)), (low, high)


def _extreme_reading(marks, axis, side, kind):
    if marks[0]['kind'] == 'bar':
        if any(m['stacked'] for m in marks):
            raise _Refusal('stacked_bar_extreme')
        return _extreme([m['values'][side]['cumVal'] for m in marks], kind)
    ys = [p[1] for m in marks for piece in m['pieces'] for p in piece] if marks[0]['kind'] == 'curve' else [
        m['y'] for m in marks]
    eps = max(m['eps'] for m in marks)
    return _extreme([axis.value(_around(y, eps)) for y in (min(ys), max(ys))], kind)


def _measured(panel, marks, axis, side, claim, kind):
    """Named value intervals and the error sides that belong to the claimed mark."""
    if kind != 'value':
        return {kind: _extreme_reading(marks, axis, side, kind)}, {}
    mark, = marks
    if mark['kind'] == 'bar':
        return _bar_readings(mark, axis, side), mark['values'][side]
    value, heights = _line_reading(mark, axis, panel, claim)
    span = mark['x']
    if mark['kind'] == 'curve':
        window = _x_window(panel, claim['xValue'])
        span = (window.lo, window.hi)
    return dict(value=value), _error_values(axis, panel['whiskers'], span, heights, value)


def _check_error_type(claim, panel, required):
    """A reported error compares with the drawn one only when both are the same statistic."""
    reported, drawn = claim.get('errorType'), panel['errorBarSpec']
    if {reported, drawn} & {'INTERVAL_NON_SYMMETRIC', 'CI:unspecified'}:
        raise _Refusal('error_bar_type_unsupported')
    if required and (None in (reported, drawn) or 'ambiguous' in (reported, drawn)):
        raise _Refusal('error_bar_type_unclear')
    if required and reported != drawn:
        raise _Refusal('error_bar_type_mismatch')


def _errors_match(errors, readings, spec):
    sides = [errors[k] for k in ('upperErr', 'lowerErr') if errors.get(k) is not None]
    if errors.get('errorOccluded'):
        raise _Refusal('occluded_curve')
    if not sides:
        raise _Refusal('missing_error_bar_geometry')
    if not sides[0].meets(sides[-1]) or len(sides) < 2 and str(spec).startswith('CI:'):
        raise _Refusal('asymmetric_error_bar')
    return any(all(r.meets(s) for s in sides) for r in readings)


def _side_readings(panel, marks, side, claim, kind):
    axis = panel[side + 'Axis']
    if axis is None:
        raise _Refusal('axis_unavailable')
    reported, margins = _claim_preimages(axis, claim)
    values, errors = _measured(panel, marks, axis, side, claim, kind)
    margin_ok = margins is None or _errors_match(errors, margins, panel['errorBarSpec'])
    return [dict(axisSide=side, reading=name, interval=iv, errorMatches=margin_ok,
                 consistent=margin_ok and any(r.meets(iv) for r in reported)) for name, iv in values.items()]


def _decide(by_side, refusals):
    """One verdict from every open reading; readings that disagree leave the claim conditional."""
    readings = [r for rows in by_side for r in rows]
    matches = [r['consistent'] for r in readings]
    if refusals and not any(matches):
        return NOT_EVALUABLE, refusals[0]
    if refusals or len({any(r['consistent'] for r in rows) for rows in by_side}) > 1:
        return CONDITIONAL, 'dual_axis'
    if all(matches):
        return CONSISTENT, None
    return (CONDITIONAL, 'stacked_bar_reading') if any(matches) else (PROVEN, None)


def _check_selectors(claim):
    if claim.get('axisSide') not in (None, 'left', 'right') or claim.get('metricKind') not in (None, 'value', 'max', 'min'):
        raise _Refusal('invalid_claim_selector')


def verify_chart_claim(claim, panels, *, require_error_type=False):
    """Bind the claim to one mark, then compare every reading of the printed number with its bounds.

    require_error_type: a reported error counts only when claim and caption name the same statistic."""
    result = dict(verdict=NOT_EVALUABLE, reason=None, panelId=None, readings=[])
    kind = claim.get('metricKind') or 'value'
    try:
        _check_selectors(claim)
        panel = _select_panel(claim, panels)
        result['panelId'] = panel['panelId']
        if claim.get('errorMarginRaw') is not None:
            _check_error_type(claim, panel, require_error_type)
        marks = _select_marks(panel, claim, kind)
        sides = [claim['axisSide']] if claim.get('axisSide') else [s for s in ('left', 'right') if panel[s + 'Axis']]
        by_side, refusals = [], []
        for side in sides:
            try:
                by_side.append(_side_readings(panel, marks, side, claim, kind))
            except _Refusal as refusal:
                refusals.append(str(refusal))
        result['verdict'], result['reason'] = _decide(by_side, refusals)
        result['readings'] = [r for rows in by_side for r in rows]
    except _Refusal as refusal:
        result['reason'] = str(refusal)
    except NotEvaluableError:
        result['reason'] = 'claim_not_numeric'
    return result
