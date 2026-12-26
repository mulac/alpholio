"""Economic versus settlement currency classification for holdings and cash.

Trading 212 records US shares such as TSLA_US_EQ in the GBP wallet currency.
Settlement exposure therefore reports 100% GBP even when the economic risk is
almost entirely USD. This module classifies known instruments from first
principles and falls back to the recorded currency with an explicit basis tag.
"""

from decimal import Decimal

from alpholio.database import number

ZERO = Decimal(0)
HUNDRED = Decimal(100)

USD = "USD"
GBP = "GBP"
GLOBAL = "GLOBAL"
GOLD = "GOLD"

LABELS = {
    USD: "USD",
    GBP: "GBP",
    GLOBAL: "Global (Multi-currency)",
    GOLD: "Gold (USD-priced)",
}

# London-listed S&P 500 trackers still carry USD economic exposure.
US_EQUITY_TICKERS = frozenset({
    "TSLA", "MSTR", "SPY", "QQQ", "VUSA", "VUAG", "VOO", "IVV", "VTI",
    "AAPL", "MSFT", "NVDA", "AMZN", "GOOGL", "GOOG", "META", "BRK.B", "BRK-B",
})
UK_DOMESTIC_TICKERS = frozenset({
    "IGLT", "CSH2", "INXG", "IGLS", "CASH",
})
GLOBAL_EQUITY_TICKERS = frozenset({
    "VWRL", "VWRP", "VHVG", "VAGP", "VWCE", "IWDA", "SWDA",
})
GOLD_TICKERS = frozenset({
    "SGLN", "SGLD", "PHGP",
})
CASH_TICKERS = frozenset({"", "CASH", "GBP", "USD", "EUR"})


def normalize_ticker(ticker):
    """Upper-case a broker ticker and drop a London .L listing suffix."""
    text = str(ticker or "").strip().upper()
    if text.endswith(".L"):
        text = text[:-2]
    return text


def _root_symbol(ticker):
    """TSLA_US_EQ -> TSLA. Bare symbols stay unchanged."""
    text = normalize_ticker(ticker)
    if "_" in text:
        return text.split("_", 1)[0]
    return text


def classify_holding(ticker, recorded_currency, *, kind="position"):
    """Return economic currency, display label and classification basis.

    Unknown tickers keep the recorded settlement currency and basis ``recorded``.
    """
    recorded = (recorded_currency or GBP).strip().upper() or GBP
    symbol = normalize_ticker(ticker)
    root = _root_symbol(symbol)
    kind = (kind or "position").strip().lower()

    if kind == "cash" or symbol in CASH_TICKERS:
        code = recorded
        return dict(
            currency=code,
            label=LABELS.get(code, code),
            basis="economic",
            reason="cash",
            recorded_currency=recorded,
        )

    if symbol.endswith("_US_EQ") or symbol.endswith("_US_ETF") or "_US_" in symbol:
        return dict(
            currency=USD, label=LABELS[USD], basis="economic",
            reason="us_equity", recorded_currency=recorded,
        )
    if root in GOLD_TICKERS or symbol in GOLD_TICKERS:
        return dict(
            currency=GOLD, label=LABELS[GOLD], basis="economic",
            reason="physical_gold", recorded_currency=recorded,
        )
    if root in GLOBAL_EQUITY_TICKERS or symbol in GLOBAL_EQUITY_TICKERS:
        return dict(
            currency=GLOBAL, label=LABELS[GLOBAL], basis="economic",
            reason="global_equity", recorded_currency=recorded,
        )
    if root in UK_DOMESTIC_TICKERS or symbol in UK_DOMESTIC_TICKERS:
        return dict(
            currency=GBP, label=LABELS[GBP], basis="economic",
            reason="uk_domestic", recorded_currency=recorded,
        )
    if root in US_EQUITY_TICKERS or symbol in US_EQUITY_TICKERS:
        return dict(
            currency=USD, label=LABELS[USD], basis="economic",
            reason="us_equity", recorded_currency=recorded,
        )
    return dict(
        currency=recorded,
        label=LABELS.get(recorded, recorded),
        basis="recorded",
        reason="unrecognized",
        recorded_currency=recorded,
    )


def _dec(value):
    if value in (None, ""):
        return None
    return value if isinstance(value, Decimal) else Decimal(str(value))


