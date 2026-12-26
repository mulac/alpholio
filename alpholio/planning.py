"""UK ISA tax-year allowance, contribution pace, and compounding milestones."""

from calendar import monthrange
from datetime import date, datetime
from decimal import Decimal, localcontext
from zoneinfo import ZoneInfo

from alpholio.database import number
from alpholio.ledger import cash_flows, funding_breakdown, overview

LONDON = ZoneInfo("Europe/London")
ISA_ALLOWANCE = Decimal("20000")
ZERO = Decimal(0)
BROKERS = frozenset({"trading212", "ibkr"})


def london_today():
    return datetime.now(LONDON).date()


def uk_tax_year(day):
    """UK tax year runs from 6 April through 5 April inclusive."""
    if isinstance(day, datetime):
        day = day.astimezone(LONDON).date()
    if (day.month, day.day) >= (4, 6):
        start = date(day.year, 4, 6)
        end = date(day.year + 1, 4, 5)
    else:
        start = date(day.year - 1, 4, 6)
        end = date(day.year, 4, 5)
    label = f"{start.year}/{str(end.year)[2:]}"
    return start, end, label


def _shift_month(day, months):
    month_index = day.month - 1 + months
    year = day.year + month_index // 12
    month = month_index % 12 + 1
    last = monthrange(year, month)[1]
    return date(year, month, min(day.day, last))


def _flow_day(stamp):
    return datetime.fromisoformat(stamp).astimezone(LONDON).date()


def is_isa_inflow(flow):
    if flow.get("amount_base") is None:
        return False
    amount = Decimal(flow["amount_base"])
    kind = flow.get("flow_type")
    if not ((kind == "deposit" and amount > 0) or (kind == "transfer" and amount > 0)):
        return False
    provider = flow.get("provider")
    label = (flow.get("label") or "").lower()
    text = f"{label} {flow.get('description') or ''} {flow.get('category') or ''}".lower()
    if provider == "trading212" and (label == "isa" or "isa" in text):
        return True
    if provider in {"trading212", "ibkr"} and label == "isa":
        return True
    return False


def isa_allowance(db, *, as_of=None):
    as_of = as_of or london_today()
    start, end, label = uk_tax_year(as_of)
    contributed = ZERO
    rows = []
    for flow in cash_flows(db, start=start, end=min(as_of, end)):
        if flow.get("excluded"):
            continue
        if not is_isa_inflow(flow):
            continue
        day = _flow_day(flow["occurred_at"])
        if day < start or day > end or day > as_of:
            continue
        amount = Decimal(flow["amount_base"])
        contributed += amount
        rows.append(dict(occurred_at=flow["occurred_at"], amount=number(amount),
                         description=flow.get("description")))
    remaining = ISA_ALLOWANCE - contributed
    used_ratio = contributed / ISA_ALLOWANCE if ISA_ALLOWANCE else ZERO
    days_left = max((end - as_of).days + 1, 0)
    return dict(
        tax_year=label,
        tax_year_start=start.isoformat(),
        tax_year_end=end.isoformat(),
        as_of=as_of.isoformat(),
        allowance=number(ISA_ALLOWANCE),
        contributed=number(contributed),
        remaining=number(remaining if remaining > 0 else ZERO),
        oversubscribed=contributed > ISA_ALLOWANCE,
        used_ratio=number(used_ratio),
        days_left=days_left,
        currency="GBP",
        contributions=len(rows),
    )


def _broker_funding_by_month(db):
    buckets = {}
    counted = []
    for flow in cash_flows(db):
        if flow["amount_base"] is None or flow.get("excluded"):
            continue
        if flow["provider"] not in BROKERS and flow["provider"] != "manual":
            continue
        counted.append(flow)
        kind = flow["flow_type"]
        amount = Decimal(flow["amount_base"])
        if kind == "deposit":
            delta = abs(amount)
        elif kind == "withdrawal":
            delta = -abs(amount)
        elif kind == "transfer":
            delta = amount
        else:
            continue
        stamp = _flow_day(flow["occurred_at"])
        key = stamp.strftime("%Y-%m")
        buckets[key] = buckets.get(key, ZERO) + delta
    return buckets, counted


