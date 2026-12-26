"""Read-only queries over the unified SQLite cash-flow ledger."""

from collections import defaultdict
from datetime import datetime
from decimal import Decimal
from zoneinfo import ZoneInfo

from alpholio.database import number
from alpholio.flows import BASE, classify, signed_external, to_base
from alpholio.transfers import annotate_ledger

LONDON = ZoneInfo("Europe/London")


def _rows(db, sql, params=()):
    db.row_factory = None
    return db.execute(sql, params).fetchall()


def cash_flows(db, *, provider=None, label=None, posted_only=True, base=BASE,
               flow_type=None, start=None, end=None, limit=None, annotate=True,
               include_excluded=True):
    if annotate:
        annotate_ledger(db)
    sql = """
        SELECT a.provider, a.label, e.external_id, e.kind, e.occurred_at, e.amount,
               e.currency, e.instrument, e.quantity, d.status, d.description,
               d.category, d.fx_to_base, d.flow_type, i.id, d.excluded,
               d.transfer_pair_id, d.internal_transfer, d.manual, d.note
        FROM events e
        JOIN accounts a ON a.id=e.account
        LEFT JOIN event_details d ON d.account=e.account AND d.external_id=e.external_id
        LEFT JOIN cashflow_ids i ON i.account=e.account AND i.external_id=e.external_id
    """
    clauses, params = [], []
    if posted_only:
        clauses.append("coalesce(d.status,'posted')='posted'")
    if provider:
        clauses.append("a.provider=?")
        params.append(provider)
    if label:
        clauses.append("a.label=?")
        params.append(label)
    if clauses:
        sql += " WHERE " + " AND ".join(clauses)
    sql += " ORDER BY e.occurred_at, a.provider, a.label, e.external_id"
    flows = []
    start_day = start.isoformat() if hasattr(start, "isoformat") else start
    end_day = end.isoformat() if hasattr(end, "isoformat") else end
    for row in _rows(db, sql, params):
        (prov, acct, external_id, kind, occurred_at, amount, currency, instrument,
         quantity, status, description, category, fx_to_base, stored_type, flow_id,
         excluded, transfer_pair_id, internal_transfer, manual, note) = row
        classified = stored_type or classify(prov, kind, amount, category, description)
        if flow_type and classified != flow_type and not (
                flow_type == "internal_transfer" and internal_transfer):
            continue
        if not include_excluded and excluded:
            continue
        day = datetime.fromisoformat(occurred_at).astimezone(LONDON).date().isoformat()
        if start_day and day < str(start_day)[:10]:
            continue
        if end_day and day > str(end_day)[:10]:
            continue
        amount_d = Decimal(amount)
        fx = Decimal(fx_to_base) if fx_to_base else None
        amount_base = to_base(amount_d, currency, fx, base=base)
        flows.append(dict(
            id=flow_id, provider=prov, label=acct, external_id=external_id, kind=kind,
            flow_type=classified, occurred_at=occurred_at, amount=amount,
            currency=currency, fx_to_base=fx_to_base or ("1" if currency == base else None),
            amount_base=None if amount_base is None else number(amount_base),
            instrument=instrument, quantity=quantity, status=status or "posted",
            description=note or description, category=category, note=note,
            excluded=bool(excluded), internal_transfer=bool(internal_transfer),
            transfer_pair_id=transfer_pair_id, manual=bool(manual) or prov == "manual",
            badge="Internal transfer" if internal_transfer else None,
            external_base=None if amount_base is None else number(signed_external(classified, amount_base)),
        ))
    if limit:
        flows = flows[-int(limit):]
    return flows


def active_flows(flows, *, skip_internal=False):
    selected = []
    for flow in flows:
        if flow.get("excluded"):
            continue
        if skip_internal and flow.get("internal_transfer"):
            continue
        selected.append(flow)
    return selected


