"""Three-stage bias calibration of the dual grading judges.

Stage 1  did        judge x BLUE-family difference in differences, equivalence test (TOST)
Stage 2  styleSwap  the same findings graded before and after a style rewrite
Stage 3  humanGold  exact three-level accuracy against human verdicts

Input is one JSON object with those arrays, plus optional ordinalUnits for the agreement diagnostic:
    did         {paperId, blue: "A"|"B", yA, yB}       y: 1 when that judge credits the defect, else 0
    styleSwap   {paperId, original, swapped}           the same 0/1 credit before and after the rewrite
    humanGold   {paperId, judge, gold[, archetype]}    missed | partial | detected
    ordinalUnits  [[ratingA, ratingB], ...]
"""
from __future__ import annotations

import argparse
import json
import math
import random
import sys
from pathlib import Path
from statistics import NormalDist

_EVAL_DIR = Path(__file__).resolve().parent
for _path in (_EVAL_DIR, _EVAL_DIR.parents[1] / 'app' / 'local'):
    if str(_path) not in sys.path:
        sys.path.insert(0, str(_path))

from agreement_selective import compute_krippendorff_alpha  # noqa: E402
from leak_dependence import mcnemar_exact  # noqa: E402
from stat_exact_core import clopper_pearson_one_sided  # noqa: E402

SCHEMA = 'falsify.judge-calibration.v1'
GRADES = ('missed', 'partial', 'detected')
EQUIVALENCE_MARGIN = 0.05
Z90 = NormalDist().inv_cdf(0.95)
DID_MIN_ARM, DID_MIN_PAPERS = 1000, 30
STYLE_RECOMMENDED_N = 275
GOLD_MIN_PAIRS, GOLD_MIN_PAPERS, GOLD_MIN_LCB, ARCHETYPE_ADVISORY = 150, 30, 0.90, 0.85
BOOTSTRAP_RESAMPLES, BOOTSTRAP_SEED = 2000, 30


# --- paper-clustered interval -------------------------------------------------

def _by_paper(pairs):
    """Sum of values per paper id."""
    sums = {}
    for paper, value in pairs:
        sums[paper] = sums.get(paper, 0.0) + value
    return sums


def _cluster_interval(estimate, influences):
    """(se, ci90) from (paperId, influence) rows; one paper has no between-paper variance to estimate."""
    sums = _by_paper(influences)
    papers = len(sums)
    if papers < 2:
        return None, None
    se = math.sqrt(papers / (papers - 1) * sum(value * value for value in sums.values()))
    return se, [estimate - Z90 * se, estimate + Z90 * se]


def _equivalent(ci90):
    return ci90 is not None and ci90[0] >= -EQUIVALENCE_MARGIN and ci90[1] <= EQUIVALENCE_MARGIN


# --- stage 1 --------------------------------------------------------------------

def evaluate_did_bias(rows):
    """mean(yA - yB | BLUE=A) - mean(yA - yB | BLUE=B): how much each judge favours its own family's findings.

    BLUE families may differ in quality; both judges see that difference, so it cancels inside yA - yB.
    """
    arms = {'A': [], 'B': []}
    for row in rows:
        arms[row['blue']].append((row['paperId'], row['yA'] - row['yB']))
    n_a, n_b = len(arms['A']), len(arms['B'])
    papers = len({row['paperId'] for row in rows})
    out = {'nA': n_a, 'nB': n_b, 'distinctPapers': papers, 'did': None, 'se': None, 'ci90': None,
           'underpowered': min(n_a, n_b) < DID_MIN_ARM or papers < DID_MIN_PAPERS, 'passed': False}
    if not n_a or not n_b:
        return out
    means = {arm: sum(d for _, d in values) / len(values) for arm, values in arms.items()}
    # One list for both arms: a paper's A and B rows add up before squaring, which keeps their covariance.
    influences = [(paper, sign * (d - means[arm]) / len(arms[arm]))
                  for arm, sign in (('A', 1), ('B', -1)) for paper, d in arms[arm]]
    did = means['A'] - means['B']
    se, ci90 = _cluster_interval(did, influences)
    return {**out, 'did': did, 'se': se, 'ci90': ci90, 'passed': not out['underpowered'] and _equivalent(ci90)}


# --- stage 2 --------------------------------------------------------------------

def evaluate_style_swap(rows):
    """Net flip rate (equivalence test) and total flip rate of paired gradings."""
    n = len(rows)
    lost = sum(row['original'] > row['swapped'] for row in rows)
    gained = sum(row['original'] < row['swapped'] for row in rows)
    numerator, denominator = mcnemar_exact(lost, gained)
    out = {'n': n, 'recommendedN': STYLE_RECOMMENDED_N, 'b': lost, 'c': gained, 'netFlipRate': None,
           'totalFlipRate': None, 'se': None, 'ci90': None, 'mcnemarAlarmOnly': {'pValue': numerator / denominator},
           'passed': False}
    if not n:
        return out
    net = (lost - gained) / n
    influences = [(row['paperId'], ((row['original'] > row['swapped']) - (row['original'] < row['swapped']) - net) / n)
                  for row in rows]
    se, ci90 = _cluster_interval(net, influences)
    return {**out, 'netFlipRate': net, 'totalFlipRate': (lost + gained) / n, 'se': se, 'ci90': ci90,
            'passed': _equivalent(ci90)}


