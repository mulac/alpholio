"""Dependency-light Yahoo Finance v8 chart fetcher for London ETF daily closes."""

from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from zoneinfo import ZoneInfo

from alpholio.flows import BASE


class PriceError(ValueError):
    pass


def offline():
    import os
    return bool(os.environ.get("CI") or os.environ.get("ALPHOLIO_OFFLINE"))


def _series(symbol, currency, kind, closes):
    expected = "cash" if symbol == "CASH" else "total_return"
    if currency != BASE or kind != expected:
        raise PriceError(f"{symbol} requires GBP {expected} prices")
    parsed = {}
    for day, close in closes.items():
        stamp = day if isinstance(day, date) else date.fromisoformat(str(day))
        value = close if isinstance(close, Decimal) else Decimal(str(close))
        if not value.is_finite() or value <= 0:
            raise PriceError("Invalid price")
        if stamp in parsed:
            raise PriceError("Duplicate quote")
        parsed[stamp] = value
    if not parsed:
        raise PriceError("Empty price series")
    return dict(symbol=symbol, currency=currency, kind=kind, closes=parsed)

LONDON = ZoneInfo("Europe/London")
YAHOO_CHART = "https://query1.finance.yahoo.com/v8/finance/chart/{symbol}"
USER_AGENT = "Alpholio/0.1 (https://github.com/mulac/alpholio; daily close cache)"
PENCE = frozenset({"GBp", "GBX", "gbp_pence"})

YAHOO_TICKERS = {
    "VWRL": "VWRL.L",
    "VUSA": "VUSA.L",
    "VWRP": "VWRP.L",
    "VUAG": "VUAG.L",
    "IGLT": "IGLT.L",
    "SGLN": "SGLN.L",
    "CSH2": "CSH2.L",
    "VHVG": "VHVG.L",
    "VAGP": "VAGP.L",
    "EQQQ": "EQQQ.L",
    "HMWO": "HMWO.L",
}
# Verified London quotes: SGLN and CSH2 print in pence; the others print in pounds.
PENCE_LISTINGS = frozenset({"SGLN", "CSH2"})
GBP_BANDS = {
    "VWRL": (Decimal("20"), Decimal("400")),
    "VUSA": (Decimal("20"), Decimal("250")),
    "VWRP": (Decimal("20"), Decimal("400")),
    "VUAG": (Decimal("20"), Decimal("250")),
    "IGLT": (Decimal("3"), Decimal("40")),
    "SGLN": (Decimal("10"), Decimal("200")),
    "CSH2": (Decimal("1"), Decimal("20")),
    "VHVG": (Decimal("20"), Decimal("300")),
    "VAGP": (Decimal("5"), Decimal("80")),
}
JUMP_RATIO = Decimal("50")


def yahoo_symbol(symbol):
    raw = (symbol or "").strip().upper()
    if not raw or raw == "CASH":
        return raw
    if raw in YAHOO_TICKERS:
        return YAHOO_TICKERS[raw]
    if "." in raw:
        return raw
    return raw + ".L"


def _unix(day, *, end=False):
    stamp = datetime(day.year, day.month, day.day, tzinfo=UTC)
    if end:
        stamp = stamp + timedelta(days=1)
    return int(stamp.timestamp())


def _london_day(timestamp):
    return datetime.fromtimestamp(int(timestamp), UTC).astimezone(LONDON).date()


def _listing(symbol):
    raw = (symbol or "").strip().upper()
    if raw.endswith(".L"):
        raw = raw[:-2]
    return raw


def _to_gbp(value, currency):
    amount = Decimal(str(value))
    code = (currency or "").strip()
    if code in PENCE or code.upper() == "GBX":
        return amount / Decimal(100)
    return amount


def _in_band(value, band):
    low, high = band
    return low <= value <= high


