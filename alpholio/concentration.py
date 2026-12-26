"""Holdings concentration and currency exposure from a positions snapshot."""

from decimal import Decimal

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
    currency = {}

    def bucket(code):
        key = (code or "GBP").upper()
        item = currency.setdefault(key, dict(currency=key, native=ZERO, gbp=ZERO, converted=True))
        return item

    for account in held.get("accounts") or []:
        code = (account.get("currency") or "GBP").upper()
        cash_native = _dec(account.get("cash")) or ZERO
        item = bucket(code)
        item["native"] += cash_native
        cash_gbp = _dec(account.get("cash_gbp"))
        if cash_gbp is None and code == "GBP":
            cash_gbp = cash_native
        if cash_gbp is None:
            item["converted"] = False
        else:
            item["gbp"] += cash_gbp

    for position in held.get("positions") or []:
        ticker = position.get("ticker") or "Unknown"
        value_gbp = _dec(position.get("value_gbp"))
        native = _dec(position.get("value")) or ZERO
        code = (position.get("currency") or "GBP").upper()
        row = by_ticker.setdefault(ticker, dict(ticker=ticker, value_gbp=ZERO, counted=False))
        if value_gbp is not None:
            row["value_gbp"] += value_gbp
            row["counted"] = True
        item = bucket(code)
        item["native"] += native
        if value_gbp is None:
            item["converted"] = False
        else:
            item["gbp"] += value_gbp

    ranked = sorted(
        (row for row in by_ticker.values() if row["counted"]),
        key=lambda row: row["value_gbp"],
        reverse=True,
    )
    top = ranked[0] if ranked else None
    top3_value = sum((row["value_gbp"] for row in ranked[:3]), ZERO)
    exposure = []
    for code in sorted(currency):
        item = currency[code]
        gbp = item["gbp"] if item["converted"] or item["gbp"] else None
        exposure.append(dict(
            currency=code,
            native=number(item["native"]),
            gbp=None if gbp is None else number(item["gbp"]),
            weight_pct=_pct(item["gbp"], total) if gbp is not None else None,
            converted=item["converted"],
        ))
    return dict(
        top_holding=None if top is None else top["ticker"],
        top_holding_weight_pct=None if top is None else _pct(top["value_gbp"], total),
        top3_weight_pct=_pct(top3_value, total) if ranked else None,
        cash_weight_pct=_pct(cash, total),
        cash_gbp=number(cash),
        total_value_gbp=number(total),
        holdings=len(ranked),
        currency_exposure=exposure,
    )


def with_concentration(held):
    payload = dict(held)
    payload["concentration"] = concentration_metrics(held)
    return payload
