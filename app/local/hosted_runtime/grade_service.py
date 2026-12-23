"""LLM grading of BLUE findings against a public answer key (POST /internal/v1/grade)."""

from __future__ import annotations

import hashlib
import json
import os
import re
from functools import cache, partial
from itertools import combinations

from .config import provider_for_model
from .service import ServiceError

GRADE_MODEL = 'claude-haiku-5-5'
GRADE_EFFORT = 'low'
GRADE_TIMEOUT_SECONDS = 40

DEFECT_FIELDS = ('defectId', 'page', 'pages', 'locationLabel', 'before', 'after', 'quote',
                 'rationale', 'detectionCue', 'hitCriteria', 'partialCriteria')
EXCLUDED_FIELDS = ('id', 'page', 'location', 'quote', 'detail')
FINDING_FIELDS = ('id', 'page', 'pageIndex', 'locationLabel', 'findingType', 'verdictLabel',
                  'quote', 'rationale', 'evidence')
VERIFY_FIELDS = ('status', 'computed', 'reported', 'note', 'reason', 'decision', 'templateId', 'grounding', 'excuseHint')
VALID_KEY_KINDS = frozenset({'synthetic-complete', 'natural-partial'})
MATCH_WEIGHTS = {'detected': 2, 'partial': 1}
# Older archived findings carry the code verifier's verdict here; the judge must not see it.
LEGACY_CODE_TAGS = re.compile(r'(?:\s*\[CODE_(?:VERIFIED|CONSISTENT):[^\]]*\])+\s*$')

RULES = """당신은 논문 결함 찾기 과제의 채점자입니다. 공식 결함(defects)마다 BLUE 지적(findings)이 그 결함을 찾아냈는지 판정하세요.

채점 규칙:
1. 각 결함의 hitCriteria/partialCriteria를 최우선 기준으로 사용합니다. 둘이 비어 있으면 before/after/quote, detectionCue, rationale로 적중·부분 적중을 판정합니다.
2. detected: 같은 위치·대상을 짚고 결함의 핵심 원인을 정확히 설명했습니다. 한영 표현 차이나 유형 태그(findingType) 차이는 partialCriteria에 명시되지 않은 한 감점하지 않습니다.
3. partial: 같은 위치·대상을 짚었거나 partialCriteria에 해당하지만 핵심 원인이 불명확하거나 부분적입니다.
4. missed: 해당 결함을 다룬 BLUE 지적이 없습니다.
5. verdictLabel이 "확인필요"인 지적도 결함을 정확히 짚으면 매칭하되, reason에 "확인필요로 보고"를 명시합니다.
6. 여러 BLUE 지적이 같은 결함 1건을 가리키면 matchedFindingIds에 모두 포함합니다.
7. 공식 결함에 매칭되지 않은 BLUE 지적 중 excludedOriginalIssues와 일치하는 항목은 excludedMatches에 issueId = excludedOriginalIssues[].id로 기록합니다. excludedOriginalIssues가 비어 있으면 excludedMatches는 []입니다.
8. reason은 한국어 1~2문장으로 간결하게 작성합니다.

모든 defectId를 정확히 한 번씩 items에 포함하세요.
"""
RUBRIC_HASH = hashlib.sha256(RULES.encode('utf-8')).hexdigest()[:12]


# The dual protocol asks for slots per (defect, finding) pair; grade_archetypes turns the slots into verdicts.
DUAL_EFFORT = 'medium'
DUAL_TIMEOUT_SECONDS = 300
DUAL_MAX_CALLS = 512  # one call per tile of pairs; the broker client allows at most 512
BROKER_PROVIDERS = {'anthropic': 'claude-cli', 'openai': 'codex-cli', 'agy-cli': 'agy-cli'}
DUAL_RULES = """당신은 논문 결함 찾기 과제의 채점 보조자입니다. pairs에 있는 [defectId, findingId] 쌍마다 BLUE 지적(finding)이 공식 결함(defect)의 슬롯을 충족하는지 답하세요. 최종 판정은 내리지 않습니다.

규칙:
1. pairs의 모든 쌍을 해당 유형 배열에 정확히 한 번씩 답합니다. 쌍을 빼거나 추가하지 않습니다.
2. 각 슬롯의 answer는 yes, no, unsure 중 하나입니다. 근거가 없으면 no, 판단할 수 없으면 unsure입니다.
3. yes이면 supportSpan에 지적의 원문을 글자 그대로 복사합니다. 번역·요약·결함 쪽 문구는 무효입니다. yes가 아니면 supportSpan은 ""입니다.
4. 위치 슬롯(TARGET, SIDE_A, SIDE_B, CLAIM_SITE, REF, SITE)의 supportSpan은 지적의 quote, rationale, evidence에서 3자 이상 또는 숫자 하나를 복사합니다.
5. 나머지 슬롯의 supportSpan은 지적의 rationale 또는 evidence에서만 8자 이상 복사합니다. quote는 원인 설명의 근거가 아닙니다.
6. 결함의 hitCriteria/partialCriteria가 있으면 슬롯의 뜻을 그 기준에 맞춰 읽습니다. 한영 표현 차이와 findingType 차이는 감점하지 않습니다.

슬롯:
- A_VALUE: TARGET 같은 값·위치를 짚음 / ERROR 그 값이 틀렸다고 지적함 / BASIS 틀린 이유(재계산, 대조한 값)를 맞게 설명함
- A_PAIR: SIDE_A 충돌하는 한쪽을 짚음 / SIDE_B 다른 쪽을 짚음 / CONFLICT 둘이 서로 모순됨을 설명함
- A_OMISSION: CLAIM_SITE 문제의 주장을 짚음 / MISSING 빠지거나 뒤바뀐 조건·근거를 특정함 / OVERCLAIM 주장이 근거보다 과하다고만 지적함
- A_REFERENCE: REF 같은 참고문헌·인용을 짚음 / KIND 오류의 종류(없는 문헌, 서지 오류, 내용 불일치)를 맞게 특정함 / INTEGRITY 문헌의 신뢰성 문제를 일반적으로 지적함
- A_SEMANTIC: SITE 같은 용어·문장을 짚음 / CORRECT 올바른 의미나 용어를 제시함 / TERM_CONCERN 용어·의미가 이상하다고만 지적함
"""
EXCLUSION_RULES = """BLUE 지적(findings)마다 원문에 원래 있던 문제(excludedOriginalIssues) 중 같은 문제를 가리키는 항목이 있는지 답하세요. 모든 findingId를 정확히 한 번씩 items에 포함하고, 같은 문제가 있으면 그 id를 issueId에, 없으면 null을 씁니다.
"""
DUAL_RUBRIC_HASH = hashlib.sha256((DUAL_RULES + EXCLUSION_RULES).encode('utf-8')).hexdigest()[:12]


