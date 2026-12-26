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
    parsed = {}
    for day, close in closes.items():
        stamp = day if isinstance(day, date) else date.fromisoformat(str(day))
        value = close if isinstance(close, Decimal) else Decimal(str(close))
        if not value.is_finite() or value <= 0:
            raise PriceError("Invalid price")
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
    "VHVG": "VHVG.L",
    "SGLN": "SGLN.L",
    "VAGP": "VAGP.L",
    "CSH2": "CSH2.L",
    "VUAG": "VUAG.L",
    "EQQQ": "EQQQ.L",
    "HMWO": "HMWO.L",
}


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


def _to_gbp(value, currency):
    amount = Decimal(str(value))
    code = (currency or "").strip()
    if code in PENCE or code.upper() == "GBX":
        return amount / Decimal(100)
    return amount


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
    closes_raw = adj or ((indicators.get("quote") or [{}])[0] or {}).get("close") or []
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
        closes[day] = gbp
    if not closes:
        raise PriceError("Yahoo Finance returned no quotes")
    series = _series(symbol, BASE, "total_return", closes)
    series["quoted_currency"] = currency or BASE
    series["source"] = "yahoo"
    series["yahoo_symbol"] = meta.get("symbol") or yahoo_symbol(symbol)
    return series


def fetch_yahoo(symbols, *, start, end, currency=BASE, getter=None):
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
        if symbol == "CASH":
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
    if "CASH" in symbols:
        days = sorted({day for item in series.values() for day in item["closes"]})
        if not days:
            raise PriceError("Yahoo Finance returned no quotes")
        series["CASH"] = _series("CASH", currency, "cash", {day: Decimal(1) for day in days})
        series["CASH"]["source"] = "yahoo"
    return series