def _pct(part, whole):
    if whole is None or whole <= 0:
        return None
    return number(part / whole * HUNDRED)


def _bucket(store, code, label):
    item = store.setdefault(code, dict(
        currency=code, label=label, native=ZERO, gbp=ZERO, converted=True,
        bases=set(), reasons=set(),
    ))
    return item


def _serialise_buckets(store, total, *, include_native):
    rows = []
    for code in sorted(store, key=lambda key: (store[key]["label"], key)):
        item = store[code]
        gbp = item["gbp"] if item["converted"] or item["gbp"] else None
        bases = item["bases"]
        if bases == {"recorded"}:
            basis = "recorded"
        elif "recorded" in bases:
            basis = "mixed"
        else:
            basis = "economic"
        row = dict(
            currency=code,
            label=item["label"],
            gbp=None if gbp is None else number(item["gbp"]),
            weight_pct=_pct(item["gbp"], total) if gbp is not None else None,
            converted=item["converted"],
            basis=basis,
            reasons=sorted(item["reasons"]),
        )
        if include_native:
            row["native"] = number(item["native"])
        rows.append(row)
    rows.sort(key=lambda row: Decimal(row["gbp"] or 0), reverse=True)
    return rows


def settlement_currency_exposure(held):
    """Broker wallet / settlement currency, matching the historical table."""
    total = _dec(held.get("total_value_gbp")) or ZERO
    store = {}
    for account in held.get("accounts") or []:
        code = (account.get("currency") or GBP).upper()
        item = _bucket(store, code, LABELS.get(code, code))
        cash_native = _dec(account.get("cash")) or ZERO
        item["native"] += cash_native
        cash_gbp = _dec(account.get("cash_gbp"))
        if cash_gbp is None and code == GBP:
            cash_gbp = cash_native
        if cash_gbp is None:
            item["converted"] = False
        else:
            item["gbp"] += cash_gbp
        item["bases"].add("recorded")
        item["reasons"].add("settlement")
    for position in held.get("positions") or []:
        code = (position.get("currency") or GBP).upper()
        item = _bucket(store, code, LABELS.get(code, code))
        item["native"] += _dec(position.get("value")) or ZERO
        value_gbp = _dec(position.get("value_gbp"))
        if value_gbp is None:
            item["converted"] = False
        else:
            item["gbp"] += value_gbp
        item["bases"].add("recorded")
        item["reasons"].add("settlement")
    return _serialise_buckets(store, total, include_native=True)


def economic_currency_exposure(held):
    """Look-through economic currency risk, independent of wallet currency."""
    total = _dec(held.get("total_value_gbp")) or ZERO
    store = {}
    for account in held.get("accounts") or []:
        classified = classify_holding(
            "CASH", account.get("currency"), kind="cash")
        item = _bucket(store, classified["currency"], classified["label"])
        cash_native = _dec(account.get("cash")) or ZERO
        item["native"] += cash_native
        cash_gbp = _dec(account.get("cash_gbp"))
        recorded = (account.get("currency") or GBP).upper()
        if cash_gbp is None and recorded == GBP:
            cash_gbp = cash_native
        if cash_gbp is None:
            item["converted"] = False
        else:
            item["gbp"] += cash_gbp
        item["bases"].add(classified["basis"])
        item["reasons"].add(classified["reason"])
    for position in held.get("positions") or []:
        classified = classify_holding(
            position.get("ticker"), position.get("currency"), kind="position")
        item = _bucket(store, classified["currency"], classified["label"])
        item["native"] += _dec(position.get("value")) or ZERO
        value_gbp = _dec(position.get("value_gbp"))
        if value_gbp is None:
            item["converted"] = False
        else:
            item["gbp"] += value_gbp
        item["bases"].add(classified["basis"])
        item["reasons"].add(classified["reason"])
    return _serialise_buckets(store, total, include_native=False)


def annotate_positions(held):
    """Attach economic classification onto each holding without mutating input."""
    payload = dict(held)
    positions = []
    for position in held.get("positions") or []:
        item = dict(position)
        classified = classify_holding(
            item.get("ticker"), item.get("currency"), kind="position")
        item["economic_currency"] = classified["currency"]
        item["economic_currency_label"] = classified["label"]
        item["economic_basis"] = classified["basis"]
        item["economic_reason"] = classified["reason"]
        positions.append(item)
    payload["positions"] = positions
    return payload