# --- stage 3 --------------------------------------------------------------------

def _bootstrap_lcb(rows):
    """5th percentile of accuracy over resampled papers."""
    papers = {}
    for row in rows:
        hits = papers.setdefault(row['paperId'], [0, 0])
        hits[0] += row['judge'] == row['gold']
        hits[1] += 1
    clusters, rng = [papers[paper] for paper in sorted(papers)], random.Random(BOOTSTRAP_SEED)
    rates = []
    for _ in range(BOOTSTRAP_RESAMPLES):
        sample = rng.choices(clusters, k=len(clusters))
        rates.append(sum(hits for hits, _ in sample) / sum(size for _, size in sample))
    return sorted(rates)[int(BOOTSTRAP_RESAMPLES * 0.05)]


def _archetype_rows(rows):
    groups = {}
    for row in rows:
        if row.get('archetype'):
            groups.setdefault(row['archetype'], []).append(row['judge'] == row['gold'])
    return {name: {'n': len(hits), 'accuracy': sum(hits) / len(hits),
                   'meetsAdvisory': sum(hits) / len(hits) >= ARCHETYPE_ADVISORY, 'certified': False}
            for name, hits in sorted(groups.items())}


def _gold_bound(rows, papers, lcb_cp):
    """(status, cluster bootstrap bound or None, bound to test or None)."""
    if papers == len(rows):  # one pre-registered pair per paper: the pairs are independent
        return ('ok', None, lcb_cp) if len(rows) >= GOLD_MIN_PAIRS else ('underpowered', None, None)
    if papers < GOLD_MIN_PAPERS:
        return 'unidentifiable_clusters', None, None
    if len(rows) < GOLD_MIN_PAIRS:
        return 'underpowered', None, None
    lcb_boot = _bootstrap_lcb(rows)
    return 'ok', lcb_boot, min(lcb_cp, lcb_boot)


def evaluate_human_gold(rows):
    """Exact three-level agreement with human verdicts; passes when the 95% lower bound is at least 0.90."""
    confusion = {gold: dict.fromkeys(GRADES, 0) for gold in GRADES}
    for row in rows:
        confusion[row['gold']][row['judge']] += 1
    n, papers = len(rows), len({row['paperId'] for row in rows})
    correct = sum(confusion[grade][grade] for grade in GRADES)
    lcb_cp = clopper_pearson_one_sided(correct, n, alpha=0.05, side='lower') if n else None
    status, lcb_boot, bound = _gold_bound(rows, papers, lcb_cp)
    return {'n': n, 'distinctPapers': papers, 'correct': correct, 'accuracy': correct / n if n else None,
            'status': status, 'lcbClopperPearson': lcb_cp, 'lcbClusterBootstrap': lcb_boot,
            'passed': bound is not None and bound >= GOLD_MIN_LCB,
            'confusion': confusion, 'byArchetype': _archetype_rows(rows)}


# --- diagnostic -----------------------------------------------------------------

def compute_ordinal_alpha_diagnostic(units):
    """Ordinal Krippendorff's alpha. Without any variation in the ratings alpha is undefined, not perfect."""
    result = compute_krippendorff_alpha(units, level='ordinal', categories=list(GRADES))
    if result['expected_disagreement'] == 0:
        result.update(status='unidentifiable', alpha=None, band=None)
    return {**result, 'acceptanceGate': False}


STAGES = {'did': evaluate_did_bias, 'styleSwap': evaluate_style_swap, 'humanGold': evaluate_human_gold}


def calibrate(payload):
    """Report of every stage in the payload; calibrated only when all three are present and pass."""
    report = {name: evaluate(payload[name]) for name, evaluate in STAGES.items() if name in payload}
    calibrated = len(report) == len(STAGES) and all(stage['passed'] for stage in report.values())
    if 'ordinalUnits' in payload:
        report['ordinalAlpha'] = compute_ordinal_alpha_diagnostic(payload['ordinalUnits'])
    return {'schema': SCHEMA, 'calibrated': calibrated, **report}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('input', type=Path, help='calibration rows (JSON)')
    parser.add_argument('--out', type=Path, help='also write the report to this path')
    args = parser.parse_args(argv)
    try:
        report = calibrate(json.loads(args.input.read_text(encoding='utf-8')))
    except (OSError, ValueError, KeyError, TypeError) as error:
        print(f'judge_calibration: invalid input: {type(error).__name__}: {error}', file=sys.stderr)
        return 2
    text = json.dumps(report, indent=2) + '\n'  # ASCII: the alpha labels do not encode on a cp949 console
    sys.stdout.write(text)
    if args.out is not None:
        args.out.write_text(text, encoding='utf-8', newline='\n')
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