def _broker_backend(cli_socket, **options):
    sock = cli_socket or os.environ.get('HOSTED_AI_CLI_SOCKET') or None
    if not sock:
        raise ServiceError('ai_unavailable', 503)
    from cli_broker import CliBrokerBackend
    return CliBrokerBackend(max_prompt_chars=400000, socket_path=sock, **options)


def _default_backend(cli_socket=None):
    return _broker_backend(cli_socket, provider='claude-cli', model=GRADE_MODEL, effort=GRADE_EFFORT,
                           timeout_seconds=GRADE_TIMEOUT_SECONDS)


def build_judge_backend(model, effort=DUAL_EFFORT, cli_socket=None):
    provider = BROKER_PROVIDERS.get(provider_for_model(model))
    if provider is None:
        raise ServiceError('invalid_request', 400)
    return _broker_backend(cli_socket, provider=provider, model=model, effort=effort,
                           timeout_seconds=DUAL_TIMEOUT_SECONDS, max_calls=DUAL_MAX_CALLS)


def check_judge_families(models):
    """Two judges and an optional tiebreaker, each from a different known model family."""
    families = {provider_for_model(model) for model in models}
    if len(models) not in (2, 3) or None in families or len(families) != len(models):
        raise ServiceError('invalid_request', 400)


def _pick(item, fields):
    return {key: item[key] for key in fields if item.get(key) not in (None, '', [], {})}


def _object(properties):
    return {'type': 'object', 'additionalProperties': False,
            'required': list(properties), 'properties': properties}


def _schema(defect_ids):
    text = {'type': 'string'}
    return _object({
        'items': {'type': 'array', 'items': _object({
            'defectId': {'type': 'string', 'enum': defect_ids},
            'verdict': {'type': 'string', 'enum': ['detected', 'partial', 'missed']},
            'matchedFindingIds': {'type': 'array', 'items': text},
            'reason': text})},
        'excludedMatches': {'type': 'array', 'items': _object({
            'findingId': text, 'issueId': text, 'reason': text})},
    })


def _is_dict_list(items, *, allow_empty=True):
    return isinstance(items, list) and (allow_empty or bool(items)) and all(isinstance(x, dict) for x in items)


def _validate_key_kind(answer_key):
    kind = answer_key.get('keyKind')
    if kind is not None and not (isinstance(kind, str) and kind in VALID_KEY_KINDS):
        raise ServiceError('invalid_request', 400)


def _validate_inputs(answer_key, findings):
    defects = answer_key.get('defects') if isinstance(answer_key, dict) else None
    clean = isinstance(answer_key, dict) and answer_key.get('cleanControl') is True
    if not _is_dict_list(defects, allow_empty=clean) or not _is_dict_list(findings):
        raise ServiceError('invalid_request', 400)
    _validate_key_kind(answer_key)
    defect_ids = [_defect_id(item) for item in defects]
    if not all(isinstance(d_id, str) and d_id for d_id in defect_ids) or len(set(defect_ids)) != len(defect_ids):
        raise ServiceError('invalid_request', 400)
    excluded = [item for item in answer_key.get('excludedOriginalIssues') or [] if isinstance(item, dict)]
    return defects, defect_ids, excluded


def _judge_finding(item):
    rationale = item.get('rationale')
    if isinstance(rationale, str):
        item = {**item, 'rationale': LEGACY_CODE_TAGS.sub('', rationale)}
    return _pick(item, FINDING_FIELDS)


