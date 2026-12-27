"""UK ISA tax-year allowance, contribution pace, and compounding milestones."""

from calendar import monthrange
from datetime import date, datetime
from decimal import Decimal

from alpholio.database import number
from alpholio.ledger import cash_flows, funding_breakdown, is_isa_account, overview
from alpholio.projection import projection_summary, single_path
from alpholio.uk_tax import (
    DEFAULT_TAX_BAND,
    ISA_ALLOWANCE,
    LONDON,
    tax_year_start,
    uk_date,
    year_label,
)

ZERO = Decimal(0)
BROKERS = frozenset({"trading212", "ibkr"})


def london_today():
    return datetime.now(LONDON).date()


def uk_tax_year(day):
    """UK tax year runs from 6 April through 5 April inclusive."""
    year = tax_year_start(day)
    start, end, label = date(year, 4, 6), date(year + 1, 4, 5), year_label(year)
    return start, end, label


def _shift_month(day, months):
    month_index = day.month - 1 + months
    year = day.year + month_index // 12
    month = month_index % 12 + 1
    last = monthrange(year, month)[1]
    return date(year, month, min(day.day, last))


class IsaUnavailable(ValueError):
    """Subscription evidence is insufficient to calculate headroom."""


def isa_subscriptions(flows):
    """Count new adult subscriptions only. A transfer alone cannot prove one."""
    total = ZERO
    count = 0
    for flow in flows:
        if flow["excluded"] or flow["flow_type"] not in {"deposit", "transfer"}:
            continue
        if Decimal(flow["amount"]) <= 0:
            continue
        wrapper = flow["account_wrapper"]
        if wrapper == "unclassified":
            raise IsaUnavailable("ISA headroom unavailable. Verify the account wrapper.")
        if wrapper != "lisa" and not is_isa_account(flow["provider"], flow["label"]):
            continue
        if flow["flow_type"] == "transfer":
            raise IsaUnavailable("ISA headroom unavailable. Verify whether the transfer is a subscription.")
        if flow["amount_base"] is None:
            raise IsaUnavailable("ISA headroom unavailable. Verify the subscription’s GBP conversion.")
        total += Decimal(flow["amount_base"])
        count += 1
    return total, count


def isa_allowance(db, *, as_of=None):
    as_of = as_of or london_today()
    start, end, label = uk_tax_year(as_of)
    contributed, count = isa_subscriptions(cash_flows(db, start=start, end=as_of))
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
        contributions=count,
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
        stamp = uk_date(flow["occurred_at"])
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
    try:
        isa = isa_allowance(db, as_of=as_of)
    except IsaUnavailable as exc:
        isa = dict(error=str(exc), remaining=None, contributed=None, oversubscribed=None)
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
        day = uk_date(flow["occurred_at"])
        if latest is None or day > latest:
            latest = day
    return latest or date(2026, 1, 2)
