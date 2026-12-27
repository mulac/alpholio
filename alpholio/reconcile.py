"""Multi-custodian ledger integrity, reconciliation and UK ISA allowance auditor.

Standalone, pure and deterministic. Standard library only. Every quantity and
amount is handled as :class:`decimal.Decimal`; floats are rejected at input so
binary rounding can never leak into a reconciliation.

The module works on already-normalised records (dataclasses or mappings) and
does not read any database or custodian API:

1. reconcile_positions replays share counts per (account_id, symbol) from
   buys, sells, transfers, splits, corporate actions and option
   assignment/exercise/expiry, then compares them with custodian-reported
   closing positions.
2. reconcile_cash replays cash per (account_id, currency) from opening
   balances and cash-affecting events, then compares with custodian-reported
   closing cash.
3. check_ledger_hygiene flags duplicate and near-duplicate events, negative
   running cash, shorts, missing FX rates, invalid trade quantities or prices,
   future-dated events and stale valuations.
4. audit_isa_allowance computes UK ISA subscriptions per tax year (6 April to
   5 April), applying flexible and non-flexible ISA rules, ISA transfer
   exclusions and the Lifetime ISA sub-limit.
5. build_report combines all of the above into one ReconciliationReport with
   ok, severity counts and to_dict().

Sign conventions: quantity on trades and transfers is a positive number of
shares (the event type gives the direction). amount on cash events is a
positive magnitude, except for adjustment events and corporate-action cash,
which carry a signed amount. Split ratios are new shares per old share.

ISA figures are illustrations of the published HMRC rules, not tax advice.
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field, fields, is_dataclass
from datetime import date, datetime, time, timedelta
from decimal import Decimal, InvalidOperation
from typing import Any, Literal, cast
from alpholio.uk_tax import (
    ISA_ALLOWANCE as ISA_ALLOWANCE_GBP,
    LONDON,
    tax_year_label as tax_year_label,
    tax_year_start,
    year_label as _year_label,
)

ZERO = Decimal(0)
DEFAULT_POSITION_TOLERANCE = Decimal("0.000001")
DEFAULT_CASH_TOLERANCE = Decimal("0.01")
DEFAULT_DUPLICATE_WINDOW = timedelta(minutes=5)
DEFAULT_STALE_DAYS = 7
DEFAULT_BASE_CURRENCY = "GBP"

LISA_LIMIT_GBP = Decimal("4000")
ISA_LOW_REMAINING_GBP = Decimal("500")

Severity = Literal["error", "warning", "info"]
SEVERITY_ERROR: Severity = "error"
SEVERITY_WARNING: Severity = "warning"
SEVERITY_INFO: Severity = "info"
_SEVERITY_ORDER = {"error": 0, "warning": 1, "info": 2}

BUY_TYPES = frozenset({"buy"})
SELL_TYPES = frozenset({"sell"})
TRANSFER_IN_TYPES = frozenset({"transfer_in"})
TRANSFER_OUT_TYPES = frozenset({"transfer_out"})
SPLIT_TYPES = frozenset({"split", "stock_split", "reverse_split"})
CORPORATE_TYPES = frozenset({"corporate_action"})
OPTION_CLOSE_TYPES = frozenset(
    {
        "option_assignment",
        "option_exercise",
        "option_expiry",
    }
)
DELIVERY_TYPES = frozenset({"assignment_delivery", "exercise_delivery"})
POSITION_TYPES = (
    BUY_TYPES
    | SELL_TYPES
    | TRANSFER_IN_TYPES
    | TRANSFER_OUT_TYPES
    | SPLIT_TYPES
    | CORPORATE_TYPES
    | OPTION_CLOSE_TYPES
    | DELIVERY_TYPES
)
TRADE_TYPES = BUY_TYPES | SELL_TYPES

DEPOSIT_TYPES = frozenset({"deposit", "subscription"})
WITHDRAWAL_TYPES = frozenset({"withdrawal"})
DIVIDEND_TYPES = frozenset({"dividend"})
INTEREST_TYPES = frozenset({"interest"})
FEE_TYPES = frozenset({"fee", "commission"})
TAX_TYPES = frozenset({"tax", "withholding_tax"})
FX_TYPES = frozenset({"fx_conversion", "fx", "currency_conversion"})
ADJUSTMENT_TYPES = frozenset({"adjustment", "cash_adjustment"})
CASH_TYPES = (
    DEPOSIT_TYPES
    | WITHDRAWAL_TYPES
    | DIVIDEND_TYPES
    | INTEREST_TYPES
    | FEE_TYPES
    | TAX_TYPES
    | FX_TYPES
    | ADJUSTMENT_TYPES
    | BUY_TYPES
    | SELL_TYPES
    | DELIVERY_TYPES
    | CORPORATE_TYPES
    | TRANSFER_IN_TYPES
    | TRANSFER_OUT_TYPES
)

_ISA_TYPE_ALIASES = {
    "stocks_and_shares": "stocks_and_shares",
    "stocks_and_shares_isa": "stocks_and_shares",
    "s&s": "stocks_and_shares",
    "cash": "cash",
    "cash_isa": "cash",
    "lifetime": "lifetime",
    "lisa": "lifetime",
    "lifetime_isa": "lifetime",
    "innovative_finance": "innovative_finance",
    "innovative_finance_isa": "innovative_finance",
    "ifisa": "innovative_finance",
}


class ReconcileInputError(ValueError):
    """Raised when an input record cannot be interpreted safely."""


# ---------------------------------------------------------------------------
# Input coercion
# ---------------------------------------------------------------------------


def _decimal(value: object, name: str) -> Decimal:
    if isinstance(value, bool) or value is None:
        raise ReconcileInputError(f"{name} must be a decimal number")
    if isinstance(value, float):
        raise ReconcileInputError(f"{name} must not be a float; pass Decimal or str")
    if isinstance(value, Decimal):
        result = value
    elif isinstance(value, (int, str)):
        try:
            result = Decimal(value.strip() if isinstance(value, str) else value)
        except InvalidOperation as exc:
            raise ReconcileInputError(
                f"{name} is not a valid decimal: {value!r}"
            ) from exc
    else:
        raise ReconcileInputError(f"{name} must be a decimal number")
    if not result.is_finite():
        raise ReconcileInputError(f"{name} must be finite")
    return result


def _optional_decimal(value: object, name: str) -> Decimal | None:
    if value is None or value == "":
        return None
    return _decimal(value, name)


def _text(value: object, name: str, *, required: bool = True) -> str | None:
    if value is None:
        if required:
            raise ReconcileInputError(f"{name} is required")
        return None
    text = str(value).strip()
    if not text:
        if required:
            raise ReconcileInputError(f"{name} is required")
        return None
    return text


def _currency(value: object, name: str = "currency") -> str | None:
    text = _text(value, name, required=False)
    return text.upper() if text else None


def _kind(value: object) -> str:
    text = _text(value, "event_type")
    assert text is not None
    return text.lower().replace("-", "_").replace(" ", "_")


def _bool(value: object, name: str) -> bool:
    if value is None:
        return False
    if isinstance(value, bool):
        return value
    if isinstance(value, int) and value in (0, 1):
        return bool(value)
    if isinstance(value, str):
        lowered = value.strip().lower()
        if lowered in {"true", "yes", "1"}:
            return True
        if lowered in {"false", "no", "0", ""}:
            return False
    raise ReconcileInputError(f"{name} must be a boolean")


def _moment(value: object, name: str) -> datetime:
    """Normalise a date, datetime or ISO string to a naive UK-local datetime."""
    if isinstance(value, datetime):
        if value.tzinfo is not None:
            return value.astimezone(LONDON).replace(tzinfo=None)
        return value
    if isinstance(value, date):
        return datetime.combine(value, time())
    if isinstance(value, str):
        text = value.strip()
        if not text:
            raise ReconcileInputError(f"{name} is required")
        if text.endswith("Z"):
            text = text[:-1] + "+00:00"
        try:
            if len(text) == 10:
                return datetime.combine(date.fromisoformat(text), time())
            return _moment(datetime.fromisoformat(text), name)
        except ValueError as exc:
            raise ReconcileInputError(
                f"{name} is not a valid ISO date: {value!r}"
            ) from exc
    raise ReconcileInputError(f"{name} must be a date, datetime or ISO string")


def _optional_moment(value: object, name: str) -> datetime | None:
    if value is None or value == "":
        return None
    return _moment(value, name)


def _is_date_only(value: object) -> bool:
    if isinstance(value, datetime):
        return False
    if isinstance(value, date):
        return True
    return isinstance(value, str) and len(value.strip()) == 10


def _end_of(cutoff: datetime, original: object) -> datetime:
    """A date-only cutoff includes the whole day."""
    if _is_date_only(original):
        return datetime.combine(cutoff.date(), time(23, 59, 59, 999999))
    return cutoff


def _record(value: object) -> dict[str, Any]:
    if isinstance(value, Mapping):
        return dict(cast(Mapping[str, Any], value))
    if is_dataclass(value) and not isinstance(value, type):
        return {f.name: getattr(value, f.name) for f in fields(value)}
    if hasattr(value, "__dict__"):
        return dict(vars(value))
    raise ReconcileInputError(f"Unsupported record type: {type(value).__name__}")


def _pick(record: Mapping[str, Any], *names: str) -> Any:
    for name in names:
        if name in record and record[name] is not None:
            return record[name]
    return None


# ---------------------------------------------------------------------------
# Normalised records
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class LedgerEvent:
    """One normalised ledger event.

    ratio is new shares per old share for splits, and may be given as a
    "new:old" string. quantity_delta is a signed share change for corporate
    actions and option deliveries.
    """

    event_id: str | None
    account_id: str
    event_type: str
    occurred_at: datetime
    symbol: str | None = None
    quantity: Decimal | None = None
    price: Decimal | None = None
    amount: Decimal | None = None
    currency: str | None = None
    fees: Decimal = ZERO
    fx_rate: Decimal | None = None
    ratio: Decimal | None = None
    quantity_delta: Decimal | None = None
    cash_amount: Decimal | None = None
    to_currency: str | None = None
    to_amount: Decimal | None = None
    is_isa_transfer: bool = False
    recurring: bool = False
    sequence: int = 0
    booked_cash: Decimal | None = None

    @property
    def day(self) -> date:
        return self.occurred_at.date()


def _ratio(value: object) -> Decimal | None:
    if value is None or value == "":
        return None
    if isinstance(value, str) and ":" in value:
        new, _, old = value.partition(":")
        numerator = _decimal(new, "ratio")
        denominator = _decimal(old, "ratio")
        if denominator == 0:
            raise ReconcileInputError("ratio denominator must not be zero")
        return numerator / denominator
    return _decimal(value, "ratio")


def normalise_event(value: object, sequence: int = 0) -> LedgerEvent:
    """Coerce a mapping, dataclass or object into a LedgerEvent."""
    if isinstance(value, LedgerEvent):
        return value
    r = _record(value)
    fees = _optional_decimal(_pick(r, "fees", "commission"), "fees")
    return LedgerEvent(
        event_id=_text(_pick(r, "event_id", "id"), "event_id", required=False),
        account_id=cast(str, _text(_pick(r, "account_id", "account"), "account_id")),
        event_type=_kind(_pick(r, "event_type", "type", "kind")),
        occurred_at=_moment(
            _pick(r, "occurred_at", "timestamp", "date", "posted_at"), "occurred_at"
        ),
        symbol=_text(
            _pick(r, "symbol", "instrument", "ticker"), "symbol", required=False
        ),
        quantity=_optional_decimal(r.get("quantity"), "quantity"),
        price=_optional_decimal(r.get("price"), "price"),
        amount=_optional_decimal(r.get("amount"), "amount"),
        currency=_currency(r.get("currency")),
        fees=fees if fees is not None else ZERO,
        fx_rate=_optional_decimal(_pick(r, "fx_rate", "fx_to_base"), "fx_rate"),
        ratio=_ratio(_pick(r, "ratio", "split_ratio")),
        quantity_delta=_optional_decimal(
            _pick(r, "quantity_delta", "share_delta"), "quantity_delta"
        ),
        cash_amount=_optional_decimal(r.get("cash_amount"), "cash_amount"),
        to_currency=_currency(
            _pick(r, "to_currency", "counter_currency"), "to_currency"
        ),
        to_amount=_optional_decimal(
            _pick(r, "to_amount", "counter_amount"), "to_amount"
        ),
        is_isa_transfer=_bool(r.get("is_isa_transfer"), "is_isa_transfer"),
        recurring=_bool(_pick(r, "recurring", "is_recurring"), "recurring"),
        sequence=sequence,
    )


def events_from_ledger(rows: Iterable[Mapping]) -> tuple[LedgerEvent, ...]:
    """Adapt posted cash_flows rows for native cash and share reconciliation.

    Portfolio exclusions do not erase actual movements from account history.
    An FX trade needs both currency legs, which the ledger cannot yet supply.
    """
    events = []
    for row in rows:
        if row["status"] != "posted":
            continue
        kind = row["flow_type"]
        if kind == "fx":
            raise ReconcileInputError("FX reconciliation requires both currency legs")
        amount = _decimal(row["amount"], "amount")
        units = _optional_decimal(row.get("quantity"), "quantity")
        if kind in TRADE_TYPES and units:
            if (units > 0) != (kind == "buy"):
                raise ReconcileInputError("Trade side disagrees with signed ledger quantity")
            units = abs(units)
        elif kind == "transfer":
            if units:
                # A short position can move between brokers. The signed delta
                # is authoritative even for an incoming transfer.
                kind = "transfer_in" if units > 0 else "transfer_out"
                units = abs(units)
            else:
                kind = "adjustment"
        events.append(LedgerEvent(
            event_id=str(row["id"]), account_id=f"{row['provider']}:{row['label']}",
            event_type=kind, occurred_at=_moment(row["occurred_at"], "occurred_at"),
            symbol=row.get("instrument"), quantity=units, amount=abs(amount),
            booked_cash=amount, currency=row["currency"], sequence=len(events),
            fx_rate=(_optional_decimal(row.get("fx_to_base"), "fx_to_base")
                     if row.get("fx_target") == "GBP" else None),
        ))
    return tuple(events)


def normalise_events(events: Iterable[object]) -> list[LedgerEvent]:
    """Normalise events and return them in deterministic chronological order."""
    items = [normalise_event(e, i) for i, e in enumerate(events)]
    items.sort(key=lambda e: (e.occurred_at, e.sequence))
    return items


@dataclass(frozen=True)
class PositionSnapshot:
    """Custodian-reported closing position."""

    account_id: str
    symbol: str
    quantity: Decimal
    as_of: datetime | None = None


def normalise_position(value: object) -> PositionSnapshot:
    if isinstance(value, PositionSnapshot):
        return value
    r = _record(value)
    return PositionSnapshot(
        account_id=cast(str, _text(_pick(r, "account_id", "account"), "account_id")),
        symbol=cast(str, _text(_pick(r, "symbol", "instrument", "ticker"), "symbol")),
        quantity=_decimal(r.get("quantity"), "quantity"),
        as_of=_optional_moment(_pick(r, "as_of", "observed_at"), "as_of"),
    )


@dataclass(frozen=True)
class CashBalance:
    """Opening or custodian-reported cash balance for one account currency."""

    account_id: str
    currency: str
    amount: Decimal
    as_of: datetime | None = None


def normalise_cash(value: object) -> CashBalance:
    if isinstance(value, CashBalance):
        return value
    r = _record(value)
    currency = _currency(r.get("currency"))
    if currency is None:
        raise ReconcileInputError("currency is required")
    return CashBalance(
        account_id=cast(str, _text(_pick(r, "account_id", "account"), "account_id")),
        currency=currency,
        amount=_decimal(_pick(r, "amount", "balance"), "amount"),
        as_of=_optional_moment(_pick(r, "as_of", "observed_at"), "as_of"),
    )


@dataclass(frozen=True)
class IsaAccount:
    """An account tagged as a UK ISA."""

    account_id: str
    is_flexible: bool = False
    isa_type: str | None = None


def normalise_isa_account(value: object) -> IsaAccount:
    if isinstance(value, str):
        return IsaAccount(account_id=value)
    if isinstance(value, IsaAccount):
        return value
    r = _record(value)
    raw_type = _text(_pick(r, "isa_type"), "isa_type", required=False)
    isa_type = None
    if raw_type:
        key = raw_type.lower().replace("-", "_").replace(" ", "_")
        isa_type = _ISA_TYPE_ALIASES.get(key)
        if isa_type is None:
            raise ReconcileInputError(f"Unknown isa_type: {raw_type!r}")
    return IsaAccount(
        account_id=cast(str, _text(_pick(r, "account_id", "account"), "account_id")),
        is_flexible=_bool(_pick(r, "is_flexible", "flexible"), "is_flexible"),
        isa_type=isa_type,
    )


# ---------------------------------------------------------------------------
# Findings and serialisation
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Finding:
    """One audit finding."""

    severity: Severity
    code: str
    message: str
    account_id: str | None = None
    symbol: str | None = None
    currency: str | None = None
    details: Mapping[str, Any] = field(default_factory=lambda: dict[str, Any]())

    def to_dict(self) -> dict[str, Any]:
        return {
            "severity": self.severity,
            "code": self.code,
            "account_id": self.account_id,
            "symbol": self.symbol,
            "currency": self.currency,
            "message": self.message,
            "details": _jsonable(dict(self.details)),
        }


def _jsonable(value: object) -> Any:
    if isinstance(value, Decimal):
        return str(value)
    if isinstance(value, datetime):
        return value.isoformat()
    if isinstance(value, date):
        return value.isoformat()
    if isinstance(value, timedelta):
        return str(value)
    if is_dataclass(value) and not isinstance(value, type):
        to_dict = getattr(value, "to_dict", None)
        if callable(to_dict):
            return to_dict()
        return {f.name: _jsonable(getattr(value, f.name)) for f in fields(value)}
    if isinstance(value, Mapping):
        mapping = cast(Mapping[object, object], value)
        return {str(k): _jsonable(v) for k, v in mapping.items()}
    if isinstance(value, (list, tuple)):
        return [_jsonable(v) for v in cast(Iterable[object], value)]
    return value


def _finding_sort_key(f: Finding) -> tuple[int, str, str, str, str, str]:
    return (
        _SEVERITY_ORDER[f.severity],
        f.code,
        f.account_id or "",
        f.symbol or "",
        f.currency or "",
        f.message,
    )


def sort_findings(findings: Iterable[Finding]) -> list[Finding]:
    return sorted(findings, key=_finding_sort_key)


def _event_ref(event: LedgerEvent) -> dict[str, Any]:
    return {
        "event_id": event.event_id,
        "event_type": event.event_type,
        "occurred_at": event.occurred_at,
    }


# ---------------------------------------------------------------------------
# 1. Position share-count reconciliation
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class PositionDifference:
    account_id: str
    symbol: str
    ledger_qty: Decimal | None
    custodian_qty: Decimal | None
    diff_qty: Decimal
    status: str  # matched | mismatch | missing_at_custodian | missing_in_ledger
    as_of: datetime | None = None

    def to_dict(self) -> dict[str, Any]:
        return cast(
            dict[str, Any],
            _jsonable(
                {
                    "account_id": self.account_id,
                    "symbol": self.symbol,
                    "ledger_qty": self.ledger_qty,
                    "custodian_qty": self.custodian_qty,
                    "diff_qty": self.diff_qty,
                    "status": self.status,
                    "as_of": self.as_of,
                }
            ),
        )


@dataclass(frozen=True)
class PositionReconciliation:
    positions: tuple[PositionDifference, ...]
    findings: tuple[Finding, ...]
    ledger_positions: Mapping[tuple[str, str], Decimal]

    @property
    def ok(self) -> bool:
        return not any(f.severity == SEVERITY_ERROR for f in self.findings)

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "positions": [p.to_dict() for p in self.positions],
            "findings": [f.to_dict() for f in self.findings],
        }


def _split_ratio(event: LedgerEvent, findings: list[Finding] | None) -> Decimal | None:
    ratio = event.ratio
    if ratio is None or ratio <= 0:
        if findings is not None:
            findings.append(
                Finding(
                    SEVERITY_ERROR,
                    "invalid_split_ratio",
                    f"Split event on {event.symbol} has no positive ratio",
                    event.account_id,
                    event.symbol,
                    details=_event_ref(event),
                )
            )
        return None
    if event.event_type == "reverse_split" and ratio > 1:
        # Given as the "1-for-N" factor N: one new share per N old shares.
        ratio = 1 / ratio
    return ratio


def _apply_position(
    holdings: dict[tuple[str, str], Decimal],
    event: LedgerEvent,
    findings: list[Finding] | None,
) -> None:
    kind = event.event_type
    if kind not in POSITION_TYPES:
        return
    if event.symbol is None:
        if findings is not None:
            findings.append(
                Finding(
                    SEVERITY_ERROR,
                    "missing_symbol",
                    f"{kind} event has no symbol",
                    event.account_id,
                    details=_event_ref(event),
                )
            )
        return
    key = (event.account_id, event.symbol)
    qty = event.quantity
    current = holdings.get(key, ZERO)
    if kind in BUY_TYPES or kind in TRANSFER_IN_TYPES:
        holdings[key] = current + (abs(qty) if qty is not None else ZERO)
    elif kind in SELL_TYPES or kind in TRANSFER_OUT_TYPES:
        holdings[key] = current - (abs(qty) if qty is not None else ZERO)
    elif kind in SPLIT_TYPES:
        ratio = _split_ratio(event, findings)
        if ratio is not None:
            holdings[key] = current * ratio
    elif kind in CORPORATE_TYPES:
        result = current
        if event.ratio is not None:
            ratio = _split_ratio(event, findings)
            if ratio is not None:
                result = result * ratio
        delta = event.quantity_delta if event.quantity_delta is not None else qty
        if delta is not None:
            result += delta
        holdings[key] = result
    elif kind in OPTION_CLOSE_TYPES:
        if qty is None and kind == "option_expiry":
            holdings[key] = ZERO
        elif qty is not None:
            # Closing contracts moves the option position toward zero.
            close = abs(qty)
            if current < 0:
                holdings[key] = min(ZERO, current + close)
            else:
                holdings[key] = max(ZERO, current - close)
    elif kind in DELIVERY_TYPES:
        delta = event.quantity_delta if event.quantity_delta is not None else qty
        if delta is not None:
            holdings[key] = current + delta


def replay_positions(
    events: Iterable[object],
    *,
    as_of: date | datetime | str | None = None,
) -> tuple[dict[tuple[str, str], Decimal], list[Finding]]:
    """Replay share counts per (account_id, symbol).

    Events after as_of are ignored. Returns the positions and any findings
    raised while replaying (invalid split ratios, missing symbols).
    """
    cutoff = _optional_moment(as_of, "as_of")
    holdings: dict[tuple[str, str], Decimal] = {}
    findings: list[Finding] = []
    for event in normalise_events(events):
        if cutoff is not None and event.occurred_at > _end_of(cutoff, as_of):
            continue
        _apply_position(holdings, event, findings)
    return holdings, findings


def reconcile_positions(
    events: Iterable[object],
    custodian_positions: Iterable[object],
    *,
    tolerance: Decimal | str = DEFAULT_POSITION_TOLERANCE,
    as_of: date | datetime | str | None = None,
) -> PositionReconciliation:
    """Compare replayed ledger share counts with custodian-reported positions."""
    tol = abs(_decimal(tolerance, "tolerance"))
    ledger, findings = replay_positions(events, as_of=as_of)
    reported: dict[tuple[str, str], PositionSnapshot] = {}
    for raw in custodian_positions:
        snap = normalise_position(raw)
        key = (snap.account_id, snap.symbol)
        if key in reported:
            findings.append(
                Finding(
                    SEVERITY_WARNING,
                    "duplicate_custodian_position",
                    f"Custodian reported {snap.symbol} more than once for {snap.account_id}",
                    snap.account_id,
                    snap.symbol,
                )
            )
            prev = reported[key]
            snap = PositionSnapshot(
                snap.account_id, snap.symbol, prev.quantity + snap.quantity, snap.as_of
            )
        reported[key] = snap

    rows: list[PositionDifference] = []
    for key in sorted(set(ledger) | set(reported)):
        account_id, symbol = key
        in_ledger = key in ledger
        in_custodian = key in reported
        ledger_qty = ledger.get(key, ZERO)
        custodian_qty = reported[key].quantity if in_custodian else ZERO
        snap_as_of = reported[key].as_of if in_custodian else None
        diff = ledger_qty - custodian_qty
        ledger_open = in_ledger and abs(ledger_qty) > tol
        custodian_open = in_custodian and abs(custodian_qty) > tol
        if abs(diff) <= tol:
            if ledger_open or custodian_open:
                rows.append(
                    PositionDifference(
                        account_id,
                        symbol,
                        ledger_qty,
                        custodian_qty if in_custodian else None,
                        diff,
                        "matched",
                        snap_as_of,
                    )
                )
            continue
        if not custodian_open:
            status, code = "missing_at_custodian", "position_missing_at_custodian"
            message = (
                f"Ledger holds {ledger_qty} {symbol} in {account_id} "
                "but the custodian reports no position"
            )
        elif not ledger_open:
            status, code = "missing_in_ledger", "position_missing_in_ledger"
            message = (
                f"Custodian reports {custodian_qty} {symbol} in {account_id} "
                "but the ledger holds none"
            )
        else:
            status, code = "mismatch", "position_mismatch"
            message = (
                f"{symbol} in {account_id}: ledger {ledger_qty} vs custodian "
                f"{custodian_qty} (diff {diff})"
            )
        rows.append(
            PositionDifference(
                account_id,
                symbol,
                ledger_qty if in_ledger else None,
                custodian_qty if in_custodian else None,
                diff,
                status,
                snap_as_of,
            )
        )
        findings.append(
            Finding(
                SEVERITY_ERROR,
                code,
                message,
                account_id,
                symbol,
                details={
                    "ledger_qty": ledger_qty if in_ledger else None,
                    "custodian_qty": custodian_qty if in_custodian else None,
                    "diff_qty": diff,
                    "tolerance": tol,
                },
            )
        )
    return PositionReconciliation(
        tuple(rows), tuple(sort_findings(findings)), dict(ledger)
    )


# ---------------------------------------------------------------------------
# 2. Multi-currency cash reconciliation
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class CashDifference:
    account_id: str
    currency: str
    ledger_amount: Decimal | None
    custodian_amount: Decimal | None
    diff_amount: Decimal
    status: str

    def to_dict(self) -> dict[str, Any]:
        return cast(
            dict[str, Any],
            _jsonable(
                {
                    "account_id": self.account_id,
                    "currency": self.currency,
                    "ledger_amount": self.ledger_amount,
                    "custodian_amount": self.custodian_amount,
                    "diff_amount": self.diff_amount,
                    "status": self.status,
                }
            ),
        )


@dataclass(frozen=True)
class CashReconciliation:
    balances: tuple[CashDifference, ...]
    findings: tuple[Finding, ...]
    ledger_balances: Mapping[tuple[str, str], Decimal]

    @property
    def ok(self) -> bool:
        return not any(f.severity == SEVERITY_ERROR for f in self.findings)

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "balances": [b.to_dict() for b in self.balances],
            "findings": [f.to_dict() for f in self.findings],
        }


def _trade_value(event: LedgerEvent) -> Decimal | None:
    if event.amount is not None:
        return abs(event.amount)
    if event.quantity is not None and event.price is not None:
        return abs(event.quantity) * abs(event.price)
    return None


def cash_effects(event: LedgerEvent) -> list[tuple[str, Decimal]]:
    """Signed cash movements (currency, delta) produced by an event."""
    kind = event.event_type
    if event.booked_cash is not None and event.currency:
        return [(event.currency, event.booked_cash)]
    if kind not in CASH_TYPES:
        return []
    currency = event.currency
    amount = event.amount
    fees = abs(event.fees)

    if kind in FX_TYPES:
        effects: list[tuple[str, Decimal]] = []
        if currency is not None and amount is not None:
            effects.append((currency, -abs(amount)))
        received = event.to_amount
        if received is None and amount is not None and event.fx_rate is not None:
            received = abs(amount) * event.fx_rate
        if event.to_currency is not None and received is not None:
            effects.append((event.to_currency, abs(received)))
        return effects

    if currency is None:
        return []

    if kind in BUY_TYPES:
        value = _trade_value(event)
        return [(currency, -(value + fees))] if value is not None else []
    if kind in SELL_TYPES:
        value = _trade_value(event)
        return [(currency, value - fees)] if value is not None else []
    if kind in DELIVERY_TYPES:
        value = _trade_value(event)
        if value is None:
            return []
        delta = (
            event.quantity_delta if event.quantity_delta is not None else event.quantity
        )
        if delta is not None and delta < 0:
            return [(currency, value - fees)]  # shares delivered away: proceeds
        return [(currency, -(value + fees))]  # shares received: cost
    if kind in DEPOSIT_TYPES or kind in DIVIDEND_TYPES or kind in INTEREST_TYPES:
        return [(currency, abs(amount) - fees)] if amount is not None else []
    if kind in WITHDRAWAL_TYPES or kind in FEE_TYPES or kind in TAX_TYPES:
        return [(currency, -(abs(amount) + fees))] if amount is not None else []
    if kind in ADJUSTMENT_TYPES:
        return [(currency, amount)] if amount is not None else []
    if kind in CORPORATE_TYPES:
        return [(currency, event.cash_amount)] if event.cash_amount is not None else []
    if kind in TRANSFER_IN_TYPES or kind in TRANSFER_OUT_TYPES:
        # Cash transfers carry an amount and no symbol; share transfers move no
        # cash unless cash_amount is given explicitly.
        if event.cash_amount is not None:
            return [(currency, event.cash_amount)]
        if event.symbol is None and amount is not None:
            signed = abs(amount) if kind in TRANSFER_IN_TYPES else -abs(amount)
            return [(currency, signed)]
        return []
    return []


def replay_cash(
    events: Iterable[object],
    opening_balances: Iterable[object] = (),
    *,
    as_of: date | datetime | str | None = None,
) -> dict[tuple[str, str], Decimal]:
    """Replay cash per (account_id, currency) from openings and events."""
    cutoff = _optional_moment(as_of, "as_of")
    balances: dict[tuple[str, str], Decimal] = {}
    for raw in opening_balances:
        opening = normalise_cash(raw)
        key = (opening.account_id, opening.currency)
        balances[key] = balances.get(key, ZERO) + opening.amount
    for event in normalise_events(events):
        if cutoff is not None and event.occurred_at > _end_of(cutoff, as_of):
            continue
        for currency, delta in cash_effects(event):
            key = (event.account_id, currency)
            balances[key] = balances.get(key, ZERO) + delta
    return balances


def reconcile_cash(
    events: Iterable[object],
    custodian_balances: Iterable[object],
    opening_balances: Iterable[object] = (),
    *,
    tolerance: Decimal | str = DEFAULT_CASH_TOLERANCE,
    as_of: date | datetime | str | None = None,
) -> CashReconciliation:
    """Compare replayed cash balances with custodian-reported closing cash."""
    tol = abs(_decimal(tolerance, "tolerance"))
    ledger = replay_cash(events, opening_balances, as_of=as_of)
    findings: list[Finding] = []
    reported: dict[tuple[str, str], CashBalance] = {}
    for raw in custodian_balances:
        bal = normalise_cash(raw)
        key = (bal.account_id, bal.currency)
        if key in reported:
            findings.append(
                Finding(
                    SEVERITY_WARNING,
                    "duplicate_custodian_cash",
                    f"Custodian reported {bal.currency} cash more than once for {bal.account_id}",
                    bal.account_id,
                    currency=bal.currency,
                )
            )
        reported[key] = bal

    rows: list[CashDifference] = []
    for key in sorted(set(ledger) | set(reported)):
        account_id, currency = key
        in_ledger = key in ledger
        in_custodian = key in reported
        ledger_amount = ledger.get(key, ZERO)
        custodian_amount = reported[key].amount if in_custodian else ZERO
        diff = ledger_amount - custodian_amount
        ledger_open = in_ledger and abs(ledger_amount) > tol
        custodian_open = in_custodian and abs(custodian_amount) > tol
        if abs(diff) <= tol:
            status = "matched"
        elif not custodian_open:
            status = "missing_at_custodian"
        elif not ledger_open:
            status = "missing_in_ledger"
        else:
            status = "mismatch"
        rows.append(
            CashDifference(
                account_id,
                currency,
                ledger_amount if in_ledger else None,
                custodian_amount if in_custodian else None,
                diff,
                status,
            )
        )
        if status != "matched":
            findings.append(
                Finding(
                    SEVERITY_ERROR,
                    f"cash_{status}",
                    f"{currency} cash in {account_id}: ledger {ledger_amount} vs custodian "
                    f"{custodian_amount} (diff {diff})",
                    account_id,
                    currency=currency,
                    details={
                        "ledger_amount": ledger_amount if in_ledger else None,
                        "custodian_amount": custodian_amount if in_custodian else None,
                        "diff_amount": diff,
                        "tolerance": tol,
                    },
                )
            )
    return CashReconciliation(tuple(rows), tuple(sort_findings(findings)), ledger)


# ---------------------------------------------------------------------------
# 3. Ledger hygiene and anomaly checks
# ---------------------------------------------------------------------------


def _duplicate_amount(event: LedgerEvent) -> Decimal | None:
    if event.amount is not None:
        return event.amount
    if event.quantity is not None and event.price is not None:
        return event.quantity * event.price
    return event.quantity


def check_ledger_hygiene(
    events: Iterable[object],
    *,
    base_currency: str = DEFAULT_BASE_CURRENCY,
    duplicate_window: timedelta = DEFAULT_DUPLICATE_WINDOW,
    opening_balances: Iterable[object] = (),
    margin_accounts: Iterable[str] = (),
    as_of: date | datetime | str | None = None,
    valuation_dates: Iterable[object] = (),
    stale_days: int = DEFAULT_STALE_DAYS,
    cash_tolerance: Decimal | str = DEFAULT_CASH_TOLERANCE,
) -> list[Finding]:
    """Run duplicate, chronology and integrity checks over a ledger."""
    items = normalise_events(events)
    openings = [normalise_cash(raw) for raw in opening_balances]
    findings: list[Finding] = []
    base = base_currency.upper()
    cash_tol = abs(_decimal(cash_tolerance, "cash_tolerance"))
    margin = set(margin_accounts)
    report_at = _optional_moment(as_of, "as_of")
    report_end = _end_of(report_at, as_of) if report_at is not None else None

    # Exact duplicate IDs within the same account.
    seen_ids: dict[tuple[str, str], list[LedgerEvent]] = defaultdict(list)
    for event in items:
        if event.event_id:
            seen_ids[(event.account_id, event.event_id)].append(event)
    for (account_id, event_id), group in sorted(seen_ids.items()):
        if len(group) > 1:
            findings.append(
                Finding(
                    SEVERITY_ERROR,
                    "duplicate_event_id",
                    f"Event id {event_id} appears {len(group)} times in {account_id}",
                    account_id,
                    group[0].symbol,
                    group[0].currency,
                    details={"event_id": event_id, "count": len(group)},
                )
            )

    # Near-duplicates: same account, type, symbol, currency and amount within
    # the window. Events flagged recurring are intentionally repeated.
    buckets: dict[
        tuple[str, str, str | None, str | None, Decimal | None], list[LedgerEvent]
    ] = defaultdict(list)
    for event in items:
        if event.recurring:
            continue
        buckets[
            (
                event.account_id,
                event.event_type,
                event.symbol,
                event.currency,
                _duplicate_amount(event),
            )
        ].append(event)
    for group in buckets.values():
        for i, first in enumerate(group):
            for second in group[i + 1 :]:
                gap = second.occurred_at - first.occurred_at
                if gap > duplicate_window:
                    break
                if first.event_id and first.event_id == second.event_id:
                    continue  # already reported as a duplicate id
                findings.append(
                    Finding(
                        SEVERITY_WARNING,
                        "near_duplicate_event",
                        f"Possible duplicate {first.event_type} in {first.account_id} "
                        f"at {first.occurred_at.isoformat()} and {second.occurred_at.isoformat()}",
                        first.account_id,
                        first.symbol,
                        first.currency,
                        details={
                            "event_ids": [first.event_id, second.event_id],
                            "gap_seconds": int(gap.total_seconds()),
                            "amount": _duplicate_amount(first),
                        },
                    )
                )

    for event in items:
        kind = event.event_type
        ref = _event_ref(event)
        if kind in TRADE_TYPES:
            if event.quantity is None or event.quantity == 0:
                findings.append(
                    Finding(
                        SEVERITY_ERROR,
                        "invalid_trade_quantity",
                        f"{kind} of {event.symbol} has zero or missing quantity",
                        event.account_id,
                        event.symbol,
                        event.currency,
                        ref,
                    )
                )
            elif event.quantity < 0:
                findings.append(
                    Finding(
                        SEVERITY_WARNING,
                        "negative_trade_quantity",
                        f"{kind} of {event.symbol} has a negative quantity {event.quantity}",
                        event.account_id,
                        event.symbol,
                        event.currency,
                        ref,
                    )
                )
            if event.price is not None and event.price <= 0:
                findings.append(
                    Finding(
                        SEVERITY_ERROR,
                        "invalid_trade_price",
                        f"{kind} of {event.symbol} has a non-positive price {event.price}",
                        event.account_id,
                        event.symbol,
                        event.currency,
                        ref,
                    )
                )
            elif event.price is None and event.amount is None:
                findings.append(
                    Finding(
                        SEVERITY_WARNING,
                        "missing_trade_price",
                        f"{kind} of {event.symbol} has neither price nor amount",
                        event.account_id,
                        event.symbol,
                        event.currency,
                        ref,
                    )
                )
        if (
            event.currency is not None
            and event.currency != base
            and event.fx_rate is None
            and kind in CASH_TYPES
            and cash_effects(event)
        ):
            findings.append(
                Finding(
                    SEVERITY_WARNING,
                    "missing_fx_rate",
                    f"{kind} in {event.currency} has no FX rate to {base}",
                    event.account_id,
                    event.symbol,
                    event.currency,
                    ref,
                )
            )
        if report_end is not None and event.occurred_at > report_end:
            findings.append(
                Finding(
                    SEVERITY_WARNING,
                    "future_dated_event",
                    f"{kind} dated {event.occurred_at.isoformat()} is after "
                    f"{report_end.isoformat()}",
                    event.account_id,
                    event.symbol,
                    event.currency,
                    ref,
                )
            )

    # Negative running cash.
    cash: dict[tuple[str, str], Decimal] = {}
    for opening in openings:
        key = (opening.account_id, opening.currency)
        cash[key] = cash.get(key, ZERO) + opening.amount
    flagged_cash: set[tuple[str, str]] = set()
    for event in items:
        for currency, delta in cash_effects(event):
            key = (event.account_id, currency)
            cash[key] = cash.get(key, ZERO) + delta
            if (
                cash[key] < -cash_tol
                and key not in flagged_cash
                and key[0] not in margin
            ):
                flagged_cash.add(key)
                findings.append(
                    Finding(
                        SEVERITY_WARNING,
                        "negative_cash",
                        f"{currency} cash in {event.account_id} goes negative "
                        f"({cash[key]}) after {event.event_type} on "
                        f"{event.occurred_at.isoformat()}",
                        event.account_id,
                        event.symbol,
                        currency,
                        details={**_event_ref(event), "balance": cash[key]},
                    )
                )

    # Short positions in accounts that are not margin-enabled.
    holdings: dict[tuple[str, str], Decimal] = {}
    flagged_short: set[tuple[str, str]] = set()
    for event in items:
        if event.event_type not in POSITION_TYPES or event.symbol is None:
            continue
        _apply_position(holdings, event, None)
        key = (event.account_id, event.symbol)
        if holdings.get(key, ZERO) < 0 and key not in flagged_short:
            flagged_short.add(key)
            if event.account_id not in margin:
                findings.append(
                    Finding(
                        SEVERITY_WARNING,
                        "short_without_margin",
                        f"{event.symbol} in {event.account_id} goes short ({holdings[key]})",
                        event.account_id,
                        event.symbol,
                        details={**_event_ref(event), "quantity": holdings[key]},
                    )
                )

    # Stale valuations.
    if report_at is not None:
        for raw in valuation_dates:
            if (
                isinstance(raw, (Mapping,))
                or is_dataclass(raw)
                or hasattr(raw, "__dict__")
            ):
                r = _record(raw)
                moment = _optional_moment(_pick(r, "as_of", "observed_at"), "as_of")
                account_id = _text(
                    _pick(r, "account_id", "account"), "account_id", required=False
                )
                symbol = _text(_pick(r, "symbol"), "symbol", required=False)
                currency = _currency(r.get("currency"))
            else:
                moment = _optional_moment(raw, "as_of")
                account_id = symbol = currency = None
            if moment is None:
                continue
            age = (report_at.date() - moment.date()).days
            if age > stale_days:
                findings.append(
                    Finding(
                        SEVERITY_WARNING,
                        "stale_valuation",
                        f"Valuation dated {moment.date().isoformat()} is {age} days old",
                        account_id,
                        symbol,
                        currency,
                        details={
                            "as_of": moment,
                            "age_days": age,
                            "stale_days": stale_days,
                        },
                    )
                )
    return sort_findings(findings)


# ---------------------------------------------------------------------------
# 4. UK ISA subscription allowance auditor
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class IsaAccountYear:
    account_id: str
    isa_type: str | None
    is_flexible: bool
    subscribed_gbp: Decimal
    deposits_gbp: Decimal
    withdrawals_gbp: Decimal
    transfers_in_gbp: Decimal

    def to_dict(self) -> dict[str, Any]:
        return cast(
            dict[str, Any],
            _jsonable(
                {
                    "account_id": self.account_id,
                    "isa_type": self.isa_type,
                    "is_flexible": self.is_flexible,
                    "subscribed_gbp": self.subscribed_gbp,
                    "deposits_gbp": self.deposits_gbp,
                    "withdrawals_gbp": self.withdrawals_gbp,
                    "transfers_in_gbp": self.transfers_in_gbp,
                }
            ),
        )


@dataclass(frozen=True)
class IsaYearSummary:
    tax_year: str
    allowance_gbp: Decimal
    subscribed_gbp: Decimal
    remaining_gbp: Decimal
    over_subscribed_gbp: Decimal
    by_account: tuple[IsaAccountYear, ...]
    lisa_subscribed_gbp: Decimal = ZERO
    lisa_limit_gbp: Decimal = LISA_LIMIT_GBP

    def to_dict(self) -> dict[str, Any]:
        return {
            "tax_year": self.tax_year,
            "allowance_gbp": str(self.allowance_gbp),
            "subscribed_gbp": str(self.subscribed_gbp),
            "remaining_gbp": str(self.remaining_gbp),
            "over_subscribed_gbp": str(self.over_subscribed_gbp),
            "lisa_subscribed_gbp": str(self.lisa_subscribed_gbp),
            "lisa_limit_gbp": str(self.lisa_limit_gbp),
            "by_account": [a.to_dict() for a in self.by_account],
        }


@dataclass(frozen=True)
class IsaAudit:
    years: tuple[IsaYearSummary, ...]
    findings: tuple[Finding, ...]

    @property
    def ok(self) -> bool:
        return not any(f.severity == SEVERITY_ERROR for f in self.findings)

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "years": [y.to_dict() for y in self.years],
            "findings": [f.to_dict() for f in self.findings],
        }


def _gbp_amount(event: LedgerEvent, findings: list[Finding]) -> Decimal | None:
    if event.amount is None:
        findings.append(
            Finding(
                SEVERITY_WARNING,
                "isa_event_missing_amount",
                f"{event.event_type} in ISA {event.account_id} has no amount",
                event.account_id,
                currency=event.currency,
                details=_event_ref(event),
            )
        )
        return None
    amount = abs(event.amount)
    if event.currency is None or event.currency == "GBP":
        return amount
    if event.fx_rate is None:
        findings.append(
            Finding(
                SEVERITY_ERROR,
                "isa_missing_fx_rate",
                f"{event.event_type} in {event.currency} in ISA {event.account_id} "
                "has no FX rate to GBP",
                event.account_id,
                currency=event.currency,
                details=_event_ref(event),
            )
        )
        return None
    return amount * event.fx_rate


def audit_isa_allowance(
    events: Iterable[object],
    isa_accounts: Iterable[object],
    *,
    allowance_gbp: Decimal | str = ISA_ALLOWANCE_GBP,
    lisa_limit_gbp: Decimal | str = LISA_LIMIT_GBP,
    low_remaining_gbp: Decimal | str = ISA_LOW_REMAINING_GBP,
    allowances_by_year: Mapping[str, Decimal | str] | None = None,
) -> IsaAudit:
    """Compute ISA subscriptions per UK tax year and flag breaches.

    Non-flexible ISAs count gross subscriptions. Flexible ISAs net same-tax-year
    withdrawals from the same account against that year's subscriptions, floored
    at zero. ISA transfers never consume allowance.
    """
    default_allowance = _decimal(allowance_gbp, "allowance_gbp")
    lisa_limit = _decimal(lisa_limit_gbp, "lisa_limit_gbp")
    low_remaining = _decimal(low_remaining_gbp, "low_remaining_gbp")
    overrides = {
        k: _decimal(v, "allowances_by_year")
        for k, v in (allowances_by_year or {}).items()
    }
    accounts: dict[str, IsaAccount] = {}
    for raw in isa_accounts:
        account = normalise_isa_account(raw)
        accounts[account.account_id] = account

    findings: list[Finding] = []
    deposits: dict[tuple[int, str], Decimal] = defaultdict(lambda: ZERO)
    withdrawals: dict[tuple[int, str], Decimal] = defaultdict(lambda: ZERO)
    transfers: dict[tuple[int, str], Decimal] = defaultdict(lambda: ZERO)

    for event in normalise_events(events):
        if event.account_id not in accounts:
            continue
        kind = event.event_type
        is_deposit = kind in DEPOSIT_TYPES or (
            kind in TRANSFER_IN_TYPES and event.symbol is None
        )
        is_withdrawal = kind in WITHDRAWAL_TYPES or (
            kind in TRANSFER_OUT_TYPES and event.symbol is None
        )
        if not (is_deposit or is_withdrawal):
            continue
        amount = _gbp_amount(event, findings)
        if amount is None:
            continue
        key = (tax_year_start(event.day), event.account_id)
        if event.is_isa_transfer:
            if is_deposit:
                transfers[key] += amount
            continue
        if is_deposit:
            deposits[key] += amount
        else:
            withdrawals[key] += amount

    starts = (
        {k[0] for k in deposits}
        | {k[0] for k in withdrawals}
        | {k[0] for k in transfers}
    )
    summaries: list[IsaYearSummary] = []
    for start in sorted(starts):
        label = _year_label(start)
        allowance = overrides.get(label, default_allowance)
        rows: list[IsaAccountYear] = []
        total = ZERO
        lisa_total = ZERO
        for account_id in sorted(accounts):
            account = accounts[account_id]
            key = (start, account_id)
            dep = deposits.get(key, ZERO)
            wd = withdrawals.get(key, ZERO)
            tr = transfers.get(key, ZERO)
            if dep == 0 and wd == 0 and tr == 0:
                continue
            subscribed = max(ZERO, dep - wd) if account.is_flexible else dep
            rows.append(
                IsaAccountYear(
                    account_id,
                    account.isa_type,
                    account.is_flexible,
                    subscribed,
                    dep,
                    wd,
                    tr,
                )
            )
            total += subscribed
            if account.isa_type == "lifetime":
                lisa_total += subscribed
        remaining = max(ZERO, allowance - total)
        over = max(ZERO, total - allowance)
        summaries.append(
            IsaYearSummary(
                label,
                allowance,
                total,
                remaining,
                over,
                tuple(rows),
                lisa_total,
                lisa_limit,
            )
        )
        if over > 0:
            findings.append(
                Finding(
                    SEVERITY_ERROR,
                    "isa_over_subscribed",
                    f"ISA subscriptions of {total} GBP in {label} exceed the {allowance} GBP "
                    f"allowance by {over} GBP",
                    details={
                        "tax_year": label,
                        "subscribed_gbp": total,
                        "over_subscribed_gbp": over,
                    },
                )
            )
        elif remaining < low_remaining:
            findings.append(
                Finding(
                    SEVERITY_WARNING,
                    "isa_allowance_low",
                    f"Only {remaining} GBP of the {label} ISA allowance remains",
                    details={"tax_year": label, "remaining_gbp": remaining},
                )
            )
        if lisa_total > lisa_limit:
            findings.append(
                Finding(
                    SEVERITY_ERROR,
                    "lisa_over_subscribed",
                    f"Lifetime ISA subscriptions of {lisa_total} GBP in {label} exceed the "
                    f"{lisa_limit} GBP LISA limit by {lisa_total - lisa_limit} GBP",
                    details={
                        "tax_year": label,
                        "lisa_subscribed_gbp": lisa_total,
                        "lisa_limit_gbp": lisa_limit,
                    },
                )
            )
    return IsaAudit(tuple(summaries), tuple(sort_findings(findings)))


# ---------------------------------------------------------------------------
# 5. Unified report
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class ReconciliationReport:
    findings: tuple[Finding, ...]
    positions: PositionReconciliation | None = None
    cash: CashReconciliation | None = None
    isa: IsaAudit | None = None
    as_of: datetime | None = None

    @property
    def ok(self) -> bool:
        return not any(f.severity == SEVERITY_ERROR for f in self.findings)

    @property
    def summary(self) -> dict[str, int]:
        counts = {"error": 0, "warning": 0, "info": 0}
        for f in self.findings:
            counts[f.severity] += 1
        counts["total"] = len(self.findings)
        return counts

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "summary": dict(self.summary),
            "as_of": self.as_of.isoformat() if self.as_of else None,
            "findings": [f.to_dict() for f in self.findings],
            "positions": self.positions.to_dict() if self.positions else None,
            "cash": self.cash.to_dict() if self.cash else None,
            "isa": self.isa.to_dict() if self.isa else None,
        }


def build_report(
    events: Iterable[object],
    *,
    custodian_positions: Iterable[object] | None = None,
    custodian_cash: Iterable[object] | None = None,
    opening_cash: Iterable[object] = (),
    isa_accounts: Iterable[object] | None = None,
    base_currency: str = DEFAULT_BASE_CURRENCY,
    position_tolerance: Decimal | str = DEFAULT_POSITION_TOLERANCE,
    cash_tolerance: Decimal | str = DEFAULT_CASH_TOLERANCE,
    duplicate_window: timedelta = DEFAULT_DUPLICATE_WINDOW,
    margin_accounts: Iterable[str] = (),
    as_of: date | datetime | str | None = None,
    stale_days: int = DEFAULT_STALE_DAYS,
) -> ReconciliationReport:
    """Run every enabled audit and return one combined report."""
    ledger = list(events)
    openings = list(opening_cash)
    findings: list[Finding] = []

    positions = None
    reported_positions: list[object] = []
    if custodian_positions is not None:
        reported_positions = list(custodian_positions)
        positions = reconcile_positions(
            ledger, reported_positions, tolerance=position_tolerance, as_of=as_of
        )
        findings.extend(positions.findings)

    cash = None
    reported_cash: list[object] = []
    if custodian_cash is not None:
        reported_cash = list(custodian_cash)
        cash = reconcile_cash(
            ledger, reported_cash, openings, tolerance=cash_tolerance, as_of=as_of
        )
        findings.extend(cash.findings)

    findings.extend(
        check_ledger_hygiene(
            ledger,
            base_currency=base_currency,
            duplicate_window=duplicate_window,
            opening_balances=openings,
            margin_accounts=margin_accounts,
            as_of=as_of,
            valuation_dates=[*reported_positions, *reported_cash],
            stale_days=stale_days,
            cash_tolerance=cash_tolerance,
        )
    )

    isa = None
    if isa_accounts is not None:
        isa = audit_isa_allowance(ledger, isa_accounts)
        findings.extend(isa.findings)

    unique: dict[tuple[str, str, str | None, str | None, str | None], Finding] = {}
    for f in findings:
        unique.setdefault((f.code, f.message, f.account_id, f.symbol, f.currency), f)
    return ReconciliationReport(
        tuple(sort_findings(unique.values())),
        positions,
        cash,
        isa,
        _optional_moment(as_of, "as_of"),
    )
