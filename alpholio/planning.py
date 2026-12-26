"""UK ISA tax-year allowance, contribution pace, and compounding milestones."""

from calendar import monthrange
from datetime import date, datetime
from decimal import Decimal
from zoneinfo import ZoneInfo

from alpholio.database import number
from alpholio.ledger import cash_flows, funding_breakdown, is_isa_account, overview
from alpholio.projection import projection_summary, single_path
from alpholio.uk_tax import DEFAULT_TAX_BAND, ISA_ALLOWANCE

LONDON = ZoneInfo("Europe/London")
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
    if is_isa_account(provider, label):
        return True
    if provider == "trading212" and "isa" in text:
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
    return single_path(start=start, monthly=monthly, annual_rate=annual_rate,
                       target=target, max_years=max_years)


def planning_snapshot(db, configured=(), *, as_of=None, sample=False,
                      tax_band=DEFAULT_TAX_BAND):
    as_of = as_of or london_today()
    wealth = portfolio_value(db, configured)
    pace = contribution_pace(db, as_of=as_of)
    isa = isa_allowance(db, as_of=as_of)
    default_monthly = pace["avg_12m"] if Decimal(pace["avg_12m"]) > 0 else pace["avg_3m"]
    projection = projection_summary(
        start=wealth["value"], monthly=default_monthly or 0,
        horizon=20, target="1000000", tax_band=tax_band or DEFAULT_TAX_BAND,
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
