"""Diagnostic gap between recall calibrated on synthetic defects (R_cal) and recall on natural defects.

Observations are JSON rows with findingType|family, surface, difficulty|level, paperId|paperHash and
detected (0|1). Synthetic rows fit a main-effects ridge logistic model over 80 family/surface/level
cells with empirical-Bayes shrinkage; natural rows set the weights. Two targets are reported, each
with bounds in its own denominator. Nothing here is a promotion gate: every report says so.
"""
from __future__ import annotations

import argparse
from collections import Counter
import json
import math
from pathlib import Path
import random
import sys

SCHEMA = 'falsify.calibration-gap.v1'
DIAGNOSTIC = {'diagnosticOnly': True, 'promotionGateEligible': False}
FAMILIES = ('numeric_math', 'method_logic', 'reference_citation', 'visual_other')
SURFACES = ('prose', 'table', 'figure', 'citation', 'supplement')
LEVELS = ('L1', 'L2', 'L3', 'L4')
CELLS = tuple((family, surface, level) for family in FAMILIES for surface in SURFACES for level in LEVELS)
UNKNOWN = 'unknown'
_FAMILY_CODES = {
    'numeric_math': ('D1', 'MATH', 'ALGO'),
    'method_logic': ('D3', 'D5', 'D6', 'OMISSION', 'TERM'),
    'reference_citation': ('D2',),
    'visual_other': ('D4', 'OTHER'),
}
_FAMILY_OF = {code: family for family, codes in _FAMILY_CODES.items() for code in (*codes, family.upper())}
_SURFACE_NAMES = {
    'prose': ('text', 'body', 'abstract', 'methods', 'results', 'discussion'),
    'table': (),
    'figure': ('chart', 'panel', 'caption'),
    'citation': ('reference', 'bibliography', 'uri'),
    'supplement': ('appendix',),
}
_SURFACE_OF = {name: surface for surface, names in _SURFACE_NAMES.items() for name in (surface, *names)}
PARAMETERS = 11
RIDGE = 1.0
STRATUM_PRIOR = 20.0
MIN_STRATUM = 10
MIN_FAMILY = 20
RESAMPLES = 2000
SEED = 30


# --- observations ----------------------------------------------------------

def _first(raw: dict, *names: str) -> str:
    return next((str(raw[name]).strip() for name in names if str(raw.get(name) or '').strip()), '')


def cell_of(raw: dict) -> tuple[str, str, str]:
    """(family4, surface5, level4), with 'unknown' for a value outside the codebook."""
    family, level = _first(raw, 'findingType', 'family').upper(), _first(raw, 'difficulty', 'level').upper()
    family = 'D4' if family.startswith('D4-') else family
    return (_FAMILY_OF.get(family, UNKNOWN), _SURFACE_OF.get(_first(raw, 'surface').lower(), UNKNOWN),
            level if level in LEVELS else UNKNOWN)


def normalize_observation(raw: dict) -> dict:
    paper = _first(raw, 'paperId', 'paperHash')
    if not paper:
        raise ValueError('every observation needs a paperId or paperHash')
    if raw.get('detected') not in (0, 1):
        raise ValueError(f"detected must be 0 or 1: {raw.get('detected')!r}")
    return {'paper': paper, 'cell': cell_of(raw), 'detected': int(raw['detected'])}


def _cell_values(rows, name: str) -> dict:
    """{cell: number} of external weights or paired differences given one row per cell."""
    values = {}
    for row in rows:
        cell = cell_of(row)
        if UNKNOWN in cell or cell in values:
            raise ValueError(f'{name} rows need one known cell each: {cell}')
        values[cell] = float(row[name])
    return values


def _tally(rows) -> tuple[Counter, Counter]:
    """(observations, detections) per cell."""
    return Counter(row['cell'] for row in rows), Counter(row['cell'] for row in rows if row['detected'])


# --- synthetic model -------------------------------------------------------

