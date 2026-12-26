"""Holdings concentration and currency exposure from a positions snapshot."""

from decimal import Decimal

from alpholio.currency import (
    annotate_positions,
    economic_currency_exposure,
    settlement_currency_exposure,
)
from alpholio.database import number

ZERO = Decimal(0)
HUNDRED = Decimal(100)


def _dec(value):
    if value in (None, ""):
        return None
    return value if isinstance(value, Decimal) else Decimal(str(value))


def _pct(part, whole):
    if whole is None or whole <= 0:
        return None
    return number(part / whole * HUNDRED)


def concentration_metrics(held):
    """Top holding, top 3, cash weight and currency exposure from current_positions()."""
    total = _dec(held.get("total_value_gbp")) or ZERO
    cash = _dec(held.get("cash_gbp")) or ZERO
    by_ticker = {}

    for position in held.get("positions") or []:
        ticker = position.get("ticker") or "Unknown"
        value_gbp = _dec(position.get("value_gbp"))
        row = by_ticker.setdefault(ticker, dict(ticker=ticker, value_gbp=ZERO, counted=False))
        if value_gbp is not None:
            row["value_gbp"] += value_gbp
            row["counted"] = True

    ranked = sorted(
        (row for row in by_ticker.values() if row["counted"]),
        key=lambda row: row["value_gbp"],
        reverse=True,
    )
    top = ranked[0] if ranked else None
    top3_value = sum((row["value_gbp"] for row in ranked[:3]), ZERO)
    settlement = settlement_currency_exposure(held)
    economic = economic_currency_exposure(held)
    # Historical key stays the settlement view so older clients keep working.
    return dict(
        top_holding=None if top is None else top["ticker"],
        top_holding_weight_pct=None if top is None else _pct(top["value_gbp"], total),
        top3_weight_pct=_pct(top3_value, total) if ranked else None,
        cash_weight_pct=_pct(cash, total),
        cash_gbp=number(cash),
        total_value_gbp=number(total),
        holdings=len(ranked),
        currency_exposure=settlement,
        settlement_currency_exposure=settlement,
        economic_currency_exposure=economic,
        currency_exposure_basis="settlement",
        economic_currency_note=(
            "Economic currency follows the underlying asset. Settlement currency "
            "is the broker wallet currency, which Trading 212 records as GBP even "
            "for US shares."
        ),
    )


def with_concentration(held):
    payload = annotate_positions(held)
    payload["concentration"] = concentration_metrics(payload)
    payload["economic_currency_exposure"] = payload["concentration"]["economic_currency_exposure"]
    payload["settlement_currency_exposure"] = payload["concentration"]["settlement_currency_exposure"]
    payload["currency_exposure"] = payload["concentration"]["currency_exposure"]
    return payload
