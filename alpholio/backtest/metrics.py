"""Portfolio and cash-flow metrics using exact decimal arithmetic."""

from collections import defaultdict
from datetime import date
import math
from decimal import Decimal, localcontext

from alpholio.inputs import parse_finite_decimal


def _dec(value):
    return parse_finite_decimal(value, name="value")


def xirr(flows, *, guess=Decimal("0.1")):
    """Investor-perspective XIRR. Contributions are negative; terminal value is positive."""
    amounts = defaultdict(Decimal)
    for day, amount in flows:
        amounts[day] += _dec(amount)
    points = sorted((day, amount) for day, amount in amounts.items() if amount)
    if len(points) < 2 or not min(amounts.values()) < 0 < max(amounts.values()):
        return None
    origin = points[0][0]
    scale = max(abs(amount) for _, amount in points)
    prepared = [((day - origin).days / 365, float(amount / scale)) for day, amount in points]
    rate = float(guess)
    if not math.isfinite(rate) or rate <= -1:
        return None
    for _ in range(80):
        try:
            discounted = [amount * (1 + rate) ** -years for years, amount in prepared]
            value = math.fsum(discounted)
            slope = -math.fsum(t * v for (t, _), v in zip(prepared, discounted)) / (1 + rate)
        except (OverflowError, ValueError):
            return None
        if not math.isfinite(value) or not math.isfinite(slope) or not slope:
            return None
        if abs(value) < 1e-12:
            return Decimal(str(rate))
        nxt = rate - value / slope
        if nxt == rate or not math.isfinite(nxt):
            return None
        rate = nxt if nxt > -1 else (rate - 1) / 2
        if rate <= -1:
            return None
    return None


def twr(values):
    """Chain-linked time-weighted return from (nav_before_flow, nav_after_market) pairs.

    Each item is (start_value, end_value) for a subperiod that contains no external flow.
    """
    growth = Decimal(1)
    for start, end in values:
        start, end = _dec(start), _dec(end)
        if start <= 0:
            if end == 0:
                continue
            return None
        growth *= end / start
    return growth - 1


def max_drawdown(series):
    peak = None
    worst = Decimal(0)
    for value in series:
        value = _dec(value)
        if peak is None or value > peak:
            peak = value
        if peak and peak > 0:
            drawdown = value / peak - 1
            if drawdown < worst:
                worst = drawdown
    return worst


def year_fraction(start: date, end: date):
    return Decimal((end - start).days) / Decimal(365)


DEFAULT_CPI = Decimal("0.025")


def parse_cpi(value, default=DEFAULT_CPI):
    """Accept 0.025 or 2.5 as a 2.5% annual inflation assumption."""
    if value in (None, ""):
        return default
    try:
        rate = _dec(value)
    except ValueError:
        raise ValueError("Invalid CPI assumption") from None
    if rate > 1:
        rate = rate / Decimal(100)
    if rate < 0 or rate > Decimal("0.25"):
        raise ValueError("Invalid CPI assumption")
    return rate


def inflation_factor(origin: date, day: date, cpi):
    years = year_fraction(origin, day)
    return (1 + _dec(cpi)) ** years


def deflate_amount(amount, origin: date, day: date, cpi):
    return _dec(amount) / inflation_factor(origin, day, cpi)


def real_xirr(flows, cpi, *, guess=Decimal("0.1")):
    """XIRR after restating every cash flow in origin-date purchasing power."""
    points = [(day, _dec(amount)) for day, amount in flows if _dec(amount) != 0]
    if not points:
        return None
    origin = min(day for day, _ in points)
    deflated = [(day, deflate_amount(amount, origin, day, cpi)) for day, amount in points]
    return xirr(deflated, guess=guess)


def cpih_real_xirr(flows, snapshot, *, guess=Decimal("0.1")):
    """XIRR after restating every cash flow with the official CPIH index."""
    from alpholio.macro import deflate_cpih

    points = [(day, _dec(amount)) for day, amount in flows if _dec(amount) != 0]
    if not points:
        return None
    origin = min(day for day, _ in points)
    deflated = [(day, deflate_cpih(amount, origin, day, snapshot)) for day, amount in points]
    return xirr(deflated, guess=guess)