def breakdown(flows, *, grain="month"):
    buckets = defaultdict(lambda: defaultdict(lambda: Decimal(0)))
    for flow in flows:
        if flow["amount_base"] is None:
            continue
        if flow.get("excluded"):
            continue
        stamp = datetime.fromisoformat(flow["occurred_at"]).astimezone(LONDON)
        key = stamp.strftime("%Y-%m") if grain == "month" else stamp.strftime("%Y")
        buckets[key][flow["flow_type"]] += Decimal(flow["amount_base"])
        buckets[key]["net"] += Decimal(flow["amount_base"])
    return {period: {kind: number(amount) for kind, amount in sorted(values.items())}
            for period, values in sorted(buckets.items())}


def provider_health(db, configured=()):
    accounts = { (row[0], row[1]): row for row in _rows(db, """
        SELECT provider, label, external_id, cursor, last_success_at, last_started_at,
               last_finished_at, last_error, events
        FROM provider_status
    """) }
    latest_failed = _rows(db, """
        SELECT provider, label, started_at, finished_at, error_type
        FROM sync_runs
        WHERE id IN (SELECT max(id) FROM sync_runs GROUP BY provider, label)
    """)
    health = []
    seen = set()
    for provider, label, started, finished, error in latest_failed:
        seen.add((provider, label))
        stored = accounts.get((provider, label))
        health.append(dict(
            provider=provider, label=label,
            external_id=stored[2] if stored else None,
            last_success_at=stored[4] if stored else None,
            last_started_at=started, last_finished_at=finished,
            last_error=error, events=stored[8] if stored else 0,
            status="error" if error else "ok",
        ))
    for key, stored in accounts.items():
        if key in seen:
            continue
        health.append(dict(
            provider=stored[0], label=stored[1], external_id=stored[2],
            last_success_at=stored[4], last_started_at=stored[5],
            last_finished_at=stored[6], last_error=stored[7], events=stored[8],
            status="error" if stored[7] else "ok",
        ))
    labels = {"isa": ("trading212", "isa"), "invest": ("trading212", "invest"),
              "monzo": ("monzo", None), "ibkr": ("ibkr", None)}
    present = {(item["provider"], item["label"]) for item in health}
    providers_present = {item["provider"] for item in health}
    for name in configured:
        provider, label = labels.get(name, (name, name))
        if label is None:
            if provider in providers_present:
                continue
            label = "default"
        if (provider, label) not in present:
            health.append(dict(
                provider=provider, label=label, external_id=None,
                last_success_at=None, last_started_at=None, last_finished_at=None,
                last_error=None, events=0, status="pending",
            ))
    health.sort(key=lambda item: (item["provider"], item["label"]))
    return health


INFLOW_TYPES = frozenset({"deposit", "dividend", "interest"})
OUTFLOW_TYPES = frozenset({"withdrawal", "spending", "fee"})
FUNDING_PROVIDERS = frozenset({"trading212", "ibkr", "manual"})
ACCOUNT_BUCKETS = ("isa", "gia", "cash")


def account_bucket(provider, label):
    label = (label or "").lower()
    if provider == "trading212" and label == "isa":
        return "isa"
    if provider == "monzo":
        return "cash"
    if provider in {"trading212", "ibkr"}:
        return "gia"
    return "other"


def _empty_savings():
    return dict(inflows=Decimal(0), outflows=Decimal(0), net=Decimal(0),
                accounts={name: dict(inflows=Decimal(0), outflows=Decimal(0), net=Decimal(0))
                          for name in ACCOUNT_BUCKETS})


def _apply_savings(slot, flow_type, amount):
    if flow_type in INFLOW_TYPES and amount > 0:
        slot["inflows"] += amount
        slot["net"] += amount
    elif flow_type == "transfer" and amount > 0:
        slot["inflows"] += amount
        slot["net"] += amount
    elif flow_type in OUTFLOW_TYPES and amount != 0:
        spent = abs(amount)
        slot["outflows"] += spent
        slot["net"] -= spent
    elif flow_type == "transfer" and amount < 0:
        spent = abs(amount)
        slot["outflows"] += spent
        slot["net"] -= spent


