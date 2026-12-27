"""Calendar-year returns and drawdown recovery from a backtest series."""

from datetime import date
from decimal import Decimal

from alpholio.backtest.metrics import max_drawdown
from alpholio.backtest.risk import strategy_risk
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


PARTIAL_START_CUTOFF = 15  # A start after 15 January is a partial calendar year.
MONTH_ABBR = (
    "Jan", "Feb", "Mar", "Apr", "May", "Jun",
    "Jul", "Aug", "Sep", "Oct", "Nov", "Dec",
)


def _month_abbr(day):
    return MONTH_ABBR[day.month - 1]


def year_is_partial(year, *, as_of=None, start=None):
    """True when the year starts after 15 January or is the current incomplete year."""
    if start is not None and start > date(year, 1, PARTIAL_START_CUTOFF):
        return True
    if year == 2026 and (as_of is None or as_of < date(2026, 12, 31)):
        return True
    if as_of is not None and year == as_of.year and as_of < date(year, 12, 31):
        return True
    return False


def year_label(year, *, as_of=None, start=None):
    """Completed years stay numeric. Partial starts and the in-progress year are marked."""
    start_partial = start is not None and start > date(year, 1, PARTIAL_START_CUTOFF)
    current_incomplete = False
    if year == 2026 and (as_of is None or as_of < date(2026, 12, 31)):
        current_incomplete = True
    elif as_of is not None and year == as_of.year and as_of < date(year, 12, 31):
        current_incomplete = True
    month = _month_abbr(start) if start_partial else None
    if current_incomplete and start_partial:
        return f"{year} (from {month}) YTD"
    if current_incomplete:
        return f"{year} YTD"
    if start_partial:
        return f"{year} (from {month})"
    return str(year)


def coverage_for_year(series, year):
    """First and last observation dates that fall inside a calendar year."""
    days = [_day(point) for point in series or [] if point.get("date")]
    in_year = [day for day in days if day.year == year]
    if not in_year:
        return None, None
    return in_year[0], in_year[-1]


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


def _opening_level(first):
    """First-day costs occur between the opening unit and its first close."""
    _, level, point = first
    if "opening_index" in point and _dec(point.get("index")):
        return level * _dec(point["opening_index"]) / _dec(point["index"])
    return level


def calendar_year_return(series, year, *, real=False, snapshot=None, as_of=None):
    """TWR return for a calendar year. Uses the prior year-end index when present."""
    points = _index_points(series, real=real, snapshot=snapshot, as_of=as_of)
    in_year = [item for item in points if item[0].year == year]
    coverage_start, coverage_end = coverage_for_year(series, year)
    if not in_year:
        return dict(year=year, label=year_label(year, as_of=as_of), available=False,
                    partial=False, nominal=None, real=None, start=None, end=None,
                    start_date=None, end_date=None)
    prior = [item for item in points if item[0] < date(year, 1, 1)]
    start_day, start_level, _ = prior[-1] if prior else in_year[0]
    if not prior:
        start_level = _opening_level(in_year[0])
    end_day, end_level, _ = in_year[-1]
    if start_level is None or start_level <= 0:
        change = None
    else:
        change = end_level / start_level - ONE
    key = "real" if real else "nominal"
    label_as_of = as_of or end_day
    payload = dict(
        year=year,
        label=year_label(year, as_of=label_as_of, start=coverage_start),
        available=True,
        partial=year_is_partial(year, as_of=label_as_of, start=coverage_start),
        start=start_day.isoformat(),
        end=end_day.isoformat(),
        start_date=None if coverage_start is None else coverage_start.isoformat(),
        end_date=None if coverage_end is None else coverage_end.isoformat(),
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
    peak = _opening_level(points[0])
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
        coverage_start, coverage_end = coverage_for_year(series, year)
        returns.append(dict(
            year=year,
            label=year_label(year, as_of=as_of, start=coverage_start),
            available=nominal["available"],
            partial=year_is_partial(year, as_of=as_of, start=coverage_start) if nominal["available"] else False,
            start=nominal["start"],
            end=nominal["end"],
            start_date=None if coverage_start is None else coverage_start.isoformat(),
            end_date=None if coverage_end is None else coverage_end.isoformat(),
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
    risk = strategy_risk(book, snapshot=snapshot)
    return dict(
        name=book.get("name"),
        weights=book.get("weights") or {},
        calendar_returns=returns,
        risk=risk,
        annualized_volatility=risk["annualized_volatility"],
        sharpe=risk["sharpe"],
        sortino=risk["sortino"],
        calmar=risk["calmar"],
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
    label_series = []
    if actual and actual.get("series"):
        label_series = actual.get("series") or []
    elif books:
        label_series = books[0].get("series") or []
    year_labels = []
    for year in CALENDAR_YEARS:
        coverage_start, _coverage_end = coverage_for_year(label_series, year)
        year_labels.append(year_label(year, as_of=as_of, start=coverage_start))
    payload = dict(
        as_of=as_of_text,
        requested_as_of=compare_payload.get("requested_as_of"),
        effective_as_of=compare_payload.get("effective_as_of") or as_of_text,
        currency=compare_payload.get("currency") or "GBP",
        years=year_labels,
        calendar_years=list(CALENDAR_YEARS),
        strategies=strategies,
        inflation_index="CPIH",
        bank_rate_as_of=snapshot.get("bank_rate_as_of"),
        price_source=compare_payload.get("price_source"),
        warnings=list(compare_payload.get("warnings") or []),
    )
    if actual and actual.get("series"):
        payload["actual_portfolio"] = strategy_yearly(actual, snapshot=snapshot, as_of=as_of)
    if compare_payload.get("inflation_as_of"):
        payload["inflation_as_of"] = compare_payload["inflation_as_of"]
    return payload
