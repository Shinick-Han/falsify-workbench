"""Slot rubric per defect archetype and edge-level reconciliation of independent judges.

An edge is one (defectId, findingId) pair. Judges only answer slots; every verdict is computed here.
"""

from __future__ import annotations

import re

from .grade_service import (_components, _defect_id, _evidence, _group_key, _group_masks, _mask_value, _page_index,
                            _search_groups)

LOCATION_SLOTS = frozenset({'TARGET', 'SIDE_A', 'SIDE_B', 'CLAIM_SITE', 'REF', 'SITE'})
# slots, then the slot sets that make an edge detected or partial.
ARCHETYPES = {
    'A_VALUE': dict(slots=('TARGET', 'ERROR', 'BASIS'),
                    detected=[{'TARGET', 'ERROR', 'BASIS'}], partial=[{'TARGET', 'ERROR'}]),
    'A_PAIR': dict(slots=('SIDE_A', 'SIDE_B', 'CONFLICT'),
                   detected=[{'SIDE_A', 'SIDE_B', 'CONFLICT'}], partial=[{'SIDE_A', 'CONFLICT'}, {'SIDE_B', 'CONFLICT'}]),
    'A_OMISSION': dict(slots=('CLAIM_SITE', 'MISSING', 'OVERCLAIM'),
                       detected=[{'CLAIM_SITE', 'MISSING'}], partial=[{'CLAIM_SITE', 'OVERCLAIM'}]),
    'A_REFERENCE': dict(slots=('REF', 'KIND', 'INTEGRITY'),
                        detected=[{'REF', 'KIND'}], partial=[{'REF', 'INTEGRITY'}]),
    'A_SEMANTIC': dict(slots=('SITE', 'CORRECT', 'TERM_CONCERN'),
                       detected=[{'SITE', 'CORRECT'}], partial=[{'SITE', 'TERM_CONCERN'}]),
}
_TYPE_ARCHETYPES = {
    'D1': 'A_VALUE', 'MATH': 'A_VALUE', 'ALGO': 'A_VALUE', 'D4': 'A_PAIR', 'D4-1': 'A_PAIR', 'D4-2': 'A_PAIR',
    'D3': 'A_OMISSION', 'OMISSION': 'A_OMISSION', 'D5': 'A_OMISSION', 'D6': 'A_OMISSION',
    'D2': 'A_REFERENCE', 'S1': 'A_SEMANTIC', 'TERM': 'A_SEMANTIC',
}
GRADE_WEIGHTS = {'missed': 0, 'partial': 1, 'detected': 2}
MIN_LOCATION_SPAN, MIN_CAUSE_SPAN = 3, 8
PAIRS_PER_TILE = 40


def infer_archetype(defect):
    if defect.get('archetype') in ARCHETYPES:
        return defect['archetype']
    kind = defect.get('findingType') or defect.get('defectFamily') or defect.get('family') or defect.get('type') or ''
    code = re.match(r'[A-Z]+[0-9]*(?:-[0-9]+)?(?![A-Z0-9])', str(kind).strip().upper())
    if code and code[0] in _TYPE_ARCHETYPES:
        return _TYPE_ARCHETYPES[code[0]]
    return 'A_VALUE' if defect.get('before') and defect.get('after') else 'A_SEMANTIC'


# --- slot answers -----------------------------------------------------------

def _squash(text):
    return ' '.join(text.split()) if isinstance(text, str) else ''


def _support_texts(slot, finding):
    texts = [finding.get('rationale')]
    for entry in _evidence(finding.get('evidence')):
        texts += [entry['quote'], entry['relation']]
    if slot in LOCATION_SLOTS:
        texts.append(finding.get('quote'))
    return [_squash(text) for text in texts]


def _span_supported(slot, span, finding):
    span, texts = _squash(span), _support_texts(slot, finding)
    if len(span) >= (MIN_LOCATION_SPAN if slot in LOCATION_SLOTS else MIN_CAUSE_SPAN):
        return any(span in text for text in texts)
    if slot in LOCATION_SLOTS and re.fullmatch(r'[0-9]+%?', span):  # a short number must be the whole number
        token = re.compile(r'(?<![0-9A-Za-z.,])' + re.escape(span) + r'(?![0-9A-Za-z%]|[.,][0-9])')
        return any(token.search(text) for text in texts)
    return False


