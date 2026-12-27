"""UK tax-year summaries and portfolio CSV downloads. Read-only."""

from decimal import Decimal

from alpholio.database import number
from alpholio.export import csv_bytes
from alpholio.ledger import account_wrapper, cash_flows, current_positions
from alpholio.planning import ISA_ALLOWANCE, IsaUnavailable, isa_subscriptions, london_today, uk_tax_year
from alpholio.uk_tax import SCHEDULES, serialise_schedule, serialise_schedules, uk_date

ZERO = Decimal(0)

LEDGER_COLUMNS = (
    "tax_year", "account_type", "occurred_at", "provider", "label", "flow_type", "kind",
    "amount", "currency", "amount_base", "fx_to_base", "fx_target", "reported_fx_rate", "reported_fx_target", "instrument", "quantity",
    "description", "category", "external_id",
)
POSITION_COLUMNS = (
    "ticker", "account", "provider", "label", "account_type", "quantity", "value",
    "currency", "value_gbp", "average_cost_gbp", "weight_pct",
)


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


def _serialise_bucket(bucket):
    return {key: number(value) if not isinstance(value, int) else value
            for key, value in bucket.items()}


def _isa_bucket(bucket, flows):
    payload = _serialise_bucket(bucket)
    payload["allowance"] = number(ISA_ALLOWANCE)
    try:
        total, _ = isa_subscriptions(flows)
    except IsaUnavailable as exc:
        payload.update(contributions=None, remaining=None, headroom=None,
                       oversubscribed=None, error=str(exc))
    else:
        remaining = number(max(ZERO, ISA_ALLOWANCE - total))
        payload.update(contributions=number(total), remaining=remaining, headroom=remaining,
                       oversubscribed=total > ISA_ALLOWANCE)
    return payload


def tax_summary(db, *, as_of=None):
    """Per UK tax year totals, split into ISA (sheltered) and GIA/IBKR (taxable)."""
    as_of = as_of or london_today()
    years = {}
    missing_fx = []
    unclassified = set()
    for flow in cash_flows(db):
        if flow.get("excluded"):
            continue
        day = uk_date(flow["occurred_at"])
        if day > as_of:
            continue
        start, end, label = uk_tax_year(day)
        slot = years.setdefault(label, dict(
            tax_year=label,
            start=start.isoformat(),
            end=end.isoformat(),
            flows=[], isa=_empty_bucket(),
            gia=_empty_bucket(),
        ))
        slot["flows"].append(flow)
        kind = flow["account_wrapper"]
        if kind == "unclassified":
            unclassified.add((flow["provider"], flow["label"]))
        if kind not in {"isa", "gia"}:
            continue
        if flow["amount_base"] is None and flow["flow_type"] not in {"fx", "buy", "corporate_action"}:
            missing_fx.append(dict(id=flow["id"], currency=flow["currency"], tax_year=label))
        _add_flow(slot[kind], flow)
    ordered = []
    for label in sorted(years):
        slot = years[label]
        year_payload = dict(
            tax_year=slot["tax_year"],
            start=slot["start"],
            end=slot["end"],
            isa=_isa_bucket(slot["isa"], slot["flows"]),
            gia=_serialise_bucket(slot["gia"]),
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
                      if current_label in SCHEDULES else None),
        tax_schedules=serialise_schedules(),
        years=ordered, missing_fx=missing_fx,
        complete=not (missing_fx or unclassified or any("error" in y["isa"] for y in ordered)),
        unclassified_accounts=sorted(unclassified),
    )


def ledger_rows(db):
    rows = []
    for flow in cash_flows(db):
        day = uk_date(flow["occurred_at"])
        _start, _end, label = uk_tax_year(day)
        item = dict(flow)
        item["tax_year"] = label
        item["account_type"] = account_wrapper(flow.get("provider"), flow.get("label"))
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
            account_type=account_wrapper(item.get("provider"), item.get("label")),
        ))
    for account in payload.get("accounts") or []:
        rows.append(dict(
            ticker="CASH",
            account=account.get("account"),
            provider=account.get("provider"),
            label=account.get("label"),
            account_type=account_wrapper(account.get("provider"), account.get("label")),
            quantity="",
            value=account.get("cash"),
            currency=account.get("currency"),
            value_gbp=account.get("cash_gbp"),
            average_cost_gbp="",
            weight_pct="",
        ))
    return csv_bytes(rows, columns=POSITION_COLUMNS)