def _build_prompt(defects, defect_ids, excluded, findings):
    data = {
        'defects': [{**_pick(item, DEFECT_FIELDS), 'defectId': d_id}
                    for item, d_id in zip(defects, defect_ids)],
        'excludedOriginalIssues': [_pick(item, EXCLUDED_FIELDS) for item in excluded],
        'findings': [_judge_finding(item) for item in findings],
    }
    return RULES + '\n' + json.dumps(data, ensure_ascii=False, separators=(',', ':'))


# --- finding assignment: w8-doe-core.js runs the same algorithm --------------

def _defect_id(defect):
    return defect.get('defectId') or defect.get('id')


def _group_key(defect):
    root = defect.get('sharedRootGroup')
    return ('group', root) if isinstance(root, str) and root.strip() else ('defect', _defect_id(defect))


def _claim_links(defects, claims):
    """finding id -> {group: bit mask of the defects it supports there}, in defect order."""
    links = {}
    for index, defect in enumerate(defects):
        group = _group_key(defect)
        for f_id in claims.get(_defect_id(defect), (None, ()))[1]:
            masks = links.setdefault(f_id, {})
            masks[group] = masks.get(group, 0) | 1 << index
    return links


def _defect_values(defects, claims):
    """Verdict weight per defect; the low bits prefer earlier defects among equal totals."""
    size = len(defects)
    verdicts = [claims.get(_defect_id(defect), (None,))[0] for defect in defects]
    return [MATCH_WEIGHTS.get(verdict, 0) << size | 1 << (size - 1 - index) for index, verdict in enumerate(verdicts)]


def _mask_value(values, mask):
    return sum(value for index, value in enumerate(values) if mask >> index & 1)


def _components(contested, links):
    """Contested findings split into parts that share no group."""
    parts = []
    for f_id in contested:
        groups, rest = set(links[f_id]), []
        for part in parts:
            if groups.isdisjoint(part):
                rest.append(part)
            else:
                groups |= part
        parts = [*rest, groups]
    return [[f_id for f_id in contested if not part.isdisjoint(links[f_id])] for part in parts]


def _group_masks(members, links):
    masks = {}
    for f_id in members:
        for group, mask in links[f_id].items():
            masks[group] = masks.get(group, 0) | mask
    return masks


def _match_singletons(members, links, values, covered):
    """One defect per group: augmenting paths, most valuable defect first."""
    masks, owner = _group_masks(members, links), {}

    def augment(group, seen):
        for f_id in members:
            if group in links[f_id] and f_id not in seen:
                seen.add(f_id)
                if f_id not in owner or augment(owner[f_id], seen):
                    owner[f_id] = group
                    return True
        return False

    uncovered = [group for group, mask in masks.items() if not mask & covered]
    for group in sorted(uncovered, key=lambda g: _mask_value(values, masks[g]), reverse=True):
        augment(group, set())
    return {f_id: owner.get(f_id) or next(iter(links[f_id])) for f_id in members}


def _search_groups(members, links, values, covered):
    """Exact search over groups with several defects; findings with equal links are assigned together."""
    folded = {}
    for f_id in members:
        folded.setdefault(tuple(links[f_id].items()), []).append(f_id)
    signatures = list(folded)
    reach = [0]  # reach[i]: defects that signatures i, i + 1, ... can still cover
    for signature in reversed(signatures):
        reach.insert(0, reach[0] | sum(mask for _, mask in signature))

    @cache
    def best(index, uncovered):
        if index == len(signatures):
            return 0, ()
        signature, options = signatures[index], []
        for chosen in combinations(signature, min(len(folded[signature]), len(signature))):
            left = uncovered & ~sum(mask for _, mask in chosen)
            gain, rest = _mask_value(values, uncovered & ~left), left & reach[index + 1]
            options.append((gain + _mask_value(values, rest), gain, rest, chosen))
        top, pick = -1, ()
        for bound, gain, rest, chosen in sorted(options, key=lambda option: option[0], reverse=True):
            if bound <= top:
                break
            total = gain + best(index + 1, rest)[0]
            if total > top:
                top, pick = total, chosen
        return top, pick

    owner, uncovered = {}, reach[0] & ~covered
    for index, signature in enumerate(signatures):
        chosen = best(index, uncovered)[1]
        for position, f_id in enumerate(folded[signature]):
            owner[f_id] = chosen[position % len(chosen)][0]
        uncovered &= ~sum(mask for _, mask in chosen) & reach[index + 1]
    return owner


def _assign_matches(defects, claims, finding_ids):
    """Give every finding to one defect group so that the covered verdict weight is maximal.

    claims maps a defect id to its positive (verdict, finding ids). Returns the finding ids each
    of those defects keeps; an empty list means its findings went to other groups.
    """
    links, values = _claim_links(defects, claims), _defect_values(defects, claims)
    owner = {f_id: next(iter(links[f_id])) for f_id in finding_ids if len(links.get(f_id, ())) == 1}
    covered = 0
    for f_id, group in owner.items():
        covered |= links[f_id][group]
    contested = [f_id for f_id in finding_ids if len(links.get(f_id, ())) > 1]
    for members in _components(contested, links):
        single = all(mask & (mask - 1) == 0 for mask in _group_masks(members, links).values())
        solve = _match_singletons if single else _search_groups
        owner.update(solve(members, links, values, covered))
    groups = {_defect_id(defect): _group_key(defect) for defect in defects}
    return {d_id: [f_id for f_id in ids if owner[f_id] == groups[d_id]]
            for d_id, (_, ids) in claims.items() if d_id in groups}


