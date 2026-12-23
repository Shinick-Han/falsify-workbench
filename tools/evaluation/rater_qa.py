"""Quality checks on the people who judge: qualification, sentinels, double rating, and the refutation audit.

Every command reads JSON files and prints one JSON object.
"""
from __future__ import annotations

import argparse
from collections import Counter
from itertools import product
import math
from pathlib import Path
import random
import sys

_EVAL_DIR = Path(__file__).resolve().parent
for _path in (_EVAL_DIR, _EVAL_DIR.parents[1] / 'app' / 'local'):
    if str(_path) not in sys.path:
        sys.path.insert(0, str(_path))

import adjudication_loop as loop  # noqa: E402
import adjudication_swap as swap  # noqa: E402
from agreement_selective import compute_krippendorff_alpha  # noqa: E402
from stat_exact_core import clopper_pearson_one_sided  # noqa: E402

SCHEMA = 'falsify.rater-qa.v1'
QUALIFICATION_ITEMS = 100
QUALIFICATION_ERRORS = 4


# --- qualification ----------------------------------------------------------

def evaluate_qualification(responses: dict, gold: dict) -> dict:
    """responses {itemId: answer}, gold {itemId: {answer, questionKind}}: 100 items, at most 4 wrong.

    A missing answer or cannot_tell is wrong, because every gold item has an answer.
    """
    if len(gold) != QUALIFICATION_ITEMS:
        raise swap.AdjudicationError('qualification_needs_100_items', 2)
    asked, right = Counter(), Counter()
    for item_id, item in gold.items():
        asked[item['questionKind']] += 1
        right[item['questionKind']] += responses.get(item_id) == item['answer']
    correct = sum(right.values())
    return {'n': len(gold), 'errors': len(gold) - correct, 'accuracy': correct / len(gold),
            'lcb95': clopper_pearson_one_sided(correct, len(gold)),
            'passed': len(gold) - correct <= QUALIFICATION_ERRORS,
            'byKind': {kind: {'n': n, 'correct': right[kind], 'accuracy': right[kind] / n}
                       for kind, n in sorted(asked.items())}}


# --- sequential test --------------------------------------------------------

def _sprt(successes: list[bool], p0: float, p1: float, alpha: float, beta: float) -> dict:
    """Wald's test of success rate p0 against a worse p1; it stops at the first limit it reaches."""
    upper, lower = math.log((1 - beta) / alpha), math.log(beta / (1 - alpha))
    hit, miss = math.log(p1 / p0), math.log((1 - p1) / (1 - p0))
    llr, used, decision = 0.0, 0, 'continue'
    for success in successes:
        llr += hit if success else miss
        used += 1
        if llr >= upper or llr <= lower:
            decision = 'alert_degraded' if llr >= upper else 'pass'
            break
    return {'decision': decision, 'llr': llr, 'used': used, 'upper': upper, 'lower': lower}


def sentinel_outcomes(verdicts, sampling_meta) -> list[dict]:
    """The judged sentinels of one batch in packet order."""
    decided = loop._human_verdicts(verdicts)
    return [{'correct': decided[item_id]['verdict'] == item['sentinelExpected'], 'recycled': item.get('recycled', False)}
            for item_id, item in sampling_meta['items'].items() if item['isSentinel'] and item_id in decided]


def sentinel_sprt(outcomes: list[dict], *, p0=0.95, p1=0.80, alpha=0.05, beta=0.20) -> dict:
    """outcomes [{correct, recycled?}] in answer order. A rater may remember a recycled sentinel, so it does not count."""
    fresh = [row['correct'] for row in outcomes if not row.get('recycled')]
    return {**_sprt(fresh, p0, p1, alpha, beta), 'recycledSkipped': len(outcomes) - len(fresh)}


# --- double rating ----------------------------------------------------------

def _kappa(pairs: list[tuple[str, str]]) -> float | None:
    """Cohen's kappa; None when chance agreement is certain."""
    n = len(pairs)
    left, right = Counter(a for a, _ in pairs), Counter(b for _, b in pairs)
    chance = sum(left[name] * right[name] for name in left)
    if chance == n * n:
        return None
    agreed = sum(a == b for a, b in pairs)
    return (agreed * n - chance) / (n * n - chance)


def _category_agreement(pairs: list[tuple[str, str]]) -> dict:
    """Positive and negative agreement of each category."""
    found = {}
    for name in sorted({value for pair in pairs for value in pair}):
        both = sum(a == b == name for a, b in pairs)
        one = sum((a == name) != (b == name) for a, b in pairs)
        neither = len(pairs) - both - one
        found[name] = {'positive': 2 * both / (2 * both + one),
                       'negative': 2 * neither / (2 * neither + one) if neither or one else None}
    return found


def _bootstrap_lcb(papers: list[list[tuple[str, str]]], seed: int, resamples: int) -> float | None:
    """One-sided 95% lower limit of kappa over whole papers; None when the resamples cannot give one."""
    if len(papers) < 2:
        return None
    rng = random.Random(seed)
    draws = [_kappa([pair for paper in rng.choices(papers, k=len(papers)) for pair in paper]) for _ in range(resamples)]
    # A resample without a kappa ranks lowest, so dropping it cannot raise the limit.
    ranked = sorted(-math.inf if value is None else value for value in draws)
    limit = ranked[int(0.05 * resamples)]
    return None if limit == -math.inf else limit