def verify_slot_eval(slot, answer, finding):
    """'yes', 'no' or 'unsure'; a yes whose supportSpan is not in the finding becomes unsure."""
    value = answer.get('answer') if isinstance(answer, dict) else None
    if value == 'yes':
        return 'yes' if _span_supported(slot, answer.get('supportSpan'), finding) else 'unsure'
    return 'no' if value == 'no' else 'unsure'


def rollup_edge_verdict(archetype, answers, finding):
    """Edge grade from the verified slots; unsure counts as no and asks for the tiebreaker."""
    rubric = ARCHETYPES[archetype]
    slots = {slot: verify_slot_eval(slot, answers.get(slot), finding) for slot in rubric['slots']}
    yes = {slot for slot, value in slots.items() if value == 'yes'}
    grade = next((name for name in ('detected', 'partial') if any(need <= yes for need in rubric[name])), 'missed')
    return {'grade': grade, 'needsTiebreak': 'unsure' in slots.values()}


# --- stage 0: order and tile, never drop --------------------------------------

def _tokens(item, fields):
    return set(re.findall(r'\w{2,}|\d', ' '.join(str(item.get(field) or '') for field in fields).lower()))


def order_and_tile_pairs(defects, findings, *, only=None, size=PAIRS_PER_TILE):
    """Every (defectId, findingId) pair, or those in only, closest page and wording first, in tiles of size."""
    left = [(_defect_id(d), _page_index(d), _tokens(d, ('locationLabel', 'before', 'after', 'quote'))) for d in defects]
    right = [(f['id'], _page_index(f), _tokens(f, ('locationLabel', 'quote', 'rationale'))) for f in findings]
    ranked = []
    for d_id, d_page, d_tokens in left:
        for f_id, f_page, f_tokens in right:
            if only is None or (d_id, f_id) in only:
                gap = float('inf') if d_page is None or f_page is None else abs(d_page - f_page)
                ranked.append((gap, -len(d_tokens & f_tokens), len(ranked), (d_id, f_id)))
    pairs = [row[-1] for row in sorted(ranked)]
    return [pairs[start:start + size] for start in range(0, len(pairs), size)]


def read_tile(rows, tile, archetypes, findings):
    """Edges {pair: {grade, needsTiebreak}} of one tile, or None unless every pair is answered exactly once.

    rows are (archetype, answer row) with host ids; archetypes and findings are keyed by those ids.
    """
    wanted, edges = set(tile), {}
    for archetype, row in rows:
        pair = (row['defectId'], row['findingId'])
        if pair not in wanted or archetypes[pair[0]] != archetype:
            continue
        if pair in edges:
            return None
        edges[pair] = rollup_edge_verdict(archetype, row, findings[pair[1]])
    return edges if len(edges) == len(wanted) else None


# --- R1-R4: votes -------------------------------------------------------------

def _claimed(edges):
    return {d_id for (d_id, _), edge in edges.items() if edge['grade'] != 'missed'}


def reconcile_dual_judges(a, b, ask_tiebreaker):
    """Merge two judges' edges; None stands for a judge without a complete answer.

    ask_tiebreaker(pairs) returns the third judge's edges for the contested pairs, or None. Judges that credit
    one defect to disjoint findings (an id conflict) differ on each of those edges, so all of them are contested.
    """
    if a is None or b is None or a.keys() != b.keys():
        return {'incomplete': True}
    contested = [pair for pair in a if a[pair]['needsTiebreak'] or b[pair]['needsTiebreak']
                 or a[pair]['grade'] != b[pair]['grade']]
    c = ask_tiebreaker(contested) if contested else {}
    if c is None or c.keys() != set(contested):
        return {'incomplete': True, 'contested': contested}
    grades = {pair: edge['grade'] for pair, edge in a.items()}
    for pair in contested:  # the second highest of three votes: two positive votes keep the edge
        grades[pair] = sorted((votes[pair]['grade'] for votes in (a, b, c)), key=GRADE_WEIGHTS.get)[1]
    edges = {pair: grade for pair, grade in grades.items() if grade != 'missed'}
    unstable = (_claimed(a) & _claimed(b)) - {d_id for d_id, _ in edges}
    return {'incomplete': False, 'edges': edges, 'contested': contested, 'unstableDefects': unstable}