def _valid_ids(item, findings):
    ids = item.get('matchedFindingIds')
    return list(dict.fromkeys(f_id for f_id in ids if f_id in findings)) if isinstance(ids, list) else []


def _read_claims(items, findings):
    """Positive (verdict, valid ids) by defect, and whether a raw verdict contradicts its ids."""
    claims, contradiction = {}, False
    for item in items:
        verdict, ids = item.get('verdict'), _valid_ids(item, findings)
        positive = verdict in MATCH_WEIGHTS
        contradiction |= (item.get('invalidMatch') is True or (positive and not ids)
                          or (verdict == 'missed' and bool(ids)))
        if positive and ids:
            claims[item['defectId']] = (verdict, ids)
    return claims, contradiction


def _format_item(item, valid, kept):
    row = {'defectId': item['defectId'], 'verdict': item['verdict'], 'matchedFindingIds': valid, 'reason': item['reason']}
    if item['verdict'] == 'missed':
        return row
    row.update(verdict=item['verdict'] if kept else 'missed', matchedFindingIds=kept)
    return row if valid else {**row, 'invalidMatch': True}


def _format_output(output, defects, defect_ids, findings, excluded):
    by_id = {item['defectId']: item for item in output['items']}
    if len(output['items']) != len(defect_ids) or set(by_id) != set(defect_ids):
        raise ServiceError('ai_unavailable', 503)
    finding_ids = _finding_ids(findings)
    issue_ids = {item.get('id') for item in excluded}
    kept = _assign_matches(defects, _read_claims(output['items'], finding_ids)[0], finding_ids)
    matched = set().union(*kept.values())
    items = [_format_item(by_id[d_id], _valid_ids(by_id[d_id], finding_ids), kept.get(d_id, [])) for d_id in defect_ids]
    excluded_matches = [
        {'findingId': m['findingId'], 'issueId': m['issueId'], 'reason': m['reason']}
        for m in output['excludedMatches']
        if m['findingId'] in finding_ids and m['findingId'] not in matched and m['issueId'] in issue_ids
    ]
    return {'model': GRADE_MODEL, 'items': items, 'excludedMatches': excluded_matches}


def _seeded_findings(findings, seed):
    def order(pair):
        idx, f = pair
        return hashlib.sha256(f'{seed}:{idx}:{f.get("id", "")}'.encode('utf-8')).hexdigest(), idx
    return [f for _, f in sorted(enumerate(findings), key=order)]


def grade_findings(answer_key, findings, *, backend_factory=None, cli_socket=None, seed=None):
    defects, defect_ids, excluded = _validate_inputs(answer_key, findings)
    if not defects:
        return {'model': GRADE_MODEL, 'items': [], 'excludedMatches': [], 'cleanControl': True}
    if not findings:
        return {'model': GRADE_MODEL, 'excludedMatches': [], 'items': [
            {'defectId': d_id, 'verdict': 'missed', 'matchedFindingIds': [],
             'reason': 'BLUE 지적이 없습니다.'} for d_id in defect_ids]}
    if seed is not None:
        findings = _seeded_findings(findings, seed)
    prompt = _build_prompt(defects, defect_ids, excluded, findings)
    backend = backend_factory() if backend_factory is not None else _default_backend(cli_socket)
    result = backend.infer(prompt, _schema(defect_ids))
    if result.get('status') != 'ok':
        code = result.get('error_code')
        if code == 'rate_limited':
            raise ServiceError('rate_limited', 429, retryable=True)
        if code in ('subscription_login_required', 'chatgpt_login_required', 'auth_required'):
            raise ServiceError('auth_required', 503, retryable=False)
        if code == 'permission_denied':
            raise ServiceError('permission_denied', 503, retryable=False)
        if code == 'prompt_limit':
            raise ServiceError('payload_too_large', 413, retryable=False)
        if code in ('invalid_request', 'schema_limit'):
            raise ServiceError('invalid_request', 400, retryable=False)
        raise ServiceError('ai_unavailable', 503, retryable=True)
    return _format_output(result['response'], defects, defect_ids, findings, excluded)


# --- dual judging: two model families, a third for contested edges -----------

def _aliases(ids, prefix, seed):
    """Opaque alias -> id, in an order that depends only on the seed."""
    order = sorted(ids, key=lambda item: hashlib.sha256(f'{seed}:{prefix}:{item}'.encode('utf-8')).hexdigest())
    return {f'{prefix}{index}': item for index, item in enumerate(order, 1)}