def _median(values):
    ordered = sorted(values)
    return ordered[len(ordered) // 2]


def _sanity_check_gbp(symbol, closes, quoted_currency):
    """Reject 100x unit mistakes and day-to-day jumps after GBP normalisation."""
    listing = _listing(symbol)
    values = list(closes.values())
    if not values:
        raise PriceError("Yahoo Finance returned no quotes")
    ordered_days = sorted(closes)
    for prev, day in zip(ordered_days, ordered_days[1:]):
        left, right = closes[prev], closes[day]
        if left <= 0 or right <= 0:
            raise PriceError("Invalid price")
        ratio = right / left if right >= left else left / right
        if ratio >= JUMP_RATIO:
            raise PriceError("Price series jumped by about 100x; check GBp versus GBP units")
    band = GBP_BANDS.get(listing)
    if not band:
        return closes, quoted_currency
    mid = _median(values)
    if _in_band(mid, band):
        return closes, quoted_currency
    raise PriceError("Price units look inconsistent with GBP")


def parse_yahoo_chart(payload, *, symbol):
    """Parse a Yahoo v8 chart payload into GBP daily closes.

    London listings may quote in GBP or GBp/GBX. Divide by 100 only when
    ``meta.currency`` is a pence code. Never convert blindly.
    """
    if not isinstance(payload, dict):
        raise PriceError("Yahoo Finance returned an unexpected payload")
    chart = payload.get("chart") or {}
    error = chart.get("error")
    if error:
        raise PriceError("Yahoo Finance returned no quotes")
    results = chart.get("result") or []
    if not results:
        raise PriceError("Yahoo Finance returned no quotes")
    result = results[0] or {}
    meta = result.get("meta") or {}
    currency = str(meta.get("currency") or "").strip()
    timestamps = result.get("timestamp") or []
    indicators = result.get("indicators") or {}
    adj = ((indicators.get("adjclose") or [{}])[0] or {}).get("adjclose")
    if currency not in PENCE | {BASE}:
        raise PriceError(f"Unverified GBP quote currency for {symbol}")
    if meta.get("symbol") and _listing(meta["symbol"]) != _listing(symbol):
        raise PriceError(f"Unexpected ticker for {symbol}")
    closes_raw = adj
    if not closes_raw or len(timestamps) != len(closes_raw):
        raise PriceError(f"Missing adjusted closes for {symbol}")
    if not timestamps or not closes_raw:
        raise PriceError("Yahoo Finance returned no quotes")
    closes = {}
    for stamp, close in zip(timestamps, closes_raw):
        if close is None:
            continue
        day = _london_day(stamp)
        gbp = _to_gbp(close, currency)
        if not gbp.is_finite() or gbp <= 0:
            continue
        if day in closes:
            raise PriceError("Duplicate adjusted close")
        closes[day] = gbp
    if not closes:
        raise PriceError("Yahoo Finance returned no quotes")
    closes, quoted = _sanity_check_gbp(symbol, closes, currency or BASE)
    series = _series(symbol, BASE, "total_return", closes)
    series["quoted_currency"] = quoted or BASE
    series["source"] = "yahoo"
    series["yahoo_symbol"] = meta.get("symbol") or yahoo_symbol(symbol)
    return series


def fetch_yahoo(symbols, *, start, end, currency=BASE, getter=None, macro=None, cache_path=None):
    """Fetch daily closes from Yahoo Finance v8. ``getter`` is injected in tests."""
    if offline():
        raise PriceError("Live price fetch is disabled")
    if getter is None:
        import httpx

        def getter(url, headers):
            response = httpx.get(url, headers=headers, timeout=20, follow_redirects=True)
            response.raise_for_status()
            return response.json()

    series = {}
    headers = {"User-Agent": USER_AGENT, "Accept": "application/json"}
    for symbol in symbols:
        if symbol in {"CASH", "BOE_CASH"}:
            continue
        ticker = yahoo_symbol(symbol)
        url = (
            f"{YAHOO_CHART.format(symbol=ticker)}"
            f"?interval=1d&period1={_unix(start)}&period2={_unix(end, end=True)}&events=div"
        )
        payload = getter(url, headers)
        item = parse_yahoo_chart(payload, symbol=symbol)
        if currency != BASE:
            raise PriceError("Price currency must match the GBP base")
        series[symbol] = item
    if "CASH" in symbols or "BOE_CASH" in symbols:
        days = sorted({day for item in series.values() for day in item["closes"]})
        if not days:
            raise PriceError("Yahoo Finance returned no quotes")
        from alpholio.backtest.prices import _cash_series
        series["CASH"] = _cash_series(days, macro=macro, cache_path=cache_path, source="boe")
    return series