def _columns(cell) -> list[int]:
    """The design columns that are 1 for this cell: intercept plus each level that is not the reference."""
    family, surface, level = FAMILIES.index(cell[0]), SURFACES.index(cell[1]), LEVELS.index(cell[2])
    return [0] + [base + index for base, index in ((0, family), (3, surface), (7, level)) if index]


_DESIGN = {cell: _columns(cell) for cell in CELLS}


def _solve(matrix: list[list[float]], right: list[float]) -> list[float]:
    """Gaussian elimination with partial pivoting."""
    size = len(right)
    rows = [[*row, value] for row, value in zip(matrix, right)]
    for column in range(size):
        pivot = max(range(column, size), key=lambda index: abs(rows[index][column]))
        rows[column], rows[pivot] = rows[pivot], rows[column]
        for row in rows[column + 1:]:
            factor = row[column] / rows[column][column]
            if factor:
                for index in range(column, size + 1):
                    row[index] -= factor * rows[column][index]
    solution = [0.0] * size
    for index in reversed(range(size)):
        tail = sum(rows[index][other] * solution[other] for other in range(index + 1, size))
        solution[index] = (rows[index][size] - tail) / rows[index][index]
    return solution


def _sigmoid(value: float) -> float:
    return 1 / (1 + math.exp(-value)) if value >= 0 else math.exp(value) / (1 + math.exp(value))


def _probability(beta: list[float], cell) -> float:
    return _sigmoid(sum(beta[column] for column in _DESIGN[cell]))


def _penalized_likelihood(beta: list[float], counts: Counter, hits: Counter) -> float:
    total = -RIDGE / 2 * sum(value * value for value in beta[1:])
    for cell, count in counts.items():
        eta = sum(beta[column] for column in _DESIGN[cell])
        total += hits[cell] * eta - count * (max(eta, 0.0) + math.log1p(math.exp(-abs(eta))))
    return total


def _newton_step(beta: list[float], counts: Counter, hits: Counter) -> list[float]:
    gradient = [0.0] + [-RIDGE * value for value in beta[1:]]
    hessian = [[RIDGE if row == column and row else 0.0 for column in range(PARAMETERS)] for row in range(PARAMETERS)]
    for cell, count in counts.items():
        p, active = _probability(beta, cell), _DESIGN[cell]
        for row in active:
            gradient[row] += hits[cell] - count * p
            for column in active:
                hessian[row][column] += count * p * (1 - p)
    return _solve(hessian, gradient)


def fit_ridge(counts: Counter, hits: Counter) -> list[float]:
    """IRLS for the penalized binomial likelihood; the intercept carries no penalty."""
    mean = sum(hits.values()) / sum(counts.values())
    beta = [math.log(mean / (1 - mean))] + [0.0] * (PARAMETERS - 1)
    level = _penalized_likelihood(beta, counts, hits)
    for _ in range(100):
        step = _newton_step(beta, counts, hits)
        while max(map(abs, step)) >= 1e-9:
            moved = [value + change for value, change in zip(beta, step)]
            reached = _penalized_likelihood(moved, counts, hits)
            if reached >= level - 1e-12 * abs(level):
                break
            step = [change / 2 for change in step]  # a full step can overshoot when cells separate
        else:
            return beta
        beta, level = moved, reached
    raise ValueError('ridge fit did not converge')


def _overdispersion(counts: Counter, hits: Counter, p_hat: dict) -> float:
    """Moment estimate of the within-cell correlation over cells that can show one."""
    cells = [cell for cell, count in counts.items() if count > 1 and 0 < p_hat[cell] < 1]
    denominator = sum(counts[cell] - 1 for cell in cells)
    if denominator <= 0:
        return 0.05
    pearson = sum((hits[cell] - counts[cell] * p_hat[cell]) ** 2 / (counts[cell] * p_hat[cell] * (1 - p_hat[cell]))
                  for cell in cells)
    return max(0.01, min(0.9, (pearson - len(cells)) / denominator))