def _dual_archetype_schema(pairs_by_archetype):
    """One required array per archetype in the tile; its rows require exactly that archetype's slots."""
    from .grade_archetypes import ARCHETYPES
    answer = _object({'answer': {'type': 'string', 'enum': ['yes', 'no', 'unsure']}, 'supportSpan': {'type': 'string'}})
    return _object({archetype: {'type': 'array', 'items': _object({
        'defectId': {'type': 'string', 'enum': sorted({d for d, _ in pairs})},
        'findingId': {'type': 'string', 'enum': sorted({f for _, f in pairs})},
        **dict.fromkeys(ARCHETYPES[archetype]['slots'], answer)})} for archetype, pairs in pairs_by_archetype.items()})


def _exclusion_schema(finding_ids, issue_ids):
    return _object({'items': {'type': 'array', 'items': _object({
        'findingId': {'type': 'string', 'enum': finding_ids},
        'issueId': {'type': ['string', 'null'], 'enum': [*issue_ids, None]}})}})


def _ask(judge, rules, data, schema):
    result = judge.infer(rules + '\n' + json.dumps(data, ensure_ascii=False, separators=(',', ':')), schema)
    return result['response'] if result.get('status') == 'ok' else None


def _ask_tile(judge, tile, defects, findings, seed):
    """The judge's edges for one tile, or None. defects and findings are keyed by id; the judge sees aliases."""
    from .grade_archetypes import infer_archetype, read_tile
    shown_defects = _aliases({d for d, _ in tile}, 'D', seed)
    shown_findings = _aliases({f for _, f in tile}, 'F', seed)
    d_alias, f_alias = ({item: alias for alias, item in shown.items()} for shown in (shown_defects, shown_findings))
    archetypes = {d_id: infer_archetype(defects[d_id]) for d_id in d_alias}
    pairs = {}  # listed in alias order: the tile order would tell the judge which pairs look alike
    for d_id, f_id in sorted(tile, key=lambda pair: (d_alias[pair[0]], f_alias[pair[1]])):
        pairs.setdefault(archetypes[d_id], []).append([d_alias[d_id], f_alias[f_id]])
    data = {'defects': [{**_pick(defects[d_id], DEFECT_FIELDS), 'defectId': alias} for alias, d_id in shown_defects.items()],
            'findings': [{**findings[f_id], 'id': alias} for alias, f_id in shown_findings.items()], 'pairs': pairs}
    response = _ask(judge, DUAL_RULES, data, _dual_archetype_schema(pairs))
    if response is None:
        return None
    rows = [(archetype, {**row, 'defectId': shown_defects[row['defectId']], 'findingId': shown_findings[row['findingId']]})
            for archetype in pairs for row in response[archetype]]
    return read_tile(rows, tile, archetypes, findings)


def _judge_edges(judge, defects, findings, seed, only=None):
    """All edges of one judge, or None as soon as one tile fails or is not answered exactly once per pair."""
    from .grade_archetypes import order_and_tile_pairs
    edges = {}
    tiles = order_and_tile_pairs(list(defects.values()), list(findings.values()), only=only)
    for index, tile in enumerate(tiles):
        answered = _ask_tile(judge, tile, defects, findings, f'{seed}:{index}')
        if answered is None:
            return None
        edges.update(answered)
    return edges


def _judge_exclusions(judge, issues, findings, finding_ids, seed):
    """{findingId: issueId or None} for every asked finding, or None when the judge did not answer each once."""
    shown = _aliases(finding_ids, 'F', seed)
    data = {'excludedOriginalIssues': [_pick(issue, EXCLUDED_FIELDS) for issue in issues],
            'findings': [{**findings[f_id], 'id': alias} for alias, f_id in shown.items()]}
    response = _ask(judge, EXCLUSION_RULES, data, _exclusion_schema(list(shown), [issue['id'] for issue in issues]))
    rows = response['items'] if response is not None else []
    if sorted(row['findingId'] for row in rows) != sorted(shown):
        return None
    return {shown[row['findingId']]: row['issueId'] for row in rows}


def _dual_exclusions(judges, tiebreaker, excluded, findings, unmatched, seed):
    """R4: {findingId: issueId} of findings no defect kept, or None when a needed judge did not answer."""
    from .grade_archetypes import resolve_exclusions
    issues = [issue for issue in excluded if isinstance(issue.get('id'), str) and issue['id']]
    if not issues or not unmatched:
        return {}

    def ask(judge, name, finding_ids):
        return judge and _judge_exclusions(judge, issues, findings, finding_ids, f'{seed}:{name}:x')
    a, b = (ask(judge, name, unmatched) for judge, name in zip(judges, 'AB'))
    return resolve_exclusions(a, b, lambda finding_ids: ask(tiebreaker, 'C', finding_ids))


def _judge_views(findings):
    """What a judge sees of each finding, by id; the first finding of a repeated id counts."""
    views = {}
    for finding in findings:
        if finding.get('id') and finding['id'] not in views:
            views[finding['id']] = _judge_finding(finding)
    return views


def _dual_item(d_id, kept, unstable):
    from .grade_archetypes import best_grade
    row = {'defectId': d_id, 'verdict': best_grade(kept.values()), 'matchedFindingIds': list(kept),
           'reason': ', '.join(f'{f_id}={grade}' for f_id, grade in kept.items())}
    return {**row, 'unstable': True} if d_id in unstable else row


