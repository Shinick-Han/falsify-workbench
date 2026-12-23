"""Certified statistics in exact rational arithmetic, Python standard library only.

Real-valued functions return a QInterval that encloses the true value: lower ends round down, upper ends
round up. A verdict is INCONSISTENT only when the enclosures are disjoint and CONSISTENT only with a witness.
"""
from dataclasses import dataclass
from fractions import Fraction
from functools import lru_cache
import math

PRECISION_BITS = (128, 256, 512)
MAX_TERMS = 10_000
MAX_FISHER_STATES = 50_000
MAX_BIT_OPS = 2_000_000
CONSISTENT, INCONSISTENT, NOT_EVALUABLE = 'CONSISTENT', 'INCONSISTENT', 'NOT_EVALUABLE'
HALF = Fraction(1, 2)
SIGNED_KINDS = ('z', 't', 'r')
_GUARD_BITS = 24
_BLOCK_BITS = 4096


class BudgetExceeded(ArithmeticError):
    """The precision ladder or a work budget ended before the value was separated."""


class NotEvaluableError(ValueError):
    """The inputs do not define the requested quantity."""


def _down(q, bits):
    """Largest dyadic with this many significant bits that is <= q; short fractions stay exact."""
    num, den = q.numerator, q.denominator
    if num.bit_length() + den.bit_length() <= bits:
        return q
    return _ratio_down(num, den, bits)