def fit_synthetic(counts: Counter, hits: Counter) -> dict | None:
    """Model and shrunken recall of all 80 cells, or None without synthetic observations."""
    total, detected = sum(counts.values()), sum(hits.values())
    if not total:
        return None
    if detected in (0, total):
        p_hat = dict.fromkeys(CELLS, float(detected > 0))
        return {'pHat': p_hat, 'rTilde': dict(p_hat), 'rhoHat': 0.01, 'degenerate': 'all_one' if detected else 'all_zero'}
    beta = fit_ridge(counts, hits)
    p_hat = {cell: _probability(beta, cell) for cell in CELLS}
    rho = _overdispersion(counts, hits, p_hat)
    kappa = (1 - rho) / rho
    r_tilde = {cell: (hits[cell] + kappa * p_hat[cell]) / (counts[cell] + kappa) if counts[cell] else p_hat[cell]
               for cell in CELLS}
    return {'pHat': p_hat, 'rTilde': r_tilde, 'rhoHat': rho, 'degenerate': None}


# --- targets ---------------------------------------------------------------

def _effective_size(groups) -> float | None:
    """Kish size of observation weights given as (group weight, observations sharing it equally)."""
    total = sum(weight for weight, _size in groups)
    return total ** 2 / sum(weight ** 2 / size for weight, size in groups) if total else None


def _unsupported(natural: Counter, synthetic: Counter) -> float:
    return sum(count for cell, count in natural.items() if not synthetic[cell]) / sum(natural.values())


def unshrunk_target(natural: Counter, natural_hits: Counter, synthetic: Counter, model: dict | None) -> dict:
    """Recall over the natural cell mix; U is the natural share of cells without synthetic data."""
    total = sum(natural.values())
    recall, unsupported = sum(natural_hits.values()) / total, _unsupported(natural, synthetic)
    supported = [cell for cell in natural if synthetic[cell]]
    base = sum(natural[cell] * model['rTilde'][cell] for cell in supported) / total if supported else 0.0
    estimate = None
    if model:
        estimate = base + sum(natural[cell] * model['pHat'][cell] for cell in natural if not synthetic[cell]) / total
    return {
        'rCalUnshrunk': estimate, 'deltaHatUnshrunk': None if estimate is None else estimate - recall,
        'unsupportedMass': unsupported, 'worstCaseRecallBounds': [base, base + unsupported],
        'worstCaseGapBounds': [base - recall, base + unsupported - recall],
        'nEffCell': _effective_size([(natural[cell] / total, synthetic[cell]) for cell in supported]),
    }


def _stratum(cell, scheme: str) -> str:
    surface = 'table_figure' if cell[1] in ('table', 'figure') else 'text'
    level = 'L1-L2' if cell[2] in ('L1', 'L2') else 'L3-L4'
    return {'level_surface': f'{level}|{surface}', 'surface': surface, 'overall': 'overall'}[scheme]


def _strata(scheme: str) -> dict[str, list]:
    strata: dict[str, list] = {}
    for cell in CELLS:
        strata.setdefault(_stratum(cell, scheme), []).append(cell)
    return strata


def choose_scheme(natural: Counter) -> str:
    """The finest stratification whose every stratum holds MIN_STRATUM natural defects."""
    for scheme in ('level_surface', 'surface'):
        if all(sum(natural[cell] for cell in cells) >= MIN_STRATUM for cells in _strata(scheme).values()):
            return scheme
    return 'overall'


def _stratum_recall(cells, natural: Counter, synthetic: Counter, model: dict) -> float:
    """Synthetic-weighted EB recall; without synthetic data the ridge prediction over the natural mix."""
    for counts, values in ((synthetic, model['rTilde']), (natural, model['pHat'])):
        size = sum(counts[cell] for cell in cells)
        if size:
            return sum(counts[cell] * values[cell] for cell in cells) / size
    return sum(model['pHat'][cell] for cell in cells) / len(cells)