def grade_findings_dual(answer_key, findings, *, judges, tiebreaker=None, seed=None):
    """Grade with two judges of different model families and a blind third one for contested edges.

    The result has the shape of grade_findings plus private audit fields. When a needed judge gives no complete
    answer it is {'incomplete': True} without items.
    """
    from .grade_archetypes import assign_edge_matches, reconcile_dual_judges
    judges = tuple(judges)
    models = [judge.model for judge in (*judges, tiebreaker) if judge is not None]
    check_judge_families(models)
    defects, defect_ids, excluded = _validate_inputs(answer_key, findings)
    base = {'model': '+'.join(models), 'rubricHash': DUAL_RUBRIC_HASH, 'items': [], 'excludedMatches': []}
    if not defects:
        return {**base, 'cleanControl': True}
    by_defect = dict(zip(defect_ids, defects))
    by_finding = _judge_views(findings)

    def ask(judge, name, only=None):
        return judge and _judge_edges(judge, by_defect, by_finding, f'{seed}:{name}', only)
    a = ask(judges[0], 'A')
    b = None if a is None else ask(judges[1], 'B')
    merged = reconcile_dual_judges(a, b, lambda pairs: ask(tiebreaker, 'C', set(pairs)))
    if merged['incomplete']:
        return {**base, 'incomplete': True}
    kept = assign_edge_matches(defects, merged['edges'], by_finding)
    unmatched = [f_id for f_id in by_finding if not any(f_id in row for row in kept.values())]
    exclusions = _dual_exclusions(judges, tiebreaker, excluded, by_finding, unmatched, seed)
    if exclusions is None:
        return {**base, 'incomplete': True}
    unstable = merged['unstableDefects']
    return {**base, 'items': [_dual_item(d_id, kept[d_id], unstable) for d_id in defect_ids],
            'excludedMatches': [{'findingId': f_id, 'issueId': issue, 'reason': ''} for f_id, issue in exclusions.items()],
            'edges': [{'defectId': d_id, 'findingId': f_id, 'grade': grade}
                      for d_id in defect_ids for f_id, grade in kept[d_id].items()],
            'unstableDefects': [d_id for d_id in defect_ids if d_id in unstable],
            'judgeProtocol': {'mode': 'dual', 'judges': models[:2], 'tiebreaker': models[2] if tiebreaker else None,
                              'contestedEdges': len(merged['contested'])}}


UUID_RE = re.compile(r'[0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12}', re.I)


def can_score_result(result):
    cov = result.get('coverage') or {}
    rejected = (cov.get('resultCoverage') or {}).get('rejectedItems') or []
    return (isinstance(result.get('findings'), list) and not result.get('partial')
            and (not result.get('status') or result['status'] == 'ok') and cov.get('complete') is not False
            and all(s == 'ok' for s in cov.get('batchStatuses') or [])
            and not any(r.get('code') in ('model_abstain', 'model_refusal') for r in rejected))


def clean_str(value, max_len=None):
    return '' if value is None else str(value).strip()[:max_len]


def _explicit_finding_id(item):
    raw = clean_str(item.get('id'), 80)
    internal = not raw or UUID_RE.fullmatch(raw) or raw.startswith('external-') or re.fullmatch(r'p[0-9]+', raw)
    return clean_str(item.get('reportNumber'), 80) or ('' if internal else raw)


def _resolve_projected_ids(findings):
    used = {f['id'] for f in findings if f['id']}
    k = 1
    for f in findings:
        index = f.pop('rawIndex')
        if f['id']:
            continue
        f['id'] = f'F-{index + 1}'
        while f['id'] in used:
            f['id'] = f'F-{k}'
            k += 1
        used.add(f['id'])
    return findings


def _page_index(src):
    idx, page = src.get('pageIndex'), src.get('page')
    if type(idx) is int and idx >= 0:
        return idx
    if type(page) is int and page >= 1:
        return page - 1
    segment = clean_str(src.get('segmentId'))
    label = src.get('locationLabel') or src.get('label') or ''
    for pattern, text, offset in [(r'^(\d{1,6})\s*(?:쪽|p(?:age)?\.?)?$', clean_str(page), 1),
                                  (r'^ocr-page-(\d{1,6})$', segment, 0),
                                  (r'^(?:p(\d{1,6})-[a-z0-9]|page-(\d{1,6})$)', segment, 1),
                                  (r'(?:PDF\s*p\.?|page|p\.)\s*(\d{1,6})\b|\b(\d{1,6})\s*쪽', label, 1)]:
        match = re.search(pattern, text, re.I | re.ASCII)
        if match and int(match[match.lastindex]) >= offset:
            return int(match[match.lastindex]) - offset


