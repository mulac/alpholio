"""Manual cash-flow rows and per-row exclude/include toggles."""

from datetime import date, datetime, time
from decimal import Decimal, InvalidOperation
from uuid import uuid4
from zoneinfo import ZoneInfo

from alpholio.core.models import Batch, Event
from alpholio.database import number
from alpholio.portfolio.management import sync
from alpholio.transfers import annotate_ledger, ensure_cashflow_ids

LONDON = ZoneInfo("Europe/London")
MANUAL_PROVIDER = "manual"
ALLOWED_KINDS = ("deposit", "withdrawal", "dividend", "fee")
SIGNED_NEGATIVE = frozenset({"withdrawal", "fee"})


class ManualError(ValueError):
    pass


def _decimal(value):
    try:
        amount = Decimal(str(value))
    except (InvalidOperation, ValueError, TypeError):
        raise ManualError("Amount must be a GBP number") from None
    if not amount.is_finite() or amount == 0:
        raise ManualError("Amount must be a non-zero GBP number")
    return amount


def _day(value):
    text = str(value or "").strip()
    if not text:
        raise ManualError("Date is required")
    try:
        if "T" in text:
            stamp = datetime.fromisoformat(text.replace("Z", "+00:00"))
            if stamp.tzinfo is None:
                stamp = stamp.replace(tzinfo=LONDON)
            return stamp
        day = date.fromisoformat(text[:10])
    except ValueError:
        raise ManualError("Date must be an ISO calendar day") from None
    return datetime.combine(day, time(12, 0), tzinfo=LONDON)


def _label(payload):
    name = str(payload.get("account") or payload.get("account_name")
               or payload.get("label") or "").strip()
    kind = str(payload.get("account_type") or "").strip()
    if not name and kind:
        name = kind
    if not name:
        raise ManualError("Account name is required")
    if len(name) > 80:
        raise ManualError("Account name is too long")
    return name


def _kind(value):
    kind = str(value or "").strip().lower()
    if kind not in ALLOWED_KINDS:
        raise ManualError("Kind must be deposit, withdrawal, dividend or fee")
    return kind


def _signed_amount(kind, amount):
    magnitude = abs(amount)
    if kind in SIGNED_NEGATIVE:
        return -magnitude
    return magnitude


class _ManualProvider:
    def __init__(self, label, events):
        self.provider = MANUAL_PROVIDER
        self.label = label
        self.events = tuple(events)

    def sync(self, cursor):
        return Batch(account=f"manual:{self.label}", raw={"manual": "entry"},
                     events=self.events, cursor=cursor or "manual")


def lookup_flow(db, flow_id):
    try:
        identity = int(flow_id)
    except (TypeError, ValueError):
        raise ManualError("Unknown cash flow") from None
    row = db.execute(
        "SELECT i.id, i.account, i.external_id, a.provider, a.label, "
        "coalesce(d.manual,0), coalesce(d.excluded,0), d.note, e.kind, d.flow_type "
        "FROM cashflow_ids i "
        "JOIN accounts a ON a.id=i.account "
        "JOIN events e ON e.account=i.account AND e.external_id=i.external_id "
        "LEFT JOIN event_details d ON d.account=i.account AND d.external_id=i.external_id "
        "WHERE i.id=?",
        (identity,),
    ).fetchone()
    if not row:
        raise ManualError("Unknown cash flow")
    return dict(id=row[0], account=row[1], external_id=row[2], provider=row[3],
                label=row[4], manual=bool(row[5]), excluded=bool(row[6]),
                note=row[7], kind=row[8], flow_type=row[9])