def shrunk_target(natural: Counter, natural_hits: Counter, synthetic: Counter, model: dict, scheme: str) -> dict:
    """Recall over strata whose natural weights are shrunk toward the synthetic mix."""
    n_nat, n_syn = sum(natural.values()), sum(synthetic.values())
    rows = []
    for name, cells in _strata(scheme).items():
        nat, syn = (sum(counts[cell] for cell in cells) for counts in (natural, synthetic))
        rows.append({'stratum': name, 'nNat': nat, 'nSyn': syn,
                     'weight': (nat + STRATUM_PRIOR * syn / n_syn) / (n_nat + STRATUM_PRIOR),
                     'rTilde': _stratum_recall(cells, natural, synthetic, model)})
    base = sum(row['weight'] * row['rTilde'] for row in rows if row['nSyn'])
    estimate = base + sum(row['weight'] * row['rTilde'] for row in rows if not row['nSyn'])
    return {
        'rCalShrunk': estimate, 'deltaHatShrunk': estimate - sum(natural_hits.values()) / n_nat,
        'shrunkRecallBounds': [base, base + sum(row['weight'] for row in rows if not row['nSyn'])],
        'nEff': _effective_size([(row['weight'], row['nSyn']) for row in rows if row['nSyn']]),
        'stratification': scheme, 'strata': rows,
    }


def _external_difference(natural: Counter, natural_hits: Counter, model: dict, weights: dict) -> float:
    """Natural residual mean plus the model recall under the fixed external cell weights."""
    residual = sum(natural_hits[cell] - natural[cell] * model['rTilde'][cell] for cell in natural)
    return residual / sum(natural.values()) + sum(weight * model['rTilde'][cell] for cell, weight in weights.items())


# --- paper-clustered bootstrap ---------------------------------------------

def _by_paper(rows) -> dict[str, list]:
    papers: dict[str, list] = {}
    for row in rows:
        papers.setdefault(row['paper'], []).append(row)
    return dict(sorted(papers.items()))


def _redraw(natural: dict, synthetic: dict, rng: random.Random) -> tuple[list, list]:
    """Papers drawn with replacement in each arm; a paper in both arms keeps one multiplicity."""
    drawn = rng.choices(list(natural), k=len(natural))
    alone = [paper for paper in synthetic if paper not in natural]
    others = [paper for paper in drawn if paper in synthetic] + (rng.choices(alone, k=len(alone)) if alone else [])
    return [row for paper in drawn for row in natural[paper]], [row for paper in others for row in synthetic[paper]]


def _replicate(natural_rows, synthetic_rows, scheme: str, weights: dict | None) -> dict:
    """Every bootstrapped statistic, with weights, ridge and shrinkage refitted on one draw."""
    (natural, natural_hits), (synthetic, hits) = _tally(natural_rows), _tally(synthetic_rows)
    values = {'rHatNatCi95': sum(natural_hits.values()) / sum(natural.values())}
    model = fit_synthetic(synthetic, hits)
    if model:
        values['deltaHatShrunkCi95'] = shrunk_target(natural, natural_hits, synthetic, model, scheme)['deltaHatShrunk']
        values['deltaHatUnshrunkCi95'] = unshrunk_target(natural, natural_hits, synthetic, model)['deltaHatUnshrunk']
        if weights is not None:
            values['thetaHatDiffCi95'] = _external_difference(natural, natural_hits, model, weights)
    return values


def _interval(values: list[float]) -> list[float] | None:
    if not values:
        return None
    values = sorted(values)
    return [values[round(len(values) * 0.025)], values[max(0, round(len(values) * 0.975) - 1)]]


def bootstrap_ci95(natural_rows, synthetic_rows, scheme: str, *, weights=None, resamples=RESAMPLES, seed=SEED) -> dict:
    """Percentile intervals; an arm with fewer than two papers gives none for what depends on it."""
    names = ('rHatNatCi95', 'deltaHatShrunkCi95', 'deltaHatUnshrunkCi95', 'thetaHatDiffCi95')
    natural, synthetic = _by_paper(natural_rows), _by_paper(synthetic_rows)
    if len(natural) < 2:
        return dict.fromkeys(names)
    rng, draws = random.Random(seed), []
    for _ in range(resamples):
        rows, others = _redraw(natural, synthetic, rng)
        draws.append(_replicate(rows, others if len(synthetic) > 1 else [], scheme, weights))
    return {name: _interval([draw[name] for draw in draws if name in draw]) for name in names}