def contribution_pace(db, *, as_of=None):
    as_of = as_of or london_today()
    monthly, counted = _broker_funding_by_month(db)
    result = {}
    for window in (3, 6, 12):
        total = ZERO
        cursor = date(as_of.year, as_of.month, 1)
        for _ in range(window):
            total += monthly.get(cursor.strftime("%Y-%m"), ZERO)
            cursor = _shift_month(cursor, -1)
        result[f"avg_{window}m"] = number(total / Decimal(window))
    totals = funding_breakdown(counted, providers=BROKERS | {"manual"})
    result.update(totals)
    result["currency"] = "GBP"
    result["as_of"] = as_of.isoformat()
    result["unit"] = "GBP/month"
    return result


def portfolio_value(db, configured=()):
    data = overview(db, configured)
    total = ZERO
    missing = False
    for account in data["accounts"]:
        if account.get("total") in (None, ""):
            missing = True
            continue
        if account.get("currency") and account["currency"] != "GBP":
            missing = True
            continue
        total += Decimal(account["total"])
    return dict(value=number(total), incomplete=missing, accounts=len(data["accounts"]))


def project_wealth(*, start=0, monthly=0, annual_rate=Decimal("0.06"), target=None,
                   max_years=80):
    start = Decimal(str(start or 0))
    monthly = Decimal(str(monthly or 0))
    rate = Decimal(str(annual_rate if annual_rate is not None else "0.06"))
    if start < 0 or monthly < 0:
        raise ValueError("Starting portfolio and monthly contribution must be zero or more")
    if rate <= Decimal("-0.999"):
        raise ValueError("Expected real annual return is too low")
    target_value = None if target in (None, "") else Decimal(str(target))
    if target_value is not None and target_value <= 0:
        raise ValueError("Target milestone must be positive")
    months_cap = int(max_years) * 12
    curve = [dict(month=0, year=0, value=number(start))]
    reached_month = 0 if target_value is not None and start >= target_value else None
    with localcontext() as ctx:
        ctx.prec = 48
        monthly_rate = (Decimal(1) + rate) ** (Decimal(1) / Decimal(12)) - 1
        value = start
        for month in range(1, months_cap + 1):
            value = value * (1 + monthly_rate) + monthly
            if month % 12 == 0 or (target_value is not None and reached_month is None
                                   and value >= target_value):
                curve.append(dict(month=month, year=number(Decimal(month) / Decimal(12)),
                                  value=number(value)))
            if target_value is not None and reached_month is None and value >= target_value:
                reached_month = month
                if month % 12:
                    # Keep a yearly point as well when the hit lands mid-year.
                    if curve[-1]["month"] != month:
                        curve.append(dict(month=month, year=number(Decimal(month) / Decimal(12)),
                                          value=number(value)))
                break
        if target_value is not None and reached_month is None:
            years = None
            months = None
        elif target_value is None:
            years = None
            months = None
        else:
            months = reached_month
            years = number(Decimal(reached_month) / Decimal(12))
    return dict(
        start=number(start),
        monthly=number(monthly),
        annual_rate=number(rate),
        target=None if target_value is None else number(target_value),
        months=months,
        years=years,
        terminal=curve[-1]["value"],
        curve=curve,
        real_terms=True,
        currency="GBP",
    )


def planning_snapshot(db, configured=(), *, as_of=None, sample=False):
    as_of = as_of or london_today()
    wealth = portfolio_value(db, configured)
    pace = contribution_pace(db, as_of=as_of)
    isa = isa_allowance(db, as_of=as_of)
    default_monthly = pace["avg_12m"] if Decimal(pace["avg_12m"]) > 0 else pace["avg_3m"]
    projection = project_wealth(
        start=wealth["value"], monthly=default_monthly or 0,
        annual_rate="0.06", target="1000000",
    )
    return dict(
        sample=sample,
        as_of=as_of.isoformat(),
        isa=isa,
        pace=pace,
        portfolio=wealth,
        projection=projection,
    )


def sample_as_of(db):
    latest = None
    for flow in cash_flows(db):
        day = _flow_day(flow["occurred_at"])
        if latest is None or day > latest:
            latest = day
    return latest or date(2026, 1, 2)