def evaluate_double_rating(records: list[dict], *, min_n=100, min_kappa=0.75, min_lcb=0.60, seed=30,
                           resamples=1000) -> dict:
    """records [{paperHash, ratings: [first rater, second rater]}]."""
    pairs = [tuple(row['ratings']) for row in records]
    papers: dict[str, list] = {}
    for row, pair in zip(records, pairs):
        papers.setdefault(row['paperHash'], []).append(pair)
    kappa = _kappa(pairs) if pairs else None
    lcb = None if kappa is None else _bootstrap_lcb(list(papers.values()), seed, resamples)
    identified = lcb is not None
    status = 'unidentifiable' if not identified else 'ok' if len(pairs) >= min_n else 'insufficient_n'
    return {'n': len(pairs), 'papers': len(papers), 'status': status, 'kappa': kappa if identified else None, 'kappaLcb95': lcb,
            'alpha': compute_krippendorff_alpha([list(pair) for pair in pairs], level='nominal')['alpha'],
            'rawAgreement': sum(a == b for a, b in pairs) / len(pairs) if pairs else None,
            'byCategory': _category_agreement(pairs),
            'passed': status == 'ok' and kappa >= min_kappa and lcb >= min_lcb}


# --- sensitivity and refutation audit ---------------------------------------

def rogan_gladen_sensitivity(observed_precision: float, *, sens_range=(0.85, 0.98), spec_range=(0.90, 0.99)) -> dict:
    """The real share if raters had these sensitivities and specificities: a band of scenarios, not an interval."""
    if min(sens_range) + min(spec_range) <= 1:
        raise swap.AdjudicationError('rater_no_better_than_chance', 2)
    # The corrected share is monotone in each rate, so its extremes are at the corners.
    corners = [min(1.0, max(0.0, (observed_precision + spec - 1) / (sens + spec - 1)))
               for sens, spec in product(sens_range, spec_range)]
    return {'kind': 'sensitivity_band', 'observed': observed_precision, 'low': min(corners), 'high': max(corners)}


def audited_refutations(verdicts, sampling_meta) -> dict[str, list[bool]]:
    """{refuteKind: [was the refutation wrong?]} over the judged auto-refuted items of the probability queue."""
    decided, found = loop._human_verdicts(verdicts), {}
    for item_id, item in sampling_meta['items'].items():
        if item_id in decided and item.get('autoRefuted') and loop._queue(item) == 'probability':
            found.setdefault(item.get('refuteKind') or 'unknown', []).append(decided[item_id]['verdict'] != loop.FALSE_POSITIVE)
    return found


def evaluate_refutation_audit(audited_by_kind: dict[str, list[bool]], *, max_fp_ub=0.05) -> dict:
    """{refuteKind: [was the refutation wrong?]} in audit order.

    A kind passes on the exact 95% upper limit of its error rate. The sequential test (2% against 10%) is the
    early alarm while the audit is still running.
    """
    kinds = {}
    for kind, wrong in sorted(audited_by_kind.items()):
        upper = clopper_pearson_one_sided(sum(wrong), len(wrong), side='upper') if wrong else 1.0
        kinds[kind] = {'n': len(wrong), 'wrong': sum(wrong), 'ucb95': upper, 'passed': upper <= max_fp_ub,
                       'sprt': _sprt([not flag for flag in wrong], 0.98, 0.90, 0.05, 0.20)}
    return {'byKind': kinds, 'passed': bool(kinds) and all(row['passed'] for row in kinds.values())}


# --- CLI --------------------------------------------------------------------

def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description='Quality checks on human raters.')
    sub = parser.add_subparsers(dest='command', required=True)

    def command(name, handler, *files):
        cmd = sub.add_parser(name)
        cmd.set_defaults(handler=lambda args: handler(*(swap._load_json(getattr(args, flag)) for flag in files)))
        for flag in files:
            cmd.add_argument(f'--{flag}', type=Path, required=True)
        return cmd

    command('qualification', evaluate_qualification, 'responses', 'gold')
    command('sentinel-sprt', lambda verdicts, meta: sentinel_sprt(sentinel_outcomes(verdicts, meta)), 'verdicts', 'meta')
    command('double-rating', evaluate_double_rating, 'records')
    command('refutation-audit', lambda verdicts, meta: evaluate_refutation_audit(audited_refutations(verdicts, meta)),
            'verdicts', 'meta')
    band = command('rogan-gladen', None)
    band.set_defaults(handler=lambda args: rogan_gladen_sensitivity(args.observed))
    band.add_argument('--observed', type=float, required=True)
    return parser


def main(argv: list[str] | None = None) -> int:
    args = _build_parser().parse_args(argv)
    try:
        swap._emit({'ok': True, 'command': args.command, 'schema': SCHEMA, **args.handler(args)})
        return 0
    except swap.AdjudicationError as error:
        swap._emit(swap._error_payload(args.command, error.code, error.exit_code))
        return error.exit_code


if __name__ == '__main__':
    raise SystemExit(main())