# --- report ----------------------------------------------------------------

def _paired_bounds(natural: Counter, synthetic: Counter, diffs: dict) -> list[float]:
    supported = [cell for cell in natural if synthetic[cell]]
    if any(not -1 <= value <= 1 for value in diffs.values()) or set(supported) - set(diffs):
        raise ValueError('paired diffs must lie in [-1, 1] and cover every natural cell with synthetic data')
    base = sum(natural[cell] * diffs[cell] for cell in supported) / sum(natural.values())
    unsupported = _unsupported(natural, synthetic)
    return [base - unsupported, base + unsupported]


def _checked_weights(rows) -> dict:
    weights = _cell_values(rows, 'weight')
    if any(not value >= 0 for value in weights.values()) or not abs(sum(weights.values()) - 1) <= 1e-6:
        raise ValueError('external weights must be >= 0 and sum to 1')
    return weights


def _family_marginals(natural: Counter, natural_hits: Counter, synthetic: Counter, model: dict | None) -> dict:
    marginals = {}
    for family in FAMILIES:
        counts, hits = (Counter({cell: n for cell, n in table.items() if cell[0] == family}) for table in (natural, natural_hits))
        size = sum(counts.values())
        if size >= MIN_FAMILY:
            marginals[family] = {'nNat': size, 'rHatNat': sum(hits.values()) / size,
                                 **unshrunk_target(counts, hits, synthetic, model)}
    return marginals


def _cell_table(natural: Counter, synthetic: Counter, model: dict | None) -> list[dict]:
    return [{'family': cell[0], 'surface': cell[1], 'level': cell[2], 'nNat': natural[cell], 'nSyn': synthetic[cell],
             'supported': synthetic[cell] > 0, 'pHat': model and model['pHat'][cell], 'rTilde': model and model['rTilde'][cell]}
            for cell in CELLS]


def _suppressed_shrunk(target: dict, n_syn: int) -> tuple[dict, str | None]:
    if target['nEff'] is not None and target['nEff'] >= 0.5 * n_syn:
        return target, None
    hidden = dict.fromkeys(('rCalShrunk', 'deltaHatShrunk', 'shrunkRecallBounds'))  # equal bounds would print the estimate
    return {**target, **hidden}, 'low_effective_sample_size'


_NO_UNSHRUNK = dict.fromkeys(('rCalUnshrunk', 'deltaHatUnshrunk', 'unsupportedMass', 'worstCaseRecallBounds',
                              'worstCaseGapBounds', 'nEffCell'))
_NO_SHRUNK = {**dict.fromkeys(('rCalShrunk', 'deltaHatShrunk', 'shrunkRecallBounds', 'nEff', 'stratification')), 'strata': []}


def _external_report(natural: Counter, natural_hits: Counter, synthetic: Counter, model: dict | None, weights: dict) -> dict:
    ready = model and natural
    return {'thetaHatDiff': _external_difference(natural, natural_hits, model, weights) if ready else None,
            'externalUnsupportedMass': sum(weight for cell, weight in weights.items() if not synthetic[cell]),
            'unsupportedPredictionSource': 'main_effects_ridge',
            'ciCondition': 'conditional_on_fixed_external_weights'}


def _targets(natural: Counter, natural_hits: Counter, synthetic: Counter, model: dict | None) -> tuple[dict, dict, str | None]:
    """(unshrunk target, shrunk target, why something is suppressed)."""
    unshrunk = unshrunk_target(natural, natural_hits, synthetic, model) if natural else dict(_NO_UNSHRUNK)
    if not model:
        return unshrunk, dict(_NO_SHRUNK), 'no_synthetic_data'
    if not natural:
        return unshrunk, dict(_NO_SHRUNK), 'no_natural_data'
    target = shrunk_target(natural, natural_hits, synthetic, model, choose_scheme(natural))
    return unshrunk, *_suppressed_shrunk(target, sum(synthetic.values()))