def resolve_exclusions(a, b, ask_tiebreaker):
    """{findingId: issueId} named by two judges, from {findingId: issueId or None} votes; None when a vote is missing."""
    if a is None or b is None:
        return None
    split = [f_id for f_id in a if a[f_id] and b[f_id] and a[f_id] != b[f_id]]
    c = ask_tiebreaker(split) if split else {}
    if c is None:
        return None
    agreed = {f_id: issue for f_id, issue in a.items() if issue and issue == b[f_id]}
    return {**agreed, **{f_id: c[f_id] for f_id in split if c[f_id] in (a[f_id], b[f_id])}}


# --- R5: assignment -----------------------------------------------------------

def _level_links(defects, edge_grade):
    """finding id -> {group: mask}: bit 2i covers defect i as partial, bit 2i + 1 lifts it to detected."""
    links = {}
    for index, defect in enumerate(defects):
        for (d_id, f_id), grade in edge_grade.items():
            if d_id == _defect_id(defect):
                masks, group = links.setdefault(f_id, {}), _group_key(defect)
                masks[group] = masks.get(group, 0) | (3 if grade == 'detected' else 1) << 2 * index
    return links


def _level_values(size):
    """Each level is worth 1; lower bits prefer covering earlier defects, then detecting earlier ones."""
    values = []
    for index in range(size):
        values += [1 << 2 * size | 1 << (2 * size - 1 - index), 1 << 2 * size | 1 << (size - 1 - index)]
    return values


def _best_columns(gain):
    """Column per row maximizing the total gain (Hungarian method); needs at least as many columns as rows."""
    rows, columns = len(gain), len(gain[0])
    u, v, match = [0] * (rows + 1), [0] * (columns + 1), [0] * (columns + 1)
    for row in range(1, rows + 1):
        match[0], column = row, 0
        slack, back, used = [None] * (columns + 1), [0] * (columns + 1), [False] * (columns + 1)
        while match[column]:
            used[column], current = True, match[column]
            for j in range(1, columns + 1):
                cost = -gain[current - 1][j - 1] - u[current] - v[j]
                if not used[j] and (slack[j] is None or cost < slack[j]):
                    slack[j], back[j] = cost, column
            nearest = min((j for j in range(1, columns + 1) if not used[j]), key=slack.__getitem__)
            _shift(u, v, match, used, slack, slack[nearest])
            column = nearest
        while column:
            match[column], column = match[back[column]], back[column]
    return {match[j] - 1: j - 1 for j in range(1, columns + 1) if match[j]}


def _shift(u, v, match, used, slack, delta):
    for j, seen in enumerate(used):
        if seen:
            u[match[j]] += delta
            v[j] -= delta
        elif j:
            slack[j] -= delta


def _match_graded(members, links, values, covered):
    """One defect per group: each group gains from its single best finding, so this is an assignment problem."""
    groups = list(_group_masks(members, links))
    gain = [[_mask_value(values, links[f_id].get(group, 0) & ~covered) for f_id in members] + [0] * len(groups)
            for group in groups]
    owner = {f_id: next(iter(links[f_id])) for f_id in members}
    for row, column in _best_columns(gain).items():
        if gain[row][column]:
            owner[members[column]] = groups[row]
    return owner


def assign_edge_matches(defects, edge_grade, finding_ids):
    """Give each finding to one defect group; returns {defectId: {findingId: grade}} of the surviving edges.

    Maximizes the covered defect weight (detected 2, partial 1), then prefers earlier defects. Every finding with
    an edge is placed, so the matched finding count is always maximal too.
    """
    links, values = _level_links(defects, edge_grade), _level_values(len(defects))
    linked = [f_id for f_id in finding_ids if f_id in links]
    owner = {f_id: next(iter(links[f_id])) for f_id in linked if len(links[f_id]) == 1}
    covered = 0
    for f_id, group in owner.items():
        covered |= links[f_id][group]
    sizes = {}
    for defect in defects:
        sizes[_group_key(defect)] = sizes.get(_group_key(defect), 0) + 1
    for members in _components([f_id for f_id in linked if len(links[f_id]) > 1], links):
        single = all(sizes[group] == 1 for group in _group_masks(members, links))
        owner.update((_match_graded if single else _search_groups)(members, links, values, covered))
    return {_defect_id(defect): {f_id: edge_grade[_defect_id(defect), f_id] for f_id in linked
                                 if (_defect_id(defect), f_id) in edge_grade and owner[f_id] == _group_key(defect)}
            for defect in defects}


def best_grade(grades):
    return max(grades, key=GRADE_WEIGHTS.get, default='missed')
