"""Deterministic internal-transfer matching across accounts."""

from datetime import datetime
from decimal import Decimal
from zoneinfo import ZoneInfo

from alpholio.database import number

LONDON = ZoneInfo("Europe/London")
WINDOW_DAYS = 2
MATCH_TYPES = frozenset({
    "deposit", "withdrawal", "transfer", "internal_transfer",
})


class TransferError(ValueError):
    pass


def _day(stamp):
    return datetime.fromisoformat(stamp).astimezone(LONDON).date()


def _account_key(flow):
    return (flow.get("provider"), flow.get("label"))


def _abs_amount(flow):
    if flow.get("amount_base") is None:
        return None
    return abs(Decimal(flow["amount_base"]))


def _signed(flow):
    if flow.get("amount_base") is None:
        return None
    return Decimal(flow["amount_base"])


def ensure_cashflow_ids(db):
    db.execute("""
        INSERT OR IGNORE INTO cashflow_ids(account, external_id)
        SELECT e.account, e.external_id FROM events e
    """)


def match_pairs(flows, *, window_days=WINDOW_DAYS):
    """Pair opposite-signed GBP amounts across different accounts within ±window_days.

    Matching is deterministic: outflows in chronological order take the unused
    inflow with the smallest day gap, then the earliest date, then the lowest id.
    Same-account rows never match. Amounts must be exactly equal.
    """
    prepared = []
    for flow in flows:
        amount = _signed(flow)
        if amount is None or amount == 0:
            continue
        kind = flow.get("flow_type")
        if kind not in MATCH_TYPES:
            continue
        prepared.append(flow)
    prepared.sort(key=lambda item: (
        _day(item["occurred_at"]).isoformat(),
        item.get("id") or 0,
        item.get("provider") or "",
        item.get("label") or "",
        item.get("external_id") or "",
    ))
    outflows = [item for item in prepared if _signed(item) < 0]
    inflows = [item for item in prepared if _signed(item) > 0]
    used = set()
    pairs = []
    for outflow in outflows:
        out_id = outflow.get("id")
        if out_id in used:
            continue
        if outflow.get("transfer_pair_id"):
            continue
        out_day = _day(outflow["occurred_at"])
        out_amount = _abs_amount(outflow)
        best = None
        best_score = None
        for inflow in inflows:
            in_id = inflow.get("id")
            if in_id in used or inflow.get("transfer_pair_id"):
                continue
            if _account_key(inflow) == _account_key(outflow):
                continue
            if _abs_amount(inflow) != out_amount:
                continue
            gap = abs((_day(inflow["occurred_at"]) - out_day).days)
            if gap > window_days:
                continue
            score = (gap, _day(inflow["occurred_at"]).isoformat(), in_id or 0,
                     inflow.get("external_id") or "")
            if best_score is None or score < best_score:
                best = inflow
                best_score = score
        if best is None:
            continue
        used.add(out_id)
        used.add(best.get("id"))
        left, right = sorted((outflow, best), key=lambda item: item.get("id") or 0)
        pair_id = f"{left.get('id')}-{right.get('id')}"
        pairs.append(dict(
            transfer_pair_id=pair_id,
            amount=number(out_amount),
            outflow=outflow,
            inflow=best,
            days=best_score[0],
        ))
    return pairs


def detect_transfers(db, *, window_days=WINDOW_DAYS):
    """Persist internal-transfer pairs. Existing user exclude toggles stay locked."""
    from alpholio.ledger import cash_flows

    ensure_cashflow_ids(db)
    flows = cash_flows(db, annotate=False)
    pairs = match_pairs(flows, window_days=window_days)
    updated = 0
    with db:
        for pair in pairs:
            pair_id = pair["transfer_pair_id"]
            for side, default_exclude in ((pair["outflow"], 1), (pair["inflow"], 0)):
                account = db.execute(
                    "SELECT id FROM accounts WHERE provider=? AND label=?",
                    (side["provider"], side["label"]),
                ).fetchone()
                if not account:
                    continue
                identity = (account[0], side["external_id"])
                row = db.execute(
                    "SELECT excluded, exclude_locked, transfer_pair_id FROM event_details "
                    "WHERE account=? AND external_id=?",
                    identity,
                ).fetchone()
                if row is None:
                    db.execute(
                        "INSERT INTO event_details(account,external_id,status,excluded,"
                        "transfer_pair_id,internal_transfer,exclude_locked) "
                        "VALUES(?,?,?,?,?,?,?)",
                        (*identity, "posted", default_exclude, pair_id, 1, 0),
                    )
                    updated += 1
                    continue
                excluded, locked, existing_pair = row
                if existing_pair:
                    continue
                next_excluded = excluded if locked else default_exclude
                db.execute(
                    "UPDATE event_details SET internal_transfer=1, transfer_pair_id=?, "
                    "excluded=? WHERE account=? AND external_id=?",
                    (pair_id, next_excluded, *identity),
                )
                updated += 1
        # Honour explicit flags already stored on the row.
        db.execute(
            "UPDATE event_details SET internal_transfer=1 "
            "WHERE flow_type='internal_transfer' OR internal_transfer=1"
        )
        db.execute(
            "UPDATE event_details SET excluded=1 "
            "WHERE excluded=0 AND exclude_locked=0 AND flow_type='internal_transfer' "
            "AND internal_transfer=1 AND transfer_pair_id IS NULL"
        )
    return dict(ok=True, pairs=len(pairs), updated=updated, window_days=window_days)


def annotate_ledger(db):
    """Ensure ids exist and unmatched opposite flows are paired."""
    ensure_cashflow_ids(db)
    detect_transfers(db)
    return True