def _known_rows(raw_rows) -> tuple[list[dict], int, float]:
    """(observations in the codebook, how many are not, their share)."""
    rows = [normalize_observation(row) for row in raw_rows]
    known = [row for row in rows if UNKNOWN not in row['cell']]
    unknown = len(rows) - len(known)
    return known, unknown, unknown / len(rows) if rows else 0.0


def estimate_calibration_gap(natural, synthetic, *, paired_diffs=None, external_weights=None,
                             resamples: int = RESAMPLES, seed: int = SEED) -> dict:
    """Diagnostic report over raw natural and synthetic observations."""
    natural_rows, natural_unknown, natural_mass = _known_rows(natural)
    synthetic_rows, synthetic_unknown, synthetic_mass = _known_rows(synthetic)
    (nat, nat_hits), (syn, hits) = _tally(natural_rows), _tally(synthetic_rows)
    model = fit_synthetic(syn, hits)
    weights = None if external_weights is None else _checked_weights(external_weights)
    unshrunk, shrunk, reason = _targets(nat, nat_hits, syn, model)
    intervals = bootstrap_ci95(natural_rows, synthetic_rows, choose_scheme(nat), weights=weights,
                               resamples=resamples, seed=seed)
    theta_interval = intervals.pop('thetaHatDiffCi95')
    if shrunk['deltaHatShrunk'] is None:
        intervals['deltaHatShrunkCi95'] = None
    report = {
        'schema': SCHEMA, **DIAGNOSTIC, 'nNat': len(natural_rows), 'nSyn': len(synthetic_rows),
        'unknownCount': {'natural': natural_unknown, 'synthetic': synthetic_unknown},
        'excludedUnknownMass': {'natural': natural_mass, 'synthetic': synthetic_mass},
        'rHatNat': sum(nat_hits.values()) / len(natural_rows) if nat else None,
        'suppressedReason': reason, 'degenerateSynthetic': model and model['degenerate'], 'rhoHat': model and model['rhoHat'],
        'unshrunkNaturalTarget': unshrunk, 'shrunkStratumTarget': shrunk, **intervals,
        'marginalByFamily': _family_marginals(nat, nat_hits, syn, model), 'cells': _cell_table(nat, syn, model),
    }
    if paired_diffs is not None:
        diffs = _cell_values(paired_diffs, 'diff')
        report['worstCasePairedDiffBounds'] = _paired_bounds(nat, syn, diffs) if nat else None
    if weights is not None:
        report['externalWeightTarget'] = {**_external_report(nat, nat_hits, syn, model, weights), 'thetaHatDiffCi95': theta_interval}
    return report


# --- command line ----------------------------------------------------------

def _load_rows(path: Path) -> list[dict]:
    text = path.read_text(encoding='utf-8-sig').strip()
    return json.loads(text) if text.startswith('[') else [json.loads(line) for line in text.splitlines() if line.strip()]


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('--natural', type=Path, required=True, help='JSON array or JSONL of natural observations')
    parser.add_argument('--synthetic', type=Path, required=True, help='JSON array or JSONL of synthetic observations')
    parser.add_argument('--paired-diffs', type=Path, help='rows of family, surface, level, diff')
    parser.add_argument('--external-weights', type=Path, help='rows of family, surface, level, weight; omitted cells weigh 0')
    parser.add_argument('--out', type=Path)
    args = parser.parse_args(argv)
    try:
        options = {name: _load_rows(path) for name, path in (('paired_diffs', args.paired_diffs),
                                                             ('external_weights', args.external_weights)) if path}
        report = estimate_calibration_gap(_load_rows(args.natural), _load_rows(args.synthetic), **options)
        text = json.dumps(report, ensure_ascii=False, indent=2)
        if args.out:
            args.out.write_text(text + '\n', encoding='utf-8', newline='\n')
    except (ValueError, OSError) as exc:
        print(f'calibration-gap: {exc}', file=sys.stderr)
        return 2
    print(text)
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
