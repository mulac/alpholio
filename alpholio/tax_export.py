"""UK tax-year summaries and portfolio CSV downloads. Read-only."""

from datetime import datetime
from decimal import Decimal
from zoneinfo import ZoneInfo

from alpholio.database import number
from alpholio.export import csv_bytes
from alpholio.ledger import account_bucket, cash_flows, current_positions, is_isa_account
from alpholio.planning import ISA_ALLOWANCE, is_isa_inflow, london_today, uk_tax_year
from alpholio.uk_tax import serialise_schedule, serialise_schedules

LONDON = ZoneInfo("Europe/London")
ZERO = Decimal(0)
GIA_PROVIDERS = frozenset({"trading212", "ibkr"})

LEDGER_COLUMNS = (
    "tax_year", "account_type", "occurred_at", "provider", "label", "flow_type", "kind",
    "amount", "currency", "amount_base", "fx_to_base", "fx_target", "reported_fx_rate", "reported_fx_target", "instrument", "quantity",
    "description", "category", "external_id",
)
POSITION_COLUMNS = (
    "ticker", "account", "provider", "label", "account_type", "quantity", "value",
    "currency", "value_gbp", "average_cost_gbp", "weight_pct",
)


def _flow_day(stamp):
    return datetime.fromisoformat(stamp).astimezone(LONDON).date()


def account_type(provider, label):
    if (label or "").lower() in {"sipp", "lisa", "jisa", "cash_isa"}:
        return label.lower()
    if is_isa_account(provider, label):
        return "isa"
    if provider in GIA_PROVIDERS:
        return "gia"
    bucket = account_bucket(provider, label)
    return "gia" if bucket == "gia" else bucket


def _empty_bucket():
    return dict(
        contributions=ZERO,
        inflows=ZERO,
        outflows=ZERO,
        dividends=ZERO,
        interest=ZERO,
        fees=ZERO,
        fx_fees=ZERO,
        disposals=ZERO,
        disposal_count=0,
    )


def _is_fx_fee(flow):
    kind = flow.get("flow_type")
    text = f"{flow.get('kind') or ''} {flow.get('description') or ''} {flow.get('category') or ''}".lower()
    if kind == "fee" and any(token in text for token in ("fx", "forex", "currency conversion", "fx fee")):
        return True
    return False


def _add_flow(bucket, flow):
    if flow.get("amount_base") is None:
        return
    amount = Decimal(flow["amount_base"])
    kind = flow.get("flow_type")
    if kind == "deposit" or (kind == "transfer" and amount > 0):
        bucket["inflows"] += abs(amount)
        bucket["contributions"] += abs(amount)
    elif kind in {"withdrawal", "spending"} or (kind == "transfer" and amount < 0):
        bucket["outflows"] += abs(amount)
    elif kind == "dividend":
        bucket["dividends"] += amount
        bucket["inflows"] += amount if amount > 0 else ZERO
    elif kind == "interest":
        bucket["interest"] += amount
        bucket["inflows"] += amount if amount > 0 else ZERO
    elif _is_fx_fee(flow):
        bucket["fx_fees"] -= amount
        bucket["outflows"] -= amount
    elif kind == "fee":
        bucket["fees"] += abs(amount)
        bucket["outflows"] += abs(amount)
    elif kind == "sell":
        bucket["disposals"] += abs(amount)
        bucket["disposal_count"] += 1


def _serialise_bucket(bucket, *, isa=False):
    payload = {key: number(value) if not isinstance(value, int) else value
               for key, value in bucket.items()}
    if isa:
        remaining = ISA_ALLOWANCE - bucket["contributions"]
        payload["allowance"] = number(ISA_ALLOWANCE)
        payload["remaining"] = number(remaining if remaining > 0 else ZERO)
        payload["oversubscribed"] = bucket["contributions"] > ISA_ALLOWANCE
        payload["headroom"] = payload["remaining"]
    return payload


def tax_summary(db, *, as_of=None):
    """Per UK tax year totals, split into ISA (sheltered) and GIA/IBKR (taxable)."""
    as_of = as_of or london_today()
    years = {}
    missing_fx = []
    for flow in cash_flows(db):
        if flow.get("excluded"):
            continue
        day = _flow_day(flow["occurred_at"])
        if day > as_of:
            continue
        start, end, label = uk_tax_year(day)
        slot = years.setdefault(label, dict(
            tax_year=label,
            start=start.isoformat(),
            end=end.isoformat(),
            isa=_empty_bucket(),
            gia=_empty_bucket(),
        ))
        kind = account_type(flow.get("provider"), flow.get("label"))
        if kind not in {"isa", "gia"}:
            continue
        if flow["amount_base"] is None and flow["flow_type"] not in {"fx", "buy", "corporate_action"}:
            missing_fx.append(dict(id=flow["id"], currency=flow["currency"], tax_year=label))
        _add_flow(slot[kind], flow)
        if kind == "isa" and not is_isa_inflow(flow):
            # Keep ISA contributions aligned with the Planning allowance: subscriptions only.
            amount = Decimal(flow["amount_base"] or 0)
            flow_kind = flow.get("flow_type")
            if flow_kind == "deposit" or (flow_kind == "transfer" and amount > 0):
                slot["isa"]["contributions"] -= abs(amount)
    ordered = []
    for label in sorted(years):
        slot = years[label]
        year_payload = dict(
            tax_year=slot["tax_year"],
            start=slot["start"],
            end=slot["end"],
            isa=_serialise_bucket(slot["isa"], isa=True),
            gia=_serialise_bucket(slot["gia"], isa=False),
        )
        try:
            year_payload["tax_schedule"] = serialise_schedule(slot["tax_year"])
        except ValueError:
            year_payload["tax_schedule"] = None
        ordered.append(year_payload)
    current_start, current_end, current_label = uk_tax_year(as_of)
    return dict(
        as_of=as_of.isoformat(),
        currency="GBP",
        allowance=number(ISA_ALLOWANCE),
        current_tax_year=current_label,
        current_tax_year_start=current_start.isoformat(),
        current_tax_year_end=current_end.isoformat(),
        tax_schedule=(serialise_schedule(current_label)
                      if current_label in {"2024/25", "2025/26", "2026/27"} else None),
        tax_schedules=serialise_schedules(("2024/25", "2025/26", "2026/27")),
        years=ordered, complete=not missing_fx, missing_fx=missing_fx,
    )


def ledger_rows(db):
    rows = []
    for flow in cash_flows(db):
        day = _flow_day(flow["occurred_at"])
        _start, _end, label = uk_tax_year(day)
        item = dict(flow)
        item["tax_year"] = label
        item["account_type"] = account_type(flow.get("provider"), flow.get("label"))
        rows.append(item)
    return rows


def ledger_csv(db):
    return csv_bytes(ledger_rows(db), columns=LEDGER_COLUMNS)


def positions_csv(db):
    payload = current_positions(db)
    rows = []
    for item in payload.get("positions") or []:
        rows.append(dict(
            item,
            account_type=account_type(item.get("provider"), item.get("label")),
        ))
    for account in payload.get("accounts") or []:
        rows.append(dict(
            ticker="CASH",
            account=account.get("account"),
            provider=account.get("provider"),
            label=account.get("label"),
            account_type=account_type(account.get("provider"), account.get("label")),
            quantity="",
            value=account.get("cash"),
            currency=account.get("currency"),
            value_gbp=account.get("cash_gbp"),
            average_cost_gbp="",
            weight_pct="",
        ))
    return csv_bytes(rows, columns=POSITION_COLUMNS)