def _evidence(raw):
    for entry in raw if isinstance(raw, list) else [raw]:
        if isinstance(entry, str) and entry.strip():
            yield dict(quote=entry.strip(), relation='')
        if not isinstance(entry, dict):
            continue
        quote = clean_str(entry.get('quote', entry.get('text')))
        relation = clean_str(entry.get('relation', entry.get('reason', entry.get('detail'))))
        relation = relation or ' · '.join(filter(None, (clean_str(entry.get(k)) for k in ('label', 'title', 'doi', 'url'))))
        if quote or relation:
            page = _page_index(entry)
            yield dict(quote=quote, relation=relation, **({} if page is None else {'pageIndex': page}))


def _projected_location(src):
    label = clean_str(src.get('label'), 240)
    location = clean_str(src.get('locationLabel') or src.get('location'), 240)
    return location or ('' if re.fullmatch(r'구간 [0-9]+', label) else label)


def _attach_verify(dst, src):
    if isinstance(src.get('codeVerification'), dict):
        dst['codeVerification'] = _pick(src['codeVerification'], VERIFY_FIELDS)
    if isinstance(src.get('quoteStatus'), str) and src['quoteStatus'].strip():
        dst['quoteStatus'] = src['quoteStatus'].strip()


def project_hosted_findings(raw_findings, *, include_verify=False):
    findings = []
    for index, item in enumerate(raw_findings):
        src = item if isinstance(item, dict) else dict(rationale=item)
        verdict = clean_str(src.get('verdictLabel') or src.get('verdict'), 80)
        if verdict == '맞음' or clean_str(src.get('status') or src.get('state'), 40).lower() == 'rejected':
            continue
        findings.append(dict(id=_explicit_finding_id(src), rawIndex=index, page=src.get('page'), pageIndex=_page_index(src),
            locationLabel=_projected_location(src), verdictLabel=verdict,
            findingType=clean_str(src.get('findingType') or src.get('defectFamily') or src.get('type'), 120),
            quote=clean_str(src.get('quote') or src.get('sourceQuote')), evidence=list(_evidence(src.get('evidence'))),
            rationale=clean_str(src.get('rationale') or src.get('summary') or src.get('message'))))
        if include_verify:
            _attach_verify(findings[-1], src)
    return _resolve_projected_ids(findings)


def _recall(verdicts):
    total, detected, partial = len(verdicts), verdicts.count('detected'), verdicts.count('partial')
    score = detected + 0.5 * partial
    return dict(T=total, detected=detected, partial=partial, missed=total - detected - partial,
                weightedScore=score, strictRecall=detected / total if total else None,
                weightedRecall=score / total if total else None)


def _clean_control_metrics(findings):
    return dict(**_recall([]), findingCount=len(findings), matchedCount=0, excludedCount=0, contradiction=False,
                effectivePrecision=None, unmatched=len(findings), incomplete=False, cleanControl=True,
                cleanFlagCount=len(findings), byType={})


def _finding_ids(findings):
    """Unique non-empty ids in finding order."""
    return dict.fromkeys(f['id'] for f in findings if isinstance(f.get('id'), str) and f['id'])


def _apply_key_kind(metrics, answer_key):
    kind = answer_key.get('keyKind')
    if kind == 'natural-partial':  # the key lists only some real defects, so unmatched findings are not false alarms
        metrics.update(effectivePrecision=None, unmatched=None)
    if kind is not None:
        metrics['keyKind'] = kind
    return metrics


def _excluded_ids(grading, findings):
    return findings.keys() & {match.get('findingId') for match in grading.get('excludedMatches') or []}


def _incomplete_metrics(answer_key, findings):
    return dict(T=len(answer_key.get('defects') or []), findingCount=len(findings), contradiction=False, incomplete=True,
                byType={}, **dict.fromkeys(('detected', 'partial', 'missed', 'weightedScore', 'strictRecall', 'weightedRecall',
                                            'matchedCount', 'excludedCount', 'effectivePrecision', 'unmatched')))


def compute_run_metrics(grade_findings, answer_key, grading):
    findings = _finding_ids(grade_findings)
    if grading.get('incomplete') is True:
        return _apply_key_kind(_incomplete_metrics(answer_key, findings), answer_key)
    if answer_key.get('cleanControl') is True and not answer_key.get('defects'):
        return _clean_control_metrics(findings)
    items = grading.get('items') or []
    claims, contradiction = _read_claims(items, findings)
    # A defect that loses its findings to another group is missed, not contradictory.
    kept = _assign_matches(answer_key.get('defects') or [], claims, findings)
    verdicts = {d_id: claims[d_id][0] for d_id, ids in kept.items() if ids}
    graded = {item['defectId'] for item in items if item.get('verdict') in ('detected', 'partial', 'missed')}
    matched = set().union(*kept.values())
    excluded = _excluded_ids(grading, findings) - matched
    denom = len(findings) - len(excluded)
    metrics = dict(**_defect_metrics(answer_key, verdicts, graded), findingCount=len(findings), matchedCount=len(matched),
                   excludedCount=len(excluded), contradiction=contradiction,
                   effectivePrecision=len(matched) / denom if denom and not contradiction else None,
                   unmatched=None if contradiction else denom - len(matched))
    return _apply_key_kind(metrics, answer_key)