def funding_breakdown(flows, *, providers=None):
    """Net funding: deposits + external transfers − withdrawals. Internal pairs stay out."""
    deposits = Decimal(0)
    transfers = Decimal(0)
    withdrawals = Decimal(0)
    for flow in flows:
        if flow.get("amount_base") is None:
            continue
        if flow.get("excluded"):
            continue
        if providers is not None and flow.get("provider") not in providers:
            continue
        amount = Decimal(flow["amount_base"])
        kind = flow.get("flow_type")
        if kind == "deposit":
            deposits += abs(amount)
        elif kind == "withdrawal":
            withdrawals += abs(amount)
        elif kind == "transfer":
            transfers += amount
    net = deposits + transfers - withdrawals
    inflow = deposits + (transfers if transfers > 0 else Decimal(0))
    rate = None if inflow == 0 else number(net / inflow)
    if rate is not None and Decimal(rate) > 1:
        rate = number(Decimal(1))
    return dict(
        deposits_gbp=number(deposits),
        transfers_gbp=number(transfers),
        withdrawals_gbp=number(withdrawals),
        net_contributions_gbp=number(net),
        savings_rate=rate,
    )


def _freeze_savings(slot):
    inflows, outflows, net = slot["inflows"], slot["outflows"], slot["net"]
    rate = None if inflows == 0 else number(net / inflows)
    accounts = {}
    for name, item in slot["accounts"].items():
        accounts[name] = dict(
            inflows=number(item["inflows"]),
            outflows=number(item["outflows"]),
            net=number(item["net"]),
            savings_rate=None if item["inflows"] == 0 else number(item["net"] / item["inflows"]),
        )
    return dict(
        inflows=number(inflows), outflows=number(outflows), net=number(net),
        savings_rate=rate, accounts=accounts,
    )


def monthly_savings(flows):
    """Per-month inflows, outflows, net savings and savings rate in GBP."""
    buckets = {}
    totals = _empty_savings()
    for flow in flows:
        if flow["amount_base"] is None:
            continue
        if flow.get("excluded"):
            continue
        stamp = datetime.fromisoformat(flow["occurred_at"]).astimezone(LONDON)
        month = stamp.strftime("%Y-%m")
        slot = buckets.setdefault(month, _empty_savings())
        amount = Decimal(flow["amount_base"])
        bucket = account_bucket(flow["provider"], flow["label"])
        _apply_savings(slot, flow["flow_type"], amount)
        _apply_savings(totals, flow["flow_type"], amount)
        if bucket in slot["accounts"]:
            _apply_savings(slot["accounts"][bucket], flow["flow_type"], amount)
            _apply_savings(totals["accounts"][bucket], flow["flow_type"], amount)
    months = {period: _freeze_savings(slot) for period, slot in sorted(buckets.items())}
    return dict(months=months, totals=_freeze_savings(totals), currency=BASE)