def _ratio_down(num, den, bits):
    shift = bits - num.bit_length() + den.bit_length()
    if shift >= 0:
        return Fraction((num << shift) // den, 1 << shift)
    return Fraction((num // (den << -shift)) << -shift)


def _up(q, bits):
    return -_down(-q, bits)


def _reaches(lo, lo_closed, hi, hi_closed):
    return lo < hi or (lo == hi and lo_closed and hi_closed)


@dataclass(frozen=True)
class QInterval:
    """Interval with rational ends; an end may also be +/-math.inf. Products are closed enclosures."""
    lo: Fraction
    hi: Fraction
    lo_closed: bool = True
    hi_closed: bool = True

    def __post_init__(self):
        for name in ('lo', 'hi'):
            value = getattr(self, name)
            if value not in (math.inf, -math.inf):
                object.__setattr__(self, name, Fraction(value))
        if self.lo > self.hi:
            raise ValueError('interval ends are reversed')

    def contains(self, x):
        return _reaches(self.lo, self.lo_closed, x, True) and _reaches(x, True, self.hi, self.hi_closed)

    def meets(self, other):
        return (_reaches(self.lo, self.lo_closed, other.hi, other.hi_closed)
                and _reaches(other.lo, other.lo_closed, self.hi, self.hi_closed))

    def holds(self, other):
        return self.contains(other.lo) and self.contains(other.hi)

    @property
    def width(self):
        return self.hi - self.lo

    def __neg__(self):
        return QInterval(-self.hi, -self.lo, self.hi_closed, self.lo_closed)

    def __add__(self, other):
        other = as_interval(other)
        return QInterval(self.lo + other.lo, self.hi + other.hi,
                         self.lo_closed and other.lo_closed, self.hi_closed and other.hi_closed)

    def __sub__(self, other):
        return self + -as_interval(other)

    def __rsub__(self, other):
        return as_interval(other) - self

    def __mul__(self, other):
        other = as_interval(other)
        ends = [x * y for x in (self.lo, self.hi) for y in (other.lo, other.hi)]
        return QInterval(min(ends), max(ends))

    def __truediv__(self, other):
        other = as_interval(other)
        if other.lo <= 0 <= other.hi:
            raise ZeroDivisionError('interval division by zero')
        return self * QInterval(1 / other.hi, 1 / other.lo)

    def __rtruediv__(self, other):
        return as_interval(other) / self

    __radd__, __rmul__ = __add__, __mul__


def as_interval(x):
    return x if isinstance(x, QInterval) else QInterval(x, x)


def _outward(iv, bits):
    return QInterval(_down(iv.lo, bits), _up(iv.hi, bits))


# --- elementary functions -------------------------------------------------------------------------

def _sqrt_down(q, bits):
    k = bits + max(0, (q.denominator.bit_length() - q.numerator.bit_length()) // 2 + 1)
    return math.isqrt((q.numerator << 2 * k) // q.denominator), k


def sqrt_iv(x, bits=PRECISION_BITS[0]):
    x = as_interval(x)
    if x.lo < 0:
        raise NotEvaluableError('square root of a negative number')
    root, k = _sqrt_down(x.lo, bits)
    low = Fraction(root, 1 << k)
    root, k = _sqrt_down(x.hi, bits)
    high = Fraction(root, 1 << k)
    return QInterval(low, high if high * high == x.hi else Fraction(root + 1, 1 << k))


def _pow_iv(iv, k, bits):
    """iv ** k for a non-negative interval and integer k >= 0."""
    result, base = as_interval(1), iv
    while k:
        if k & 1:
            result = _outward(result * base, bits)
        k >>= 1
        if k:
            base = _outward(base * base, bits)
    return result


def _exp_point(x, bits):
    if x < 0:
        inverse = _exp_point(-x, bits)
        return _outward(1 / inverse, bits)
    halvings = int(x).bit_length() + 1
    work = bits + halvings + _GUARD_BITS
    r = _outward(as_interval(x / (1 << halvings)), work)
    term = total = as_interval(1)
    k = 0
    while term.hi > Fraction(1, 1 << work):
        k += 1
        term = _outward(term * r * Fraction(1, k), work)
        total = total + term
    # r <= 1/2, so every later term together is at most the last one added.
    return _outward(_pow_iv(QInterval(total.lo, total.hi + term.hi), 1 << halvings, work), bits)


def exp_iv(x, bits=PRECISION_BITS[0]):
    x = as_interval(x)
    return QInterval(_exp_point(x.lo, bits).lo, _exp_point(x.hi, bits).hi)


def _atanh_iv(z, bits):
    """atanh of an exact 0 <= z < 1."""
    work, square = bits + _GUARD_BITS, z * z
    power, total, k = as_interval(z), as_interval(0), 1
    while power.hi > Fraction(1, 1 << work):
        total = _outward(total + power * Fraction(1, k), work)
        power = _outward(power * square, work)
        k += 2
    return QInterval(total.lo, total.hi + power.hi / (k * (1 - square)))


def _ln_point(x, bits):
    k = x.numerator.bit_length() - x.denominator.bit_length()
    y = x / Fraction(2) ** k
    z = (y - 1) / (y + 1)
    part = _atanh_iv(abs(z), bits + _GUARD_BITS)
    return (part if z >= 0 else -part) * 2 + _atanh_iv(Fraction(1, 3), bits + _GUARD_BITS) * (2 * k)


def ln_iv(x, bits=PRECISION_BITS[0]):
    x = as_interval(x)
    if x.lo <= 0:
        raise NotEvaluableError('logarithm of a non-positive number')
    return _outward(QInterval(_ln_point(x.lo, bits).lo, _ln_point(x.hi, bits).hi), bits)


def _atan_inverse(q, bits):
    """atan(1/q): the partial sums of the alternating series bracket the value."""
    total, k, sign = Fraction(0), 0, 1
    while True:
        term = Fraction(1, (2 * k + 1) * q ** (2 * k + 1))
        if term < Fraction(1, 1 << bits):
            return QInterval(min(total, total + sign * term), max(total, total + sign * term))
        total += sign * term
        k, sign = k + 1, -sign


@lru_cache(maxsize=16)
def pi_iv(bits=PRECISION_BITS[0]):
    work = bits + _GUARD_BITS
    return _outward(_atan_inverse(5, work) * 16 - _atan_inverse(239, work) * 4, work)


# --- incomplete beta and gamma functions ----------------------------------------------------------

def _half_integer(value, name):
    q = Fraction(value)
    if q <= 0 or q.denominator > 2:
        raise NotEvaluableError(f'{name} must be a positive integer or half-integer')
    return q


@lru_cache(maxsize=64)
def _gamma_half(q):
    """(num, den, half): Gamma(q) = num/den, times sqrt(pi) when half."""
    n = math.floor(q)
    if q.denominator == 1:
        return math.factorial(n - 1), 1, False
    return math.factorial(2 * n), 4 ** n * math.factorial(n), True


def _positive_series(ratio, cap, bits, max_terms):
    """1 + r0 + r0*r1 + ...; cap(r_j) bounds every ratio from r_j on, so the tail is geometric once it is < 1."""
    term = total = as_interval(1)
    for j in range(max_terms):
        r = ratio(j)
        rho = cap(r)
        if rho < 1:
            tail = term.hi * rho / (1 - rho)
            if tail * (1 << bits) <= total.lo:
                return QInterval(total.lo, total.hi + tail)
        term = _outward(term * r, bits)
        total = total + term
    raise BudgetExceeded('series term budget')


def _power_iv(x, a, bits):
    """x ** a for an exact 0 < x < 1 and integer or half-integer a."""
    whole = _pow_iv(as_interval(x), math.floor(a), bits)
    return whole if a.denominator == 1 else whole * sqrt_iv(x, bits)


def _beta_series(a, b, x, bits, max_terms):
    """I_x(a, b) for 0 < x <= 1/2 from x^a (1-x)^b / (a B(a,b)) * 2F1(a+b, 1; a+1; x)."""
    growth = Fraction(max_terms, 2)
    if x * (a + b) - a - 1 > growth * (1 - x):
        # The terms grow for too long. I_x increases with x, so a smaller x still bounds it from below.
        nearer = _beta_series(a, b, (growth + a + 1) / (a + b + growth), bits, max_terms)
        return QInterval(nearer.lo, 1)
    work = bits + _GUARD_BITS
    total = _positive_series(lambda j: x * (a + b + j) / (a + 1 + j), lambda r: max(x, r), work, max_terms)
    (n1, d1, h1), (n2, d2, h2), (n3, d3, h3) = _gamma_half(a + b), _gamma_half(a + 1), _gamma_half(b)
    num, den = n1 * d2 * d3, d1 * n2 * n3
    scale = QInterval(_ratio_down(num, den, work), -_ratio_down(-num, den, work))
    if h2 and h3:
        scale = scale / pi_iv(work)
    front = _outward(_power_iv(x, a, work) * _power_iv(1 - x, b, work), work)
    return _unit(front * scale * total, bits)


def _unit(iv, bits):
    return QInterval(max(Fraction(0), _down(iv.lo, bits)), min(Fraction(1), _up(iv.hi, bits)))


def betainc_iv(a, b, x, bits=PRECISION_BITS[0], max_terms=MAX_TERMS):
    """Regularized incomplete beta I_x(a, b) for integer or half-integer a, b and exact x."""
    a, b, x = _half_integer(a, 'a'), _half_integer(b, 'b'), Fraction(x)
    if not 0 <= x <= 1:
        raise NotEvaluableError('x must be in [0, 1]')
    if x in (0, 1):
        return as_interval(x)
    if x > HALF:
        return 1 - _beta_series(b, a, 1 - x, bits, max_terms)
    return _beta_series(a, b, x, bits, max_terms)


def _gamma_series(a, x, bits, max_terms):
    """Lower P(a, x) = x^a e^-x / Gamma(a+1) * (1 + x/(a+1) + ...)."""
    growth = Fraction(max_terms, 2)
    if x - a - 1 > growth:
        return QInterval(_gamma_series(a, a + 1 + growth, bits, max_terms).lo, 1)
    work = bits + _GUARD_BITS
    total = _positive_series(lambda j: x / (a + j + 1), lambda r: r, work, max_terms)
    num, den, half = _gamma_half(a + 1)
    scale = QInterval(_ratio_down(den, num, work), -_ratio_down(-den, num, work))
    if half:
        scale = scale / sqrt_iv(pi_iv(work), work)
    power = _pow_iv(as_interval(x), math.floor(a), work) * (sqrt_iv(x, work) if half else 1)
    return _unit(_outward(power * _exp_point(-x, work), work) * scale * total, bits)


def gammaincc_iv(a, x, bits=PRECISION_BITS[0], max_terms=MAX_TERMS):
    """Regularized upper incomplete gamma Q(a, x) = 1 - P(a, x) for integer or half-integer a."""
    a, x = _half_integer(a, 'a'), Fraction(x)
    if x < 0:
        raise NotEvaluableError('x must be non-negative')
    return 1 - _gamma_series(a, x, bits, max_terms) if x else as_interval(1)


# --- p-values of reported test statistics ---------------------------------------------------------

def _degrees(value, name):
    if value is None or Fraction(value).denominator != 1 or value <= 0:
        raise NotEvaluableError(f'{name} must be a positive integer')
    return int(value)


def _two_tailed(kind, s, df1, df2, bits):
    """p at |statistic| = s; for chi2 and F this is the right tail."""
    if s == math.inf:
        return as_interval(0)
    if kind == 'z':
        return gammaincc_iv(HALF, s * s / 2, bits)
    if kind == 'chi2':
        return gammaincc_iv(Fraction(df1, 2), s / 2, bits)
    if kind == 't':
        return betainc_iv(Fraction(df1, 2), HALF, df1 / (df1 + s * s), bits)
    if kind == 'r':
        return betainc_iv(Fraction(df1, 2), HALF, 1 - min(s, Fraction(1)) ** 2, bits)
    return betainc_iv(Fraction(df2, 2), Fraction(df1, 2), df2 / (df2 + df1 * s), bits)


def _checked_degrees(kind, df1, df2):
    if kind == 'z':
        return None, None
    if kind not in ('t', 'r', 'chi2', 'F'):
        raise NotEvaluableError('unknown statistic')
    return _degrees(df1, 'df1'), _degrees(df2, 'df2') if kind == 'F' else None


def nhst_p_range(kind, stat_iv, df1=None, df2=None, tail='two', bits=PRECISION_BITS[0]):
    """(least, greatest): enclosures of the smallest and largest p over the reported statistic interval."""
    df1, df2 = _checked_degrees(kind, df1, df2)
    if tail not in ('two', 'right', 'left') or (tail == 'left' and kind not in SIGNED_KINDS):
        raise NotEvaluableError('unsupported tail')
    lo, hi = stat_iv.lo, stat_iv.hi
    if kind not in SIGNED_KINDS:
        if hi < 0:
            raise NotEvaluableError('negative chi2 or F')
        return _two_tailed(kind, hi, df1, df2, bits), _two_tailed(kind, max(lo, Fraction(0)), df1, df2, bits)
    if tail == 'two':
        near, far = sorted((abs(lo), abs(hi)))
        greatest = as_interval(1) if lo <= 0 <= hi else _two_tailed(kind, near, df1, df2, bits)
        return _two_tailed(kind, far, df1, df2, bits), greatest
    if tail == 'left':
        lo, hi = -hi, -lo

    def right(s):
        half = _two_tailed(kind, abs(s), df1, df2, bits) * HALF
        return half if s >= 0 else 1 - half
    return right(hi), right(lo)


def nhst_p_iv(kind, stat_iv, df1=None, df2=None, *, tail='two', bits=PRECISION_BITS[0]):
    """Enclosure of every p-value that the reported statistic interval allows."""
    least, greatest = nhst_p_range(kind, as_interval(stat_iv), df1, df2, tail, bits)
    return QInterval(least.lo, greatest.hi)


def bonferroni_iv(p, m):
    return QInterval(min(Fraction(1), p.lo * m), min(Fraction(1), p.hi * m))


def sidak_iv(p, m):
    """1 - (1 - p)^m at more than the ladder's last precision."""
    return 1 - _pow_iv(1 - p, m, 2 * PRECISION_BITS[-1])


def decide_p(range_at, reported, adjust=None):
    """Compare a p-value range with the reported interval on the precision ladder.

    range_at(bits) returns (least, greatest). p is continuous in the statistic, so every value between
    the two enclosures is attained.
    """
    for bits in PRECISION_BITS:
        least, greatest = range_at(bits)
        if adjust:
            least, greatest = adjust(least), adjust(greatest)
        if not QInterval(least.lo, greatest.hi).meets(reported):
            return INCONSISTENT
        if least.hi <= greatest.lo and QInterval(least.hi, greatest.lo).meets(reported):
            return CONSISTENT
        if reported.holds(least) or reported.holds(greatest):
            return CONSISTENT
    raise BudgetExceeded('unseparated at the last precision')


# --- 2x2 tables -----------------------------------------------------------------------------------

@lru_cache(maxsize=16)
def fisher_exact_2x2_exact(a, n1, c, n2):
    """Exact (two-sided, left, right) Fisher p-values; the two-sided p sums every table no likelier than this one."""
    if not (0 <= a <= n1 and 0 <= c <= n2):
        raise NotEvaluableError('events exceed totals')
    m = a + c
    x_min, x_max = max(0, m - n2), min(n1, m)
    if x_max - x_min > MAX_FISHER_STATES:
        raise BudgetExceeded('Fisher state budget')
    observed = math.comb(n1, a) * math.comb(n2, c)
    weight = math.comb(n1, x_min) * math.comb(n2, m - x_min)
    two = left = 0
    for x in range(x_min, x_max + 1):
        if weight <= observed:
            two += weight
        if x <= a:
            left += weight
        weight = weight * (n1 - x) * (m - x) // ((x + 1) * (n2 - m + x + 1))
    total = math.comb(n1 + n2, m)
    return Fraction(two, total), Fraction(left, total), Fraction(total - left + observed, total)


def _chi2_statistic(a, n1, c, n2, yates):
    b, d, n = n1 - a, n2 - c, n1 + n2
    margins = n1 * n2 * (a + c) * (b + d)
    if not margins:
        return Fraction(0)
    diff = Fraction(abs(a * d - b * c))
    if yates:
        diff = max(Fraction(0), diff - Fraction(n, 2))
    return n * diff * diff / margins


def contingency_p_range(a, n1, c, n2, method, tail='two'):
    """range_at(bits) for decide_p. A tail selects a directional Fisher p; Pearson and Yates are never halved."""
    if method == 'fisher':
        p = as_interval(fisher_exact_2x2_exact(a, n1, c, n2)[('two', 'left', 'right').index(tail)])
        return lambda bits: (p, p)
    if method not in ('pearson', 'yates'):
        raise NotEvaluableError('unknown contingency test')
    chi2 = as_interval(_chi2_statistic(a, n1, c, n2, method == 'yates'))
    return lambda bits: nhst_p_range('chi2', chi2, 1, None, 'two', bits)


def ratio_2x2(a, n1, c, n2, measure, haldane=False):
    """Exact OR or RR of the first arm over the second; None when it is 0/0."""
    if haldane:
        a, c, n1, n2 = a + HALF, c + HALF, n1 + 1, n2 + 1
    if measure == 'OR':
        num, den = a * (n2 - c), (n1 - a) * c
    elif measure == 'RR':
        num, den = a * n2, c * n1
    else:
        raise NotEvaluableError('unknown ratio')
    if not den:
        return math.inf if num else None
    return Fraction(num) / den


def _p_status(table, reported, method, tail, adjust):
    try:
        return decide_p(contingency_p_range(*table, method, tail), reported, adjust)
    except BudgetExceeded:
        return NOT_EVALUABLE


def _any_status(statuses):
    """Alternatives: one match is enough, and an unevaluated alternative blocks a mismatch."""
    return next((s for s in (CONSISTENT, NOT_EVALUABLE) if s in statuses), INCONSISTENT)


def verify_contingency_2x2(a, n1, c, n2, *, measure=None, estimate=None, p=None, p_method=None, tail='two',
                           haldane=False, adjust=None):
    """Check a reported ratio and/or p interval; the second arm is always the reference."""
    parts = {}
    if estimate is not None:
        ratio = ratio_2x2(a, n1, c, n2, measure, haldane)
        parts['estimate'] = (NOT_EVALUABLE if ratio is None else
                             CONSISTENT if estimate.contains(ratio) else INCONSISTENT)
    if p is not None:
        methods = (p_method,) if p_method else ('fisher', 'pearson', 'yates')
        parts['p'] = _any_status([_p_status((a, n1, c, n2), p, m, tail, adjust) for m in methods])
    found = parts.values()
    status = next((s for s in (INCONSISTENT, NOT_EVALUABLE) if s in found), CONSISTENT)
    return {'status': status, **parts}


# --- GRIM, SPRITE bounds and GRIMMER --------------------------------------------------------------

def _variance_max(total, n, a, d):
    """Largest sample variance of n integers in [a, a+d] with this sum: all but one sit on an end."""
    at_top, rest = divmod(total - n * a, d)
    return Fraction(n * (at_top * d * d + rest * rest) - (at_top * d + rest) ** 2, n * (n - 1))


def sprite_exact_sd_bounds(n, a, b, s_lo, s_hi):
    """Exact (minimum, maximum) sample variance of n integers in [a, b] whose sum lies in [s_lo, s_hi]."""
    d = b - a
    first, last = -((n * a - s_lo) // d), (s_hi - n * a) // d
    sums = {s_lo, s_hi}
    if first <= last:
        # Between the grid sums n*a + k*d the maximum is convex; over them it is concave with its peak at n/2.
        sums.add(n * a + min(last, max(first, n // 2)) * d)
    largest = max(_variance_max(s, n, a, d) for s in sums)
    if s_lo % n == 0 or s_lo // n != s_hi // n:
        return Fraction(0), largest
    smallest = min((s % n) * (n - s % n) for s in (s_lo, s_hi))
    return Fraction(smallest, n * (n - 1)), largest


def _ceil_in(iv, scale):
    """Integers k with k/scale in iv, as (first, last)."""
    lo, hi = iv.lo * scale, iv.hi * scale
    first, last = math.ceil(lo), math.floor(hi)
    return first + (first == lo and not iv.lo_closed), last - (last == hi and not iv.hi_closed)


class _SquareSums:
    """Bitset DP over n values in 0..d: bit s*width + q is set when some k values have sum s and square sum q."""

    def __init__(self, d, s_max, q_max):
        self.d, self.width = d, (q_max + d * d + 8) // 8 * 8
        row = ((1 << (q_max + 1)) - 1).to_bytes(self.width // 8, 'little')
        self.mask = int.from_bytes(row * (s_max + 1), 'little')

    def step(self, layer):
        grown = 0
        for v in range(self.d + 1):
            grown |= layer << (v * self.width + v * v)
        return grown & self.mask

    def advance(self, layer, steps, low_row=lambda i: 0):
        for i in range(steps):
            drop = low_row(i) * self.width
            layer = self.step(layer) >> drop << drop
        return layer

    def has(self, layer, s, q):
        return s >= 0 and q >= 0 and layer >> (s * self.width + q) & 1

    def states(self, k):
        return self.advance(1, k).bit_count()


def _square_targets(var_span, sums, n):
    """(s, first, last): square sums that fit the reported variance, with q = s (mod 2)."""
    targets = []
    for s in sums:
        first, last = _ceil_in(var_span + s * s, Fraction(1, n))
        first = max(first, 0)
        first += (first - s) % 2
        if first <= last:
            targets.append((s, first, last))
    return targets


def _reached_target(dp, layer, targets):
    for s, first, last in targets:
        hits = layer >> (s * dp.width + first) & ((1 << (last - first + 1)) - 1)
        if hits:
            return s, first + (hits & -hits).bit_length() - 1
    return None


def _grimmer_search(n, d, targets, s_max, q_max):
    """n values in 0..d that hit a target, or None when no such values exist."""
    dp, least = _SquareSums(d, s_max, q_max), min(s for s, _, _ in targets)
    stride = math.isqrt(n) + 1
    kept, layer = [], 1
    for start in range(0, n, stride):
        kept.append(layer)
        # Drop sums from which the remaining values cannot reach the smallest target.
        layer = dp.advance(layer, min(stride, n - start), lambda i, k=start: max(0, least - (n - k - i - 1) * d))
    goal = _reached_target(dp, layer, targets)
    if goal is None:
        return None
    (s, q), values = goal, []
    for block in range(len(kept) - 1, -1, -1):
        layers = [kept[block]]
        for _ in range(min(stride, n - block * stride) - 1):
            layers.append(dp.step(layers[-1]))
        for layer in reversed(layers):
            v = next(v for v in range(d + 1) if dp.has(layer, s - v, q - v * v))
            values.append(v)
            s, q = s - v, q - v * v
    return values


def _reported_sums(mean, n, items, per, a, b):
    """Integer sums of all answers that round to the reported mean, as (first, last)."""
    first, last = _ceil_in(mean, n * per)
    return max(first, n * items * a), min(last, n * items * b)


def _outside_bounds(reported, bounds):
    if not _reaches(bounds[0], True, reported.hi, reported.hi_closed):
        return 'sd_below_min'
    return None if _reaches(reported.lo, reported.lo_closed, bounds[1], True) else 'sd_above_max'


def _grimmer_verdict(reported, bounds, scale, n, d, s_min, s_max, max_bit_ops):
    """(status, reason, shifted values) from the exact square sums."""
    top_closed = reported.hi_closed or reported.hi > bounds[1]
    # n*Q - S^2 for shifted sums S and square sums Q; the shift leaves it unchanged.
    span = QInterval(reported.lo * scale, min(reported.hi, bounds[1]) * scale, reported.lo_closed, top_closed)
    q_max = math.floor((span.hi + s_max * s_max) / n)
    blocks = (s_max + 1) * (q_max + d * d + 8) // _BLOCK_BITS + 1
    if n * (d + 1) * blocks > max_bit_ops:
        return NOT_EVALUABLE, 'dp_budget', None
    targets = _square_targets(span, range(s_min, s_max + 1), n)
    values = _grimmer_search(n, d, targets, s_max, q_max) if targets else None
    return (INCONSISTENT, 'grimmer_infeasible', None) if values is None else (CONSISTENT, 'ok', values)


def verify_grim_grimmer(mean, sd, n, a, b, *, items=1, scale_mode='item_mean', max_bit_ops=MAX_BIT_OPS):
    """Can n respondents answering items integer questions in [a, b] give this mean and sample SD?

    scale_mode 'item_mean' reports the mean over items, 'sum' the summed score. sd may be None (GRIM only).
    One bit op is one 4096-bit block of the DP's shift-or.
    """
    if scale_mode not in ('item_mean', 'sum') or n < 2 or items < 1 or a >= b:
        raise NotEvaluableError('GRIMMER needs n >= 2, items >= 1 and a < b')
    _require_finite(mean)
    low, d = items * a, items * (b - a)
    per = items if scale_mode == 'item_mean' else 1
    first, last = _reported_sums(mean, n, items, per, a, b)
    if first > last:
        return {'status': INCONSISTENT, 'reason': 'grim_infeasible', 'variance': None}
    bounds = tuple(v / per ** 2 for v in sprite_exact_sd_bounds(n, low, low + d, first, last))
    if sd is None:
        return {'status': CONSISTENT, 'reason': 'ok', 'variance': bounds}
    reported = QInterval(max(sd.lo, Fraction(0)) ** 2, sd.hi ** 2, sd.lo_closed, sd.hi_closed)
    reason = _outside_bounds(reported, bounds)
    if reason:
        return {'status': INCONSISTENT, 'reason': reason, 'variance': bounds}
    status, reason, values = _grimmer_verdict(reported, bounds, per ** 2 * n * (n - 1), n, d,
                                              first - n * low, last - n * low, max_bit_ops)
    found = {'status': status, 'reason': reason, 'variance': bounds}
    return {**found, 'witness': sorted(low + v for v in values)} if values else found


# --- rational relations between reported numbers --------------------------------------------------

def _solution(status, outer, witness=None):
    return {'status': status, 'range': outer, 'witness': witness}


def _require_finite(*intervals):
    if any(math.isinf(end) for iv in intervals for end in (iv.lo, iv.hi)):
        raise NotEvaluableError('an operand has no upper or lower limit')


def bound_ratio_interval(x, y):
    """Exact range of x/(x+y) for non-negative x and y; each variable is used once per end."""
    _require_finite(x, y)
    if x.lo < 0 or y.lo < 0 or not x.lo + y.hi or not x.hi + y.lo:
        raise NotEvaluableError('x/(x+y) needs non-negative parts with a positive sum')
    return QInterval(x.lo / (x.lo + y.hi), x.hi / (x.hi + y.lo))


def _monotone_solution(f, path, box, outer, target, integral=False):
    """Bisect along the path on which f rises from its minimum to its maximum over the box."""
    if not outer.meets(target):
        return _solution(INCONSISTENT, outer)
    low, high = Fraction(0), Fraction(1)
    for at in (low, high, *[None] * 64):
        at = (low + high) / 2 if at is None else at
        point = tuple(start + at * (end - start) for start, end in path)
        value = f(*point)
        if target.contains(value) and all(iv.contains(x) for iv, x in zip(box, point)):
            whole = not integral or all(x.denominator == 1 for x in point)
            return _solution(CONSISTENT if whole else NOT_EVALUABLE, outer, point)
        if value <= target.lo:
            low = at
        else:
            high = at
    return _solution(NOT_EVALUABLE, outer)


def verify_count_share(count, share, *, total=None, rest=None):
    """Compare count/total, or count/(count+rest), with the reported share."""
    if (total is None) == (rest is None):
        raise NotEvaluableError('a share needs either a total or the remaining count')
    other = rest if total is None else total
    _require_finite(count, other)
    if rest is not None:
        outer = bound_ratio_interval(count, rest)
    elif total.lo <= 0:
        raise NotEvaluableError('the total must be positive')
    else:
        outer = QInterval(count.lo / total.hi, count.hi / total.lo)
    path = ((count.lo, count.hi), (other.hi, other.lo))
    return _monotone_solution(lambda x, y: x / (x + y if total is None else y), path, (count, other), outer, share,
                              integral=True)


def verify_table_subtotal(parts, total):
    """Compare the sum of the parts with the reported total."""
    _require_finite(*parts)
    outer = QInterval(sum(p.lo for p in parts), sum(p.hi for p in parts))
    return _monotone_solution(lambda *xs: sum(xs), [(p.lo, p.hi) for p in parts], parts, outer, total)


def _outer_value(f, cell):
    try:
        return as_interval(f(*cell))
    except ZeroDivisionError:
        return None


def _samples(cell):
    points = (tuple((iv.lo + iv.hi) / 2 for iv in cell), tuple(iv.lo for iv in cell), tuple(iv.hi for iv in cell))
    return [p for p in points if all(iv.contains(x) for iv, x in zip(cell, p))]


def _bisect_cell(cell):
    k = max(range(len(cell)), key=lambda i: cell[i].width)
    iv = cell[k]
    middle = (iv.lo + iv.hi) / 2
    return [cell[:k] + (part,) + cell[k + 1:] for part in
            (QInterval(iv.lo, middle, iv.lo_closed, True), QInterval(middle, iv.hi, True, iv.hi_closed))]


def verify_expression(f, box, target, *, max_splits=64):
    """Can f over the box reach the target? f must accept both Fractions and QIntervals.

    Interval enclosures of the split box can only rule the target out. CONSISTENT needs a point whose exact value
    is in the target, or two points on either side of it when f is defined on the whole box.
    """
    cells, splits, open_cells = [tuple(box)], 0, False
    outer, sides = _outer_value(f, tuple(box)), {}
    while cells:
        cell = cells.pop(0)
        value = _outer_value(f, cell)
        if value is not None and not value.meets(target):
            continue
        for point in _samples(cell):
            exact = _outer_value(f, point)
            if exact is not None and target.contains(exact.lo):
                return _solution(CONSISTENT, outer, point)
            if exact is not None:
                sides[exact.lo > target.lo] = point
        if outer is not None and len(sides) == 2:
            return _solution(CONSISTENT, outer, (sides[False], sides[True]))
        if splits >= max_splits:
            open_cells = True
            continue
        splits += 1
        cells += _bisect_cell(cell)
    return _solution(NOT_EVALUABLE if open_cells else INCONSISTENT, outer)


# --- exact binomial limits ------------------------------------------------------------------------

def _binomial_sum(ks, n, p):
    if n <= 1000:
        return math.fsum(math.comb(n, i) * p ** i * (1 - p) ** (n - i) for i in ks)
    logs = math.log(p), math.log1p(-p), math.lgamma(n + 1)
    return math.fsum(math.exp(logs[2] - math.lgamma(i + 1) - math.lgamma(n - i + 1) + i * logs[0] + (n - i) * logs[1])
                     for i in ks)


def clopper_pearson_one_sided(k, n, *, alpha=0.05, side='lower'):
    """Exact one-sided (1 - alpha) binomial confidence limit for k successes in n trials."""
    if n < 1 or not 0 <= k <= n or not 0 < alpha < 1 or side not in ('lower', 'upper'):
        raise ValueError('clopper_pearson')
    if k == (0 if side == 'lower' else n):
        return float(side == 'upper')
    tail = range(k, n + 1) if side == 'lower' else range(k + 1)
    lo, hi = 0.0, 1.0
    while hi - lo > 1e-12:
        p = (lo + hi) / 2
        # P(X >= k) rises with p and P(X <= k) falls; the limit is where the tail equals alpha.
        if (_binomial_sum(tail, n, p) < alpha) == (side == 'lower'):
            lo = p
        else:
            hi = p
    return (lo + hi) / 2