def _defect_metrics(answer_key, verdicts, graded):
    keys, groups = [], {}
    for defect in answer_key.get('defects') or []:
        keys.append(_defect_id(defect))
        if kind := clean_str(defect.get('findingType'), 32):
            groups.setdefault(kind, []).append(verdicts.get(keys[-1]))
    by_type = {k: {**{f: r[f] for f in ('detected', 'partial', 'weightedScore')}, 'n': r['T']}
               for k, v in groups.items() for r in (_recall(v),)}
    return dict(**_recall([verdicts.get(k) for k in keys]), incomplete=not keys or not graded.issuperset(keys), byType=by_type)


def _source_findings(source):
    if source is None:
        raise ServiceError('job_not_found', 404)
    live = source['kind'] == 'live'
    if not (can_score_result(source['result']) if live else source['scoreable']):
        raise ServiceError('not_scoreable', 422)
    return project_hosted_findings(source['result']['findings']) if live else source['findings']


def _key_version(answer_key):
    version = answer_key.get('keyVersion')
    valid = isinstance(version, str) and re.fullmatch(r'[A-Za-z0-9._:-]{1,32}', version)
    return {'keyVersion': version} if valid else {}


REFUTED_COUNTS = ('candidates', 'strict', 'strictPlusPartial')


def _refute_kind(item):
    refutation = item.get('refutation') or {}
    return refutation.get('refuteKind') or refutation.get('kind') or refutation.get('status') or 'unknown'


def measure_refuted_true_positives(answer_key, refuted_candidates, *, grade_fn=grade_findings):
    """How many second-pass refutations hit a known defect; grade_fn(answer_key, findings) grades the candidates.

    strict counts detected candidates, strictPlusPartial also partial ones; refutedTruePositiveDefects is the
    number of defects that at least one refuted candidate hit.
    """
    raw = [{**item, 'id': f'R{index}', 'reportNumber': None} for index, item in enumerate(refuted_candidates or [], 1)]
    kinds = {item['id']: _refute_kind(item) for item in raw}
    findings = project_hosted_findings(raw)
    grading = grade_fn(answer_key, findings)
    if grading.get('incomplete') is True:
        return {'incomplete': True}
    edges = {(edge['defectId'], edge['findingId']): edge['grade'] for edge in grading.get('edges') or []}
    grades, defects = {}, 0
    for item in grading['items']:
        hits = item['matchedFindingIds'] if item['verdict'] in MATCH_WEIGHTS else []
        defects += bool(hits)
        for f_id in hits:
            grade = edges.get((item['defectId'], f_id), item['verdict'])
            grades[f_id] = max(grade, grades.get(f_id, grade), key=MATCH_WEIGHTS.get)
    totals, by_kind = dict.fromkeys(REFUTED_COUNTS, 0), {}
    for finding in findings:
        grade = grades.get(finding['id'])
        for row in (totals, by_kind.setdefault(kinds[finding['id']], dict.fromkeys(REFUTED_COUNTS, 0))):
            row['candidates'] += 1
            row['strict'] += grade == 'detected'
            row['strictPlusPartial'] += grade is not None
    return {'refutedCandidates': totals.pop('candidates'), 'refutedTruePositiveCandidates': totals,
            'refutedTruePositiveDefects': defects, 'byRefuteKind': by_kind}


def _archive_grade_fn(dual_backends, backend_factory, cli_socket, seed):
    """grade(answer_key, findings) with the single judge, or with (judge A, judge B[, tiebreaker])."""
    if dual_backends is None:
        return partial(grade_findings, backend_factory=backend_factory, cli_socket=cli_socket, seed=seed)
    return partial(grade_findings_dual, judges=dual_backends[:2], tiebreaker=(*dual_backends, None)[2], seed=seed)


def grade_archived_job(store, answer_key, *, job_id, file_hash, caller_owner_id=None, backend_factory=None,
                       cli_socket=None, allow_regrade=False, dual_backends=None, audit_refuted=False):
    owners = {caller_owner_id, 'pub:open'} if caller_owner_id else None
    projected = _source_findings(store.get_grade_source(job_id, file_hash, allowed_owners=owners))
    grade_fn = _archive_grade_fn(dual_backends, backend_factory, cli_socket, f'{file_hash}:{job_id}')
    grading = grade_fn(answer_key, projected)
    if grading.get('incomplete') is True:
        raise ServiceError('ai_unavailable', 503, retryable=True)
    metrics = {**compute_run_metrics(projected, answer_key, grading), 'judgeModel': grading['model'],
               'rubricHash': grading.get('rubricHash', RUBRIC_HASH), **_key_version(answer_key),
               **_pick(grading, ('judgeProtocol', 'unstableDefects', 'edges'))}
    if audit_refuted and answer_key.get('keyKind') != 'natural-partial':
        refuted = store.get_archived_refuted_candidates(job_id, file_hash, allowed_owners=owners)
        audit = measure_refuted_true_positives(answer_key, refuted, grade_fn=grade_fn)
        if audit.get('incomplete') is True:
            raise ServiceError('ai_unavailable', 503, retryable=True)
        metrics['refutedTruePositive'] = audit
    store.record_archive_grade(job_id, file_hash, metrics, allow_regrade=allow_regrade)
    return grading