def overview(db, configured=()):
    accounts = [dict(provider=row[0], label=row[1], observed_at=row[2], currency=row[3],
                     total=row[4], cash=row[5], investments=row[6], positions=row[7])
                for row in _rows(db, """
                    SELECT a.provider, a.label, s.observed_at, s.currency, s.total, s.cash,
                           s.investments, (SELECT count(*) FROM positions p WHERE p.run=s.run)
                    FROM accounts a LEFT JOIN snapshots s ON s.account=a.id AND s.observed_at=(
                        SELECT max(observed_at) FROM snapshots WHERE account=a.id)
                    ORDER BY a.provider, a.label
                """)]
    flows = cash_flows(db)
    counted = active_flows(flows)
    net = Decimal(0)
    missing_fx = 0
    by_type = defaultdict(lambda: Decimal(0))
    for flow in counted:
        if flow["amount_base"] is None:
            missing_fx += 1
            continue
        by_type[flow["flow_type"]] += Decimal(flow["amount_base"])
        if flow["external_base"] is not None:
            net += Decimal(flow["external_base"])
    deposits = by_type.get("deposit", Decimal(0))
    withdrawals = by_type.get("withdrawal", Decimal(0))
    funding_stats = funding_breakdown(counted)
    funding = any(
        flow["flow_type"] in {"deposit", "withdrawal", "transfer"} and flow["amount_base"] is not None
        for flow in flows if not flow.get("excluded")
    )
    savings_rate = funding_stats["savings_rate"]
    net_contributions = Decimal(funding_stats["net_contributions_gbp"])
    return dict(
        base_currency=BASE,
        accounts=accounts,
        providers=provider_health(db, configured),
        cash_flows=len(flows),
        missing_fx=missing_fx,
        net_external=number(net_contributions),
        by_type={kind: number(amount) for kind, amount in sorted(by_type.items())},
        monthly=breakdown(counted, grain="month"),
        annual=breakdown(counted, grain="year"),
        has_funding=funding,
        internal_transfers=sum(1 for flow in flows if flow.get("internal_transfer")),
        excluded_flows=sum(1 for flow in flows if flow.get("excluded")),
        savings=dict(
            deposits=number(deposits),
            withdrawals=number(withdrawals),
            deposits_gbp=funding_stats["deposits_gbp"],
            transfers_gbp=funding_stats["transfers_gbp"],
            withdrawals_gbp=funding_stats["withdrawals_gbp"],
            net_contributions_gbp=funding_stats["net_contributions_gbp"],
            net_inflow=number(net_contributions),
            savings_rate=savings_rate,
        ),
        monthly_savings=monthly_savings(counted),
    )


def current_positions(db):
    """Latest holdings, cash and totals from account snapshots."""
    accounts = []
    holdings = []
    cash_total = Decimal(0)
    value_total = Decimal(0)
    rows = _rows(db, """
        SELECT a.provider, a.label, s.observed_at, s.currency, s.total, s.cash, s.investments, s.run
        FROM accounts a
        JOIN snapshots s ON s.account=a.id AND s.observed_at=(
            SELECT max(observed_at) FROM snapshots WHERE account=a.id)
        ORDER BY a.provider, a.label
    """)
    for provider, label, observed_at, currency, total, cash, investments, run in rows:
        account = f"{provider}/{label}"
        cash_d = Decimal(cash or 0)
        total_d = Decimal(total or 0)
        cash_total += cash_d
        value_total += total_d
        accounts.append(dict(
            provider=provider, label=label, account=account, observed_at=observed_at,
            currency=currency, total=total, cash=cash, investments=investments,
        ))
        for instrument, quantity, value, cost, pos_currency in _rows(db, """
            SELECT instrument, quantity, value, cost, currency FROM positions WHERE run=?
            ORDER BY instrument
        """, (run,)):
            qty = Decimal(quantity)
            val = Decimal(value)
            avg = None
            if cost not in (None, "") and qty:
                avg = number(Decimal(cost) / qty)
            holdings.append(dict(
                ticker=instrument,
                quantity=quantity,
                value_gbp=value if pos_currency == "GBP" else value,
                average_cost_gbp=avg,
                account=account,
                provider=provider,
                label=label,
                currency=pos_currency,
                weight_pct=None,
            ))
    for item in holdings:
        if value_total:
            item["weight_pct"] = number(Decimal(item["value_gbp"]) / value_total * Decimal(100))
        else:
            item["weight_pct"] = "0"
    return dict(
        positions=holdings,
        accounts=accounts,
        cash_gbp=number(cash_total),
        total_value_gbp=number(value_total),
        currency=BASE,
    )
