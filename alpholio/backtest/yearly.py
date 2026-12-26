"""Calendar-year returns and drawdown recovery from a backtest series."""

from datetime import date
from decimal import Decimal

from alpholio.backtest.metrics import max_drawdown
from alpholio.database import number
from alpholio.macro import cpih_on, load_macro

ZERO = Decimal(0)
ONE = Decimal(1)
CALENDAR_YEARS = (2020, 2021, 2022, 2023, 2024, 2025, 2026)


def _dec(value):
    if value in (None, ""):
        return None
    return value if isinstance(value, Decimal) else Decimal(str(value))


def _day(point):
    return date.fromisoformat(point["date"])


def year_label(year, *, as_of=None):
    """Completed years stay numeric. The in-progress as-of year is marked YTD."""
    if year == 2026 and (as_of is None or as_of < date(2026, 12, 31)):
        return "2026 YTD"
    if as_of is not None and year == as_of.year and as_of < date(year, 12, 31):
        return f"{year} YTD"
    return str(year)


def _index_points(series, *, real=False, snapshot=None, as_of=None):
    points = []
    as_of = as_of or (_day(series[-1]) if series else None)
    for point in series:
        level = _dec(point.get("index") or point.get("nav"))
        if level is None:
            continue
        day = _day(point)
        if real:
            if snapshot is None or as_of is None:
                continue
            base = cpih_on(snapshot, day)
            if base <= 0:
                continue
            # Unit TWR restated in as-of purchasing power.
            level = level * cpih_on(snapshot, as_of) / base
        points.append((day, level, point))
    return points


def calendar_year_return(series, year, *, real=False, snapshot=None, as_of=None):
    """TWR return for a calendar year. Uses the prior year-end index when present."""
    points = _index_points(series, real=real, snapshot=snapshot, as_of=as_of)
    in_year = [item for item in points if item[0].year == year]
    if not in_year:
        return dict(year=year, label=year_label(year, as_of=as_of), available=False,
                    nominal=None, real=None, start=None, end=None)
    prior = [item for item in points if item[0] < date(year, 1, 1)]
    start_day, start_level, _ = prior[-1] if prior else in_year[0]
    end_day, end_level, _ = in_year[-1]
    if start_level is None or start_level <= 0:
        change = None
    else:
        change = end_level / start_level - ONE
    key = "real" if real else "nominal"
    payload = dict(
        year=year,
        label=year_label(year, as_of=end_day),
        available=True,
        start=start_day.isoformat(),
        end=end_day.isoformat(),
        nominal=None,
        real=None,
    )
    payload[key] = None if change is None else number(change)
    return payload


def drawdown_stats(series, *, real=False, snapshot=None, as_of=None):
    """Max drawdown depth, trough, and calendar days to recover the prior peak."""
    points = _index_points(series, real=real, snapshot=snapshot, as_of=as_of)
    if not points:
        return dict(max_drawdown=None, peak_date=None, trough_date=None,
                    recovery_date=None, recovery_days=None, recovered=False, underwater=[])
    peak = points[0][1]
    peak_date = points[0][0]
    worst = ZERO
    worst_peak_date = peak_date
    worst_peak_level = peak
    trough_date = peak_date
    underwater = []
    for day, level, _point in points:
        if level > peak:
            peak = level
            peak_date = day
        drawdown = (level / peak - ONE) if peak else ZERO
        underwater.append(dict(date=day.isoformat(), drawdown=number(drawdown)))
        if drawdown < worst:
            worst = drawdown
            worst_peak_date = peak_date
            worst_peak_level = peak
            trough_date = day
    recovery_date = None
    recovered = worst == 0
    if worst < 0:
        for day, level, _point in points:
            if day <= trough_date:
                continue
            if level >= worst_peak_level:
                recovery_date = day
                recovered = True
                break
    recovery_days = None if recovery_date is None else (recovery_date - trough_date).days
    return dict(
        max_drawdown=number(worst if points else max_drawdown([ONE])),
        peak_date=worst_peak_date.isoformat(),
        trough_date=trough_date.isoformat(),
        recovery_date=None if recovery_date is None else recovery_date.isoformat(),
        recovery_days=recovery_days,
        recovered=recovered,
        underwater=underwater,
    )


def strategy_yearly(book, *, snapshot=None, as_of=None):
    series = book.get("series") or []
    as_of = as_of or (_day(series[-1]) if series else None)
    snapshot = snapshot if snapshot is not None else load_macro()
    returns = []
    for year in CALENDAR_YEARS:
        nominal = calendar_year_return(series, year, real=False, snapshot=snapshot, as_of=as_of)
        real = calendar_year_return(series, year, real=True, snapshot=snapshot, as_of=as_of)
        returns.append(dict(
            year=year,
            label=year_label(year, as_of=as_of),
            available=nominal["available"],
            start=nominal["start"],
            end=nominal["end"],
            nominal=nominal["nominal"],
            real=real["real"] if real["available"] else None,
        ))
    nominal_dd = drawdown_stats(series, real=False, snapshot=snapshot, as_of=as_of)
    real_dd = drawdown_stats(series, real=True, snapshot=snapshot, as_of=as_of)
    underwater = []
    real_by_date = {row["date"]: row["drawdown"] for row in real_dd["underwater"]}
    for row in nominal_dd["underwater"]:
        underwater.append(dict(
            date=row["date"],
            drawdown=row["drawdown"],
            real_drawdown=real_by_date.get(row["date"]),
        ))
    metrics = book.get("metrics") or {}
    return dict(
        name=book.get("name"),
        weights=book.get("weights") or {},
        calendar_returns=returns,
        max_drawdown=nominal_dd["max_drawdown"] if nominal_dd["max_drawdown"] is not None
        else metrics.get("max_drawdown"),
        max_drawdown_real=real_dd["max_drawdown"],
        peak_date=nominal_dd["peak_date"],
        trough_date=nominal_dd["trough_date"],
        recovery_date=nominal_dd["recovery_date"],
        recovery_days=nominal_dd["recovery_days"],
        recovered=nominal_dd["recovered"],
        real_recovery_days=real_dd["recovery_days"],
        real_recovered=real_dd["recovered"],
        underwater=underwater,
    )


def yearly_analytics(compare_payload, *, snapshot=None):
    """Build calendar-year and drawdown analytics from a compare_strategies payload."""
    snapshot = snapshot if snapshot is not None else load_macro()
    as_of_text = compare_payload.get("effective_as_of") or compare_payload.get("as_of")
    as_of = date.fromisoformat(as_of_text) if as_of_text else None
    books = list(compare_payload.get("strategies") or [])
    actual = compare_payload.get("actual_portfolio")
    strategies = [strategy_yearly(book, snapshot=snapshot, as_of=as_of) for book in books]
    payload = dict(
        as_of=as_of_text,
        requested_as_of=compare_payload.get("requested_as_of"),
        effective_as_of=compare_payload.get("effective_as_of") or as_of_text,
        currency=compare_payload.get("currency") or "GBP",
        years=[year_label(year, as_of=as_of) for year in CALENDAR_YEARS],
        calendar_years=list(CALENDAR_YEARS),
        strategies=strategies,
        inflation_index="CPIH",
        price_source=compare_payload.get("price_source"),
        warnings=list(compare_payload.get("warnings") or []),
    )
    if actual and actual.get("series"):
        payload["actual_portfolio"] = strategy_yearly(actual, snapshot=snapshot, as_of=as_of)
    if compare_payload.get("inflation_as_of"):
        payload["inflation_as_of"] = compare_payload["inflation_as_of"]
    return payload