def add_cashflow(db, payload):
    payload = payload or {}
    kind = _kind(payload.get("kind"))
    amount = _signed_amount(kind, _decimal(payload.get("amount") or payload.get("amount_gbp")))
    stamp = _day(payload.get("date") or payload.get("occurred_at"))
    label = _label(payload)
    note = str(payload.get("note") or payload.get("description") or "").strip() or None
    if note and len(note) > 240:
        raise ManualError("Note is too long")
    external_id = f"manual:{uuid4().hex}"
    event = Event(
        external_id=external_id, kind=kind, occurred_at=stamp, amount=amount,
        currency="GBP", description=note or f"Manual {kind}",
    )
    sync(db, _ManualProvider(label, (event,)))
    account = db.execute(
        "SELECT id FROM accounts WHERE provider=? AND label=?",
        (MANUAL_PROVIDER, label),
    ).fetchone()[0]
    with db:
        db.execute(
            "UPDATE event_details SET manual=1, note=?, flow_type=? "
            "WHERE account=? AND external_id=?",
            (note, kind, account, external_id),
        )
        ensure_cashflow_ids(db)
    annotate_ledger(db)
    flow_id = db.execute(
        "SELECT id FROM cashflow_ids WHERE account=? AND external_id=?",
        (account, external_id),
    ).fetchone()[0]
    from alpholio.ledger import cash_flows
    rows = [row for row in cash_flows(db, annotate=False) if row.get("id") == flow_id]
    return dict(ok=True, cash_flow=rows[0] if rows else dict(id=flow_id), id=flow_id)


def patch_cashflow(db, flow_id, payload):
    payload = payload or {}
    current = lookup_flow(db, flow_id)
    excluded = current["excluded"]
    note = current["note"]
    kind = current["flow_type"] or current["kind"]
    locked = None
    if "excluded" in payload:
        excluded = bool(payload.get("excluded"))
        locked = 1
    if "note" in payload:
        note = str(payload.get("note") or "").strip() or None
        if note and len(note) > 240:
            raise ManualError("Note is too long")
    if "kind" in payload:
        if not current["manual"]:
            raise ManualError("Only manual rows can change kind")
        kind = _kind(payload.get("kind"))
    with db:
        if locked is None:
            db.execute(
                "UPDATE event_details SET excluded=?, note=? WHERE account=? AND external_id=?",
                (int(excluded), note, current["account"], current["external_id"]),
            )
        else:
            db.execute(
                "UPDATE event_details SET excluded=?, exclude_locked=1, note=? "
                "WHERE account=? AND external_id=?",
                (int(excluded), note, current["account"], current["external_id"]),
            )
        if current["manual"] and "kind" in payload:
            amount = db.execute(
                "SELECT amount FROM events WHERE account=? AND external_id=?",
                (current["account"], current["external_id"]),
            ).fetchone()[0]
            signed = _signed_amount(kind, Decimal(amount))
            db.execute(
                "UPDATE events SET kind=?, amount=? WHERE account=? AND external_id=?",
                (kind, number(signed), current["account"], current["external_id"]),
            )
            db.execute(
                "UPDATE event_details SET flow_type=? WHERE account=? AND external_id=?",
                (kind, current["account"], current["external_id"]),
            )
    from alpholio.ledger import cash_flows
    rows = [row for row in cash_flows(db, annotate=False) if row.get("id") == current["id"]]
    return dict(ok=True, cash_flow=rows[0] if rows else current)


def delete_cashflow(db, flow_id):
    current = lookup_flow(db, flow_id)
    if not current["manual"] and current["provider"] != MANUAL_PROVIDER:
        raise ManualError("Only manual cash flows can be deleted")
    pair_id = db.execute(
        "SELECT transfer_pair_id FROM event_details WHERE account=? AND external_id=?",
        (current["account"], current["external_id"]),
    ).fetchone()
    with db:
        if pair_id and pair_id[0]:
            db.execute(
                "UPDATE event_details SET transfer_pair_id=NULL, internal_transfer=0 "
                "WHERE transfer_pair_id=?",
                (pair_id[0],),
            )
        db.execute("DELETE FROM cashflow_ids WHERE id=?", (current["id"],))
        db.execute("DELETE FROM event_details WHERE account=? AND external_id=?",
                   (current["account"], current["external_id"]))
        db.execute("DELETE FROM events WHERE account=? AND external_id=?",
                   (current["account"], current["external_id"]))
    annotate_ledger(db)
    return dict(ok=True, deleted=current["id"])
