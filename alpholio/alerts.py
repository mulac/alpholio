"""Portfolio snapshot diff, drift and deterministic alerting engine.

Standalone, pure standard library and strictly typed. Every monetary,
quantity and percentage input is handled as decimal.Decimal; float inputs
are rejected with TypeError so binary rounding never enters a calculation.
Result dataclasses are frozen and expose to_dict(), which is
JSON-serialisable with Decimal values as strings and dates as ISO strings.

Conventions
-----------
* Weights are percentages of the snapshot total value in GBP (20 means 20%).
  Weight shifts are differences of weights, in percentage points (pp).
* A position's weight is value_gbp / total_value_gbp * 100. When the total
  is zero or negative, weights and weight shifts are None.
* Position value change is (curr - prev) / abs(prev) * 100 for a position
  held in both snapshots. A continuing position is a material move when the
  absolute value change is at least material_move_pct. Added and removed
  positions are material when their weight reaches material_move_pct.
* Maximum thresholds (concentration, currency, cash) are breached only when
  the metric is strictly above the maximum. Drawdown thresholds trigger
  when the drawdown is at least the threshold.
* Currency exposure groups positions by their currency field and divides by
  the snapshot total, so cash counts towards the base currency.
* The UK tax year ends on 5 April. When no tax_year_end_date is given it is
  derived from the snapshot date.
* Alert keys are "<category>:<subject>:<severity>". Deduplication matches
  alerts on category and subject, so a severity change keeps the identity.

Illustrations only; not investment or tax advice.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, fields, is_dataclass
from datetime import date, datetime, time
from decimal import Decimal, InvalidOperation, localcontext
from typing import Any, Literal, cast

ZERO = Decimal(0)
HUNDRED = Decimal(100)
PRECISION = 50

Severity = Literal["info", "warning", "critical"]
SEVERITY_RANK: dict[str, int] = {"info": 0, "warning": 1, "critical": 2}

ChangeKind = Literal["added", "removed", "increased", "decreased", "unchanged"]


class AlertInputError(ValueError):
    """Raised when an input cannot be interpreted safely."""


# ---------------------------------------------------------------------------
# Input helpers and serialisation
# ---------------------------------------------------------------------------


def _decimal(value: object, name: str) -> Decimal:
    if isinstance(value, float):
        raise TypeError(f"{name} must not be a float; pass Decimal, int or str")
    if isinstance(value, bool) or value is None:
        raise AlertInputError(f"{name} must be a decimal number")
    if isinstance(value, Decimal):
        result = value
    elif isinstance(value, (int, str)):
        try:
            result = Decimal(value)
        except InvalidOperation as exc:
            raise AlertInputError(f"{name} is not a valid decimal: {value!r}") from exc
    else:
        raise AlertInputError(f"{name} must be a decimal number")
    if not result.is_finite():
        raise AlertInputError(f"{name} must be finite")
    return result


def _optional_decimal(value: object, name: str) -> Decimal | None:
    if value is None:
        return None
    return _decimal(value, name)


def _non_negative(value: object, name: str) -> Decimal:
    result = _decimal(value, name)
    if result < ZERO:
        raise AlertInputError(f"{name} must not be negative")
    return result


def _text(value: object, name: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise AlertInputError(f"{name} must be a non-empty string")
    return value.strip().upper()


def _int(value: object, name: str, *, minimum: int = 0) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise AlertInputError(f"{name} must be an integer")
    if value < minimum:
        raise AlertInputError(f"{name} must be at least {minimum}")
    return value


def _date(value: object, name: str) -> date:
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    if isinstance(value, str):
        try:
            return date.fromisoformat(value.strip())
        except ValueError as exc:
            raise AlertInputError(f"{name} must be an ISO date (YYYY-MM-DD)") from exc
    raise AlertInputError(f"{name} must be a date or ISO date string")


def _datetime(value: object, name: str) -> datetime:
    if isinstance(value, datetime):
        return value
    if isinstance(value, str):
        try:
            return datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
        except ValueError as exc:
            raise AlertInputError(f"{name} must be an ISO datetime") from exc
    raise AlertInputError(f"{name} must be a datetime or ISO datetime string")


def _jsonable(value: object) -> object:
    if isinstance(value, Decimal):
        return str(value)
    if isinstance(value, (datetime, date)):
        return value.isoformat()
    if is_dataclass(value) and not isinstance(value, type):
        return {f.name: _jsonable(getattr(value, f.name)) for f in fields(value)}
    if isinstance(value, Mapping):
        mapping = cast(Mapping[object, object], value)
        return {str(k): _jsonable(v) for k, v in mapping.items()}
    if isinstance(value, (list, tuple)):
        return [_jsonable(v) for v in cast("Sequence[object]", value)]
    return value


class _Serialisable:
    def to_dict(self) -> dict[str, object]:
        return cast("dict[str, object]", _jsonable(self))


def _pct(part: Decimal, whole: Decimal) -> Decimal | None:
    if whole <= ZERO:
        return None
    return part / whole * HUNDRED


def _money(value: Decimal) -> str:
    sign = "-" if value < ZERO else ""
    return f"{sign}\u00a3{abs(value):,.2f}"


def _signed_money(value: Decimal) -> str:
    sign = "+" if value > ZERO else ""
    return f"{sign}{_money(value)}"


def _fmt_pct(value: Decimal | None) -> str:
    if value is None:
        return "n/a"
    return f"{value:.2f}%"


def _signed_pct(value: Decimal | None, unit: str = "%") -> str:
    if value is None:
        return "n/a"
    sign = "+" if value > ZERO else ""
    return f"{sign}{value:.2f}{unit}"


def _qty(value: Decimal) -> str:
    return format(value.normalize(), "f")


def _units(value: Decimal) -> str:
    return f"{_qty(value)} unit" if abs(value) == 1 else f"{_qty(value)} units"


# ---------------------------------------------------------------------------
# Snapshots
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class PositionSnapshot(_Serialisable):
    """One holding in a portfolio snapshot. Values are in GBP."""

    symbol: str
    quantity: Any
    value_gbp: Any
    currency: str = "GBP"
    cost_basis_gbp: Any = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "symbol", _text(self.symbol, "symbol"))
        object.__setattr__(self, "quantity", _decimal(self.quantity, "quantity"))
        object.__setattr__(self, "value_gbp", _decimal(self.value_gbp, "value_gbp"))
        object.__setattr__(self, "currency", _text(self.currency, "currency"))
        object.__setattr__(
            self,
            "cost_basis_gbp",
            _optional_decimal(self.cost_basis_gbp, "cost_basis_gbp"),
        )


@dataclass(frozen=True)
class PortfolioSnapshot(_Serialisable):
    """A portfolio at a point in time, valued in GBP."""

    as_of: date
    cash_gbp: Any
    total_value_gbp: Any
    positions: tuple[PositionSnapshot, ...] = ()
    last_synced_at: datetime | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "as_of", _date(self.as_of, "as_of"))
        object.__setattr__(self, "cash_gbp", _decimal(self.cash_gbp, "cash_gbp"))
        object.__setattr__(
            self, "total_value_gbp", _decimal(self.total_value_gbp, "total_value_gbp")
        )
        if isinstance(self.positions, (str, bytes)) or not isinstance(
            self.positions, Iterable
        ):
            raise AlertInputError("positions must be a sequence of PositionSnapshot")
        positions: list[PositionSnapshot] = []
        seen: set[str] = set()
        for index, item in enumerate(self.positions):
            if not isinstance(item, PositionSnapshot):
                raise AlertInputError(
                    f"positions[{index}] must be a PositionSnapshot instance"
                )
            if item.symbol in seen:
                raise AlertInputError(f"duplicate position symbol {item.symbol}")
            seen.add(item.symbol)
            positions.append(item)
        object.__setattr__(self, "positions", tuple(positions))
        if self.last_synced_at is not None:
            object.__setattr__(
                self,
                "last_synced_at",
                _datetime(self.last_synced_at, "last_synced_at"),
            )


def _require_snapshot(value: object, name: str) -> PortfolioSnapshot:
    if not isinstance(value, PortfolioSnapshot):
        raise AlertInputError(f"{name} must be a PortfolioSnapshot")
    return value


# ---------------------------------------------------------------------------
# Snapshot diff
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class PositionDiff(_Serialisable):
    symbol: str
    change: ChangeKind
    currency: str
    prev_quantity: Decimal | None
    curr_quantity: Decimal | None
    quantity_delta: Decimal
    quantity_changed: bool
    prev_value_gbp: Decimal | None
    curr_value_gbp: Decimal | None
    value_delta_gbp: Decimal
    value_change_pct: Decimal | None
    prev_weight_pct: Decimal | None
    curr_weight_pct: Decimal | None
    weight_shift_pp: Decimal | None
    material_move: bool


@dataclass(frozen=True)
class PortfolioDiff(_Serialisable):
    prev_as_of: date
    curr_as_of: date
    prev_total_value_gbp: Decimal
    curr_total_value_gbp: Decimal
    total_delta_gbp: Decimal
    total_delta_pct: Decimal | None
    prev_cash_gbp: Decimal
    curr_cash_gbp: Decimal
    cash_delta_gbp: Decimal
    cash_weight_shift_pp: Decimal | None
    material_move_pct: Decimal
    positions: tuple[PositionDiff, ...]
    added: tuple[str, ...]
    removed: tuple[str, ...]
    quantity_changed: tuple[str, ...]
    material_moves: tuple[str, ...]
    summary: tuple[str, ...]


def _weight(value: Decimal | None, total: Decimal) -> Decimal | None:
    if value is None:
        return None
    return _pct(value, total)


def diff_portfolio_snapshots(
    prev: PortfolioSnapshot,
    curr: PortfolioSnapshot,
    *,
    material_move_pct: Any = Decimal("5"),
) -> PortfolioDiff:
    """Compare two portfolio snapshots and describe what changed."""
    prev = _require_snapshot(prev, "prev")
    curr = _require_snapshot(curr, "curr")
    threshold = _non_negative(material_move_pct, "material_move_pct")
    if curr.as_of < prev.as_of:
        raise AlertInputError("curr.as_of must not be earlier than prev.as_of")

    with localcontext() as ctx:
        ctx.prec = PRECISION
        before = {p.symbol: p for p in prev.positions}
        after = {p.symbol: p for p in curr.positions}
        rows: list[PositionDiff] = []
        for symbol in sorted(set(before) | set(after)):
            a = before.get(symbol)
            b = after.get(symbol)
            prev_qty = None if a is None else a.quantity
            curr_qty = None if b is None else b.quantity
            prev_val = None if a is None else a.value_gbp
            curr_val = None if b is None else b.value_gbp
            qty_delta = (curr_qty or ZERO) - (prev_qty or ZERO)
            val_delta = (curr_val or ZERO) - (prev_val or ZERO)
            prev_w = _weight(prev_val, prev.total_value_gbp)
            curr_w = _weight(curr_val, curr.total_value_gbp)
            if a is None and curr_w is not None:
                shift: Decimal | None = curr_w
            elif b is None and prev_w is not None:
                shift = -prev_w
            elif prev_w is not None and curr_w is not None:
                shift = curr_w - prev_w
            else:
                shift = None
            if a is None:
                change_pct = None
                material = (
                    curr_w >= threshold
                    if curr_w is not None
                    else (curr_val or ZERO) != 0
                )
                change: ChangeKind = "added"
            elif b is None:
                change_pct = Decimal(-100) if prev_val != ZERO else None
                material = (
                    prev_w >= threshold
                    if prev_w is not None
                    else (prev_val or ZERO) != 0
                )
                change = "removed"
            else:
                if prev_val != ZERO:
                    change_pct = val_delta / abs(prev_val or ZERO) * HUNDRED
                    material = abs(change_pct) >= threshold
                else:
                    change_pct = None
                    material = val_delta != ZERO
                if qty_delta > ZERO:
                    change = "increased"
                elif qty_delta < ZERO:
                    change = "decreased"
                else:
                    change = "unchanged"
            currency = (
                b.currency if b is not None else cast(PositionSnapshot, a).currency
            )
            rows.append(
                PositionDiff(
                    symbol=symbol,
                    change=change,
                    currency=currency,
                    prev_quantity=prev_qty,
                    curr_quantity=curr_qty,
                    quantity_delta=qty_delta,
                    quantity_changed=qty_delta != ZERO,
                    prev_value_gbp=prev_val,
                    curr_value_gbp=curr_val,
                    value_delta_gbp=val_delta,
                    value_change_pct=change_pct,
                    prev_weight_pct=(
                        ZERO if a is None and prev.total_value_gbp > ZERO else prev_w
                    ),
                    curr_weight_pct=(
                        ZERO if b is None and curr.total_value_gbp > ZERO else curr_w
                    ),
                    weight_shift_pp=shift,
                    material_move=material,
                )
            )

        total_delta = curr.total_value_gbp - prev.total_value_gbp
        total_pct = (
            total_delta / abs(prev.total_value_gbp) * HUNDRED
            if prev.total_value_gbp != ZERO
            else None
        )
        cash_delta = curr.cash_gbp - prev.cash_gbp
        prev_cash_w = _pct(prev.cash_gbp, prev.total_value_gbp)
        curr_cash_w = _pct(curr.cash_gbp, curr.total_value_gbp)
        cash_shift = (
            curr_cash_w - prev_cash_w
            if prev_cash_w is not None and curr_cash_w is not None
            else None
        )
        added = tuple(r.symbol for r in rows if r.change == "added")
        removed = tuple(r.symbol for r in rows if r.change == "removed")
        qty_changed = tuple(
            r.symbol
            for r in rows
            if r.quantity_changed and r.change not in ("added", "removed")
        )
        material_moves = tuple(r.symbol for r in rows if r.material_move)
        summary = _summary(
            prev,
            curr,
            rows,
            total_delta,
            total_pct,
            cash_delta,
            threshold,
        )
        return PortfolioDiff(
            prev_as_of=prev.as_of,
            curr_as_of=curr.as_of,
            prev_total_value_gbp=prev.total_value_gbp,
            curr_total_value_gbp=curr.total_value_gbp,
            total_delta_gbp=total_delta,
            total_delta_pct=total_pct,
            prev_cash_gbp=prev.cash_gbp,
            curr_cash_gbp=curr.cash_gbp,
            cash_delta_gbp=cash_delta,
            cash_weight_shift_pp=cash_shift,
            material_move_pct=threshold,
            positions=tuple(rows),
            added=added,
            removed=removed,
            quantity_changed=qty_changed,
            material_moves=material_moves,
            summary=summary,
        )


def _direction(delta: Decimal) -> str:
    if delta > ZERO:
        return "rose"
    if delta < ZERO:
        return "fell"
    return "was unchanged"


def _summary(
    prev: PortfolioSnapshot,
    curr: PortfolioSnapshot,
    rows: Sequence[PositionDiff],
    total_delta: Decimal,
    total_pct: Decimal | None,
    cash_delta: Decimal,
    threshold: Decimal,
) -> tuple[str, ...]:
    bullets: list[str] = []
    span = f"from {prev.as_of.isoformat()} to {curr.as_of.isoformat()}"
    if total_delta == ZERO:
        bullets.append(
            f"Portfolio value was unchanged at {_money(curr.total_value_gbp)} {span}."
        )
    else:
        pct = f" ({_signed_pct(total_pct)})" if total_pct is not None else ""
        bullets.append(
            f"Portfolio value {_direction(total_delta)} by "
            f"{_money(abs(total_delta))}{pct} {span}, to "
            f"{_money(curr.total_value_gbp)}."
        )
    if cash_delta == ZERO:
        bullets.append(f"Cash was unchanged at {_money(curr.cash_gbp)}.")
    else:
        bullets.append(
            f"Cash {_direction(cash_delta)} by {_money(abs(cash_delta))} "
            f"to {_money(curr.cash_gbp)}."
        )
    for row in rows:
        if row.change == "added":
            bullets.append(
                f"Added {row.symbol}: {_units(row.curr_quantity or ZERO)} "
                f"worth {_money(row.curr_value_gbp or ZERO)}"
                f"{_weight_note(row.curr_weight_pct)}."
            )
        elif row.change == "removed":
            bullets.append(
                f"Removed {row.symbol}: previously "
                f"{_units(row.prev_quantity or ZERO)} worth {_money(row.prev_value_gbp or ZERO)}"
                f"{_weight_note(row.prev_weight_pct)}."
            )
        elif row.quantity_changed or row.value_delta_gbp != ZERO:
            parts: list[str] = []
            if row.quantity_changed:
                parts.append(
                    f"quantity {_qty(row.prev_quantity or ZERO)} to "
                    f"{_qty(row.curr_quantity or ZERO)}"
                )
            if row.value_delta_gbp != ZERO:
                pct = (
                    f" ({_signed_pct(row.value_change_pct)})"
                    if row.value_change_pct is not None
                    else ""
                )
                parts.append(f"value {_signed_money(row.value_delta_gbp)}{pct}")
            if row.weight_shift_pp is not None and row.weight_shift_pp != ZERO:
                parts.append(f"weight {_signed_pct(row.weight_shift_pp, ' pp')}")
            bullets.append(f"{row.symbol}: " + ", ".join(parts) + ".")
    material = [r.symbol for r in rows if r.material_move]
    if material:
        bullets.append(
            f"Material moves (threshold {_fmt_pct(threshold)}): "
            + ", ".join(material)
            + "."
        )
    else:
        bullets.append(f"No material moves (threshold {_fmt_pct(threshold)}).")
    return tuple(bullets)


def _weight_note(weight: Decimal | None) -> str:
    if weight is None:
        return ""
    return f" ({_fmt_pct(weight)} of the portfolio)"


# ---------------------------------------------------------------------------
# Alerts
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class AlertRules(_Serialisable):
    """Thresholds for evaluate_portfolio_alerts. None disables a rule."""

    max_single_position_weight: Any = Decimal("20")
    critical_single_position_weight: Any = Decimal("35")
    max_non_base_currency_weight: Any = Decimal("60")
    critical_non_base_currency_weight: Any = Decimal("80")
    drawdown_warning_pct: Any = Decimal("10")
    drawdown_critical_pct: Any = Decimal("20")
    max_cash_weight: Any = None
    max_cash_gbp: Any = None
    isa_near_cap_pct: Any = Decimal("90")
    isa_deadline_days: int = 30
    isa_deadline_critical_days: int = 7
    max_sync_age_hours: Any = None
    base_currency: str = "GBP"

    def __post_init__(self) -> None:
        for name in (
            "max_single_position_weight",
            "critical_single_position_weight",
            "max_non_base_currency_weight",
            "critical_non_base_currency_weight",
            "drawdown_warning_pct",
            "drawdown_critical_pct",
            "max_cash_weight",
            "max_cash_gbp",
            "max_sync_age_hours",
        ):
            value = _optional_decimal(getattr(self, name), name)
            if value is not None and value < ZERO:
                raise AlertInputError(f"{name} must not be negative")
            object.__setattr__(self, name, value)
        near = _non_negative(self.isa_near_cap_pct, "isa_near_cap_pct")
        if near > HUNDRED:
            raise AlertInputError("isa_near_cap_pct must not exceed 100")
        object.__setattr__(self, "isa_near_cap_pct", near)
        object.__setattr__(
            self, "isa_deadline_days", _int(self.isa_deadline_days, "isa_deadline_days")
        )
        object.__setattr__(
            self,
            "isa_deadline_critical_days",
            _int(self.isa_deadline_critical_days, "isa_deadline_critical_days"),
        )
        object.__setattr__(
            self, "base_currency", _text(self.base_currency, "base_currency")
        )
        _ordered(
            self.max_single_position_weight,
            self.critical_single_position_weight,
            "critical_single_position_weight",
            "max_single_position_weight",
        )
        _ordered(
            self.max_non_base_currency_weight,
            self.critical_non_base_currency_weight,
            "critical_non_base_currency_weight",
            "max_non_base_currency_weight",
        )
        _ordered(
            self.drawdown_warning_pct,
            self.drawdown_critical_pct,
            "drawdown_critical_pct",
            "drawdown_warning_pct",
        )


def _ordered(
    lower: Decimal | None, upper: Decimal | None, upper_name: str, lower_name: str
) -> None:
    if lower is not None and upper is not None and upper < lower:
        raise AlertInputError(f"{upper_name} must not be below {lower_name}")


@dataclass(frozen=True)
class PortfolioAlert(_Serialisable):
    alert_key: str
    category: str
    subject: str
    severity: Severity
    title: str
    message: str
    metric_value: Decimal | None
    threshold_value: Decimal | None


def _alert(
    category: str,
    subject: str,
    severity: Severity,
    title: str,
    message: str,
    metric: Decimal | None,
    threshold: Decimal | None,
) -> PortfolioAlert:
    return PortfolioAlert(
        alert_key=f"{category}:{subject}:{severity}",
        category=category,
        subject=subject,
        severity=severity,
        title=title,
        message=message,
        metric_value=metric,
        threshold_value=threshold,
    )


def uk_tax_year_end(day: date) -> date:
    """Return the 5 April on which the UK tax year containing day ends."""
    day = _date(day, "day")
    end = date(day.year, 4, 5)
    return end if day <= end else date(day.year + 1, 4, 5)


def _severity_above(
    value: Decimal, warning: Decimal | None, critical: Decimal | None
) -> tuple[Severity, Decimal] | None:
    if critical is not None and value > critical:
        return "critical", critical
    if warning is not None and value > warning:
        return "warning", warning
    return None


def evaluate_portfolio_alerts(
    snapshot: PortfolioSnapshot,
    rules: AlertRules | None = None,
    *,
    peak_value_gbp: Any = None,
    isa_contributed_gbp: Any = None,
    isa_allowance_gbp: Any = Decimal("20000"),
    tax_year_end_date: date | str | None = None,
    last_synced_at: datetime | str | None = None,
    now: datetime | str | None = None,
) -> tuple[PortfolioAlert, ...]:
    """Evaluate alert rules against one snapshot. Output order is deterministic."""
    snapshot = _require_snapshot(snapshot, "snapshot")
    if rules is None:
        rules = AlertRules()
    if not isinstance(rules, AlertRules):
        raise AlertInputError("rules must be an AlertRules instance")
    peak = _optional_decimal(peak_value_gbp, "peak_value_gbp")
    contributed = _optional_decimal(isa_contributed_gbp, "isa_contributed_gbp")
    allowance = _decimal(isa_allowance_gbp, "isa_allowance_gbp")
    if allowance <= ZERO:
        raise AlertInputError("isa_allowance_gbp must be positive")
    if contributed is not None and contributed < ZERO:
        raise AlertInputError("isa_contributed_gbp must not be negative")
    end = (
        uk_tax_year_end(snapshot.as_of)
        if tax_year_end_date is None
        else _date(tax_year_end_date, "tax_year_end_date")
    )
    synced = (
        snapshot.last_synced_at
        if last_synced_at is None
        else _datetime(last_synced_at, "last_synced_at")
    )

    alerts: list[PortfolioAlert] = []
    with localcontext() as ctx:
        ctx.prec = PRECISION
        total = snapshot.total_value_gbp

        # Single-position concentration.
        if total > ZERO:
            for position in sorted(snapshot.positions, key=lambda p: p.symbol):
                weight = position.value_gbp / total * HUNDRED
                hit = _severity_above(
                    weight,
                    rules.max_single_position_weight,
                    rules.critical_single_position_weight,
                )
                if hit is None:
                    continue
                severity, limit = hit
                alerts.append(
                    _alert(
                        "concentration",
                        position.symbol,
                        severity,
                        f"{position.symbol} is {weight:.2f}% of the portfolio",
                        f"{position.symbol} is worth {_money(position.value_gbp)}, "
                        f"{weight:.2f}% of the {_money(total)} portfolio, above the "
                        f"{limit}% {severity} concentration limit.",
                        weight,
                        limit,
                    )
                )

        # Single non-base currency exposure.
        if total > ZERO:
            by_currency: dict[str, Decimal] = {}
            for position in snapshot.positions:
                if position.currency == rules.base_currency:
                    continue
                by_currency[position.currency] = (
                    by_currency.get(position.currency, ZERO) + position.value_gbp
                )
            for currency in sorted(by_currency):
                weight = by_currency[currency] / total * HUNDRED
                hit = _severity_above(
                    weight,
                    rules.max_non_base_currency_weight,
                    rules.critical_non_base_currency_weight,
                )
                if hit is None:
                    continue
                severity, limit = hit
                alerts.append(
                    _alert(
                        "currency",
                        currency,
                        severity,
                        f"{currency} exposure is {weight:.2f}% of the portfolio",
                        f"Holdings denominated in {currency} are worth "
                        f"{_money(by_currency[currency])}, {weight:.2f}% of the "
                        f"portfolio, above the {limit}% {severity} limit for a "
                        f"single non-{rules.base_currency} currency.",
                        weight,
                        limit,
                    )
                )

        # Drawdown from peak.
        if peak is not None and peak > ZERO:
            drawdown = max(ZERO, (peak - total) / peak * HUNDRED)
            severity_dd: Severity | None = None
            limit_dd: Decimal | None = None
            if (
                rules.drawdown_critical_pct is not None
                and drawdown >= rules.drawdown_critical_pct
            ):
                severity_dd, limit_dd = "critical", rules.drawdown_critical_pct
            elif (
                rules.drawdown_warning_pct is not None
                and drawdown >= rules.drawdown_warning_pct
            ):
                severity_dd, limit_dd = "warning", rules.drawdown_warning_pct
            if severity_dd is not None:
                alerts.append(
                    _alert(
                        "drawdown",
                        "portfolio",
                        severity_dd,
                        f"Portfolio is {drawdown:.2f}% below its peak",
                        f"Portfolio value {_money(total)} is {drawdown:.2f}% below "
                        f"the peak of {_money(peak)}, at or beyond the "
                        f"{limit_dd}% {severity_dd} drawdown threshold.",
                        drawdown,
                        limit_dd,
                    )
                )

        # Uninvested cash drag.
        cash_weight = _pct(snapshot.cash_gbp, total)
        cash_hit: tuple[Decimal, Decimal, str] | None = None
        if (
            rules.max_cash_weight is not None
            and cash_weight is not None
            and cash_weight > rules.max_cash_weight
        ):
            cash_hit = (cash_weight, rules.max_cash_weight, "weight")
        elif rules.max_cash_gbp is not None and snapshot.cash_gbp > rules.max_cash_gbp:
            cash_hit = (snapshot.cash_gbp, rules.max_cash_gbp, "amount")
        if cash_hit is not None:
            metric, limit_cash, kind = cash_hit
            if kind == "weight":
                detail = (
                    f"Cash of {_money(snapshot.cash_gbp)} is {cash_weight:.2f}% of "
                    f"the portfolio, above the {limit_cash}% cash limit."
                )
            else:
                detail = (
                    f"Cash of {_money(snapshot.cash_gbp)} is above the "
                    f"{_money(limit_cash)} cash limit."
                )
            alerts.append(
                _alert(
                    "cash_drag",
                    "cash",
                    "warning",
                    "Uninvested cash is above its limit",
                    detail,
                    metric,
                    limit_cash,
                )
            )

        # UK ISA allowance and tax-year deadline.
        if contributed is not None:
            remaining = allowance - contributed
            if contributed > allowance:
                alerts.append(
                    _alert(
                        "isa_allowance",
                        "allowance",
                        "critical",
                        "ISA contributions exceed the annual allowance",
                        f"ISA contributions of {_money(contributed)} exceed the "
                        f"{_money(allowance)} allowance by "
                        f"{_money(contributed - allowance)}.",
                        contributed,
                        allowance,
                    )
                )
            elif contributed >= allowance * rules.isa_near_cap_pct / HUNDRED:
                used = contributed / allowance * HUNDRED
                alerts.append(
                    _alert(
                        "isa_allowance",
                        "allowance",
                        "warning",
                        f"ISA allowance is {used:.2f}% used",
                        f"ISA contributions of {_money(contributed)} have used "
                        f"{used:.2f}% of the {_money(allowance)} allowance, "
                        f"leaving {_money(remaining)}.",
                        contributed,
                        allowance * rules.isa_near_cap_pct / HUNDRED,
                    )
                )
            days_left = (end - snapshot.as_of).days
            if remaining > ZERO and 0 <= days_left <= rules.isa_deadline_days:
                severity_isa: Severity = (
                    "warning"
                    if days_left <= rules.isa_deadline_critical_days
                    else "info"
                )
                day_word = "day" if days_left == 1 else "days"
                alerts.append(
                    _alert(
                        "isa_deadline",
                        "unused",
                        severity_isa,
                        f"{_money(remaining)} of ISA allowance unused with "
                        f"{days_left} {day_word} left",
                        f"{_money(remaining)} of the {_money(allowance)} ISA "
                        f"allowance is unused and the tax year ends on "
                        f"{end.isoformat()}, in {days_left} {day_word}.",
                        remaining,
                        Decimal(rules.isa_deadline_days),
                    )
                )

        # Stale custodian sync.
        if rules.max_sync_age_hours is not None and synced is not None:
            if now is None:
                reference = datetime.combine(snapshot.as_of, time(23, 59, 59))
                if synced.tzinfo is not None:
                    reference = reference.replace(tzinfo=synced.tzinfo)
            else:
                reference = _datetime(now, "now")
            if (reference.tzinfo is None) != (synced.tzinfo is None):
                raise AlertInputError(
                    "now and last_synced_at must both be timezone-aware or both naive"
                )
            age_hours = Decimal(str((reference - synced).total_seconds())) / Decimal(
                3600
            )
            if age_hours > rules.max_sync_age_hours:
                alerts.append(
                    _alert(
                        "stale_sync",
                        "custodian",
                        "warning",
                        f"Custodian data is {age_hours:.1f} hours old",
                        f"The last custodian sync was at {synced.isoformat()}, "
                        f"{age_hours:.1f} hours before {reference.isoformat()}, "
                        f"above the {rules.max_sync_age_hours} hour limit.",
                        age_hours,
                        rules.max_sync_age_hours,
                    )
                )

    order = {
        "concentration": 0,
        "currency": 1,
        "drawdown": 2,
        "cash_drag": 3,
        "isa_allowance": 4,
        "isa_deadline": 5,
        "stale_sync": 6,
    }
    alerts.sort(key=lambda a: (order[a.category], a.subject, a.alert_key))
    return tuple(alerts)


# ---------------------------------------------------------------------------
# Deduplication
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class AlertDedupResult(_Serialisable):
    new_alerts: tuple[PortfolioAlert, ...]
    escalated_alerts: tuple[PortfolioAlert, ...]
    resolved_alerts: tuple[PortfolioAlert, ...]
    unchanged_alerts: tuple[PortfolioAlert, ...]
    deescalated_alerts: tuple[PortfolioAlert, ...]
    should_notify: bool


def _index_alerts(
    alerts: Iterable[PortfolioAlert], name: str
) -> dict[tuple[str, str], PortfolioAlert]:
    if isinstance(alerts, (str, bytes)) or not isinstance(alerts, Iterable):
        raise AlertInputError(f"{name} must be a sequence of PortfolioAlert")
    out: dict[tuple[str, str], PortfolioAlert] = {}
    for index, alert in enumerate(alerts):
        if not isinstance(alert, PortfolioAlert):
            raise AlertInputError(f"{name}[{index}] must be a PortfolioAlert")
        key = (alert.category, alert.subject)
        if key in out:
            raise AlertInputError(
                f"{name} has more than one alert for {alert.category}:{alert.subject}"
            )
        out[key] = alert
    return out


def _by_key(alerts: Iterable[PortfolioAlert]) -> tuple[PortfolioAlert, ...]:
    return tuple(sorted(alerts, key=lambda a: (a.category, a.subject, a.alert_key)))


def deduplicate_alerts(
    previous_alerts: Iterable[PortfolioAlert],
    current_alerts: Iterable[PortfolioAlert],
) -> AlertDedupResult:
    """Classify current alerts against the previous run for quiet routines.

    Alerts are matched on (category, subject). should_notify is True only
    when there is at least one new, escalated or resolved alert. A severity
    decrease is reported in deescalated_alerts and does not notify.
    """
    previous = _index_alerts(previous_alerts, "previous_alerts")
    current = _index_alerts(current_alerts, "current_alerts")
    new: list[PortfolioAlert] = []
    escalated: list[PortfolioAlert] = []
    unchanged: list[PortfolioAlert] = []
    deescalated: list[PortfolioAlert] = []
    for key, alert in current.items():
        before = previous.get(key)
        if before is None:
            new.append(alert)
            continue
        now_rank = SEVERITY_RANK[alert.severity]
        before_rank = SEVERITY_RANK[before.severity]
        if now_rank > before_rank:
            escalated.append(alert)
        elif now_rank < before_rank:
            deescalated.append(alert)
        else:
            unchanged.append(alert)
    resolved = [alert for key, alert in previous.items() if key not in current]
    return AlertDedupResult(
        new_alerts=_by_key(new),
        escalated_alerts=_by_key(escalated),
        resolved_alerts=_by_key(resolved),
        unchanged_alerts=_by_key(unchanged),
        deescalated_alerts=_by_key(deescalated),
        should_notify=bool(new or escalated or resolved),
    )
