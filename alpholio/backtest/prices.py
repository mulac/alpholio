"""Historical price series from fixtures, CSV, cache, or optional live fetch."""

import bisect
import csv
import json
import os
from datetime import date
from decimal import Decimal
from pathlib import Path

from alpholio.flows import BASE
from alpholio.market.yahoo import PriceError

FIXTURE = {
    "VWRL": {
        "currency": "GBP",
        "kind": "total_return",
        "closes": {
            "2024-01-02": "100", "2024-02-01": "102", "2024-03-01": "101",
            "2024-04-02": "105", "2024-05-01": "108", "2024-06-03": "107",
            "2024-07-01": "111", "2024-08-01": "114", "2024-09-02": "112",
            "2024-10-01": "116", "2024-11-01": "118", "2024-12-02": "121",
            "2025-01-02": "123", "2025-02-03": "125", "2025-03-03": "122",
            "2025-04-01": "128", "2025-05-01": "131", "2025-06-02": "130",
            "2025-07-01": "134", "2025-08-01": "137", "2025-09-01": "136",
            "2025-10-01": "140", "2025-11-03": "142", "2025-12-01": "145",
            "2026-01-02": "147",
        },
    },
    "VUSA": {
        "currency": "GBP",
        "kind": "total_return",
        "closes": {
            "2024-01-02": "70", "2024-02-01": "71.5", "2024-03-01": "70.8",
            "2024-04-02": "73", "2024-05-01": "74.2", "2024-06-03": "73.9",
            "2024-07-01": "76", "2024-08-01": "77.4", "2024-09-02": "76.1",
            "2024-10-01": "78.5", "2024-11-01": "80", "2024-12-02": "81.2",
            "2025-01-02": "82", "2025-02-03": "83.1", "2025-03-03": "81.4",
            "2025-04-01": "84.6", "2025-05-01": "86", "2025-06-02": "85.2",
            "2025-07-01": "87.5", "2025-08-01": "89", "2025-09-01": "88.1",
            "2025-10-01": "90.4", "2025-11-03": "91.8", "2025-12-01": "93",
            "2026-01-02": "94.2",
        },
    },
    "VWRP": {
        "currency": "GBP",
        "kind": "total_return",
        "closes": {
            "2024-01-02": "90", "2024-02-01": "91.8", "2024-03-01": "90.9",
            "2024-04-02": "94.5", "2024-05-01": "97.2", "2024-06-03": "96.3",
            "2024-07-01": "99.9", "2024-08-01": "102.6", "2024-09-02": "100.8",
            "2024-10-01": "104.4", "2024-11-01": "106.2", "2024-12-02": "108.9",
            "2025-01-02": "110.7", "2025-02-03": "112.5", "2025-03-03": "109.8",
            "2025-04-01": "115.2", "2025-05-01": "117.9", "2025-06-02": "117",
            "2025-07-01": "120.6", "2025-08-01": "123.3", "2025-09-01": "122.4",
            "2025-10-01": "126", "2025-11-03": "127.8", "2025-12-01": "130.5",
            "2026-01-02": "132.3",
        },
    },
    "VUAG": {
        "currency": "GBP",
        "kind": "total_return",
        "closes": {
            "2024-01-02": "68", "2024-02-01": "69.4", "2024-03-01": "68.7",
            "2024-04-02": "71", "2024-05-01": "72.1", "2024-06-03": "71.8",
            "2024-07-01": "73.8", "2024-08-01": "75.2", "2024-09-02": "73.9",
            "2024-10-01": "76.3", "2024-11-01": "77.8", "2024-12-02": "79",
            "2025-01-02": "79.8", "2025-02-03": "80.9", "2025-03-03": "79.2",
            "2025-04-01": "82.3", "2025-05-01": "83.7", "2025-06-02": "82.9",
            "2025-07-01": "85.1", "2025-08-01": "86.6", "2025-09-01": "85.7",
            "2025-10-01": "88", "2025-11-03": "89.4", "2025-12-01": "90.6",
            "2026-01-02": "91.8",
        },
    },
    "IGLT": {
        "currency": "GBP",
        "kind": "total_return",
        "closes": {
            "2024-01-02": "10.2", "2024-02-01": "10.1", "2024-03-01": "10.3",
            "2024-04-02": "10.15", "2024-05-01": "10.25", "2024-06-03": "10.2",
            "2024-07-01": "10.35", "2024-08-01": "10.4", "2024-09-02": "10.3",
            "2024-10-01": "10.45", "2024-11-01": "10.5", "2024-12-02": "10.4",
            "2025-01-02": "10.55", "2025-02-03": "10.6", "2025-03-03": "10.5",
            "2025-04-01": "10.7", "2025-05-01": "10.65", "2025-06-02": "10.75",
            "2025-07-01": "10.8", "2025-08-01": "10.7", "2025-09-01": "10.85",
            "2025-10-01": "10.9", "2025-11-03": "10.8", "2025-12-01": "10.95",
            "2026-01-02": "11",
        },
    },
    "SGLN": {
        "currency": "GBP",
        "kind": "total_return",
        "closes": {
            "2024-01-02": "40", "2024-02-01": "40.8", "2024-03-01": "41.2",
            "2024-04-02": "42", "2024-05-01": "43.1", "2024-06-03": "42.6",
            "2024-07-01": "44", "2024-08-01": "45.2", "2024-09-02": "44.8",
            "2024-10-01": "46", "2024-11-01": "47.1", "2024-12-02": "46.5",
            "2025-01-02": "48", "2025-02-03": "49.2", "2025-03-03": "48.6",
            "2025-04-01": "50", "2025-05-01": "51.1", "2025-06-02": "50.4",
            "2025-07-01": "52", "2025-08-01": "53.2", "2025-09-01": "52.7",
            "2025-10-01": "54", "2025-11-03": "54.8", "2025-12-01": "55.1",
            "2026-01-02": "55.19",
        },
    },
    "CSH2": {
        "currency": "GBP",
        "kind": "total_return",
        "closes": {
            "2024-01-02": "4.80", "2024-02-01": "4.82", "2024-03-01": "4.84",
            "2024-04-02": "4.86", "2024-05-01": "4.88", "2024-06-03": "4.90",
            "2024-07-01": "4.92", "2024-08-01": "4.94", "2024-09-02": "4.96",
            "2024-10-01": "4.98", "2024-11-01": "5.00", "2024-12-02": "5.01",
            "2025-01-02": "5.02", "2025-02-03": "5.03", "2025-03-03": "5.04",
            "2025-04-01": "5.05", "2025-05-01": "5.06", "2025-06-02": "5.06",
            "2025-07-01": "5.07", "2025-08-01": "5.07", "2025-09-01": "5.07",
            "2025-10-01": "5.07", "2025-11-03": "5.07", "2025-12-01": "5.07",
            "2026-01-02": "5.07",
        },
    },
    "VHVG": {
        "currency": "GBP",
        "kind": "total_return",
        "closes": {
            "2024-01-02": "80", "2024-02-01": "81.6", "2024-03-01": "80.8",
            "2024-04-02": "84", "2024-05-01": "86.4", "2024-06-03": "85.6",
            "2024-07-01": "88.8", "2024-08-01": "91.2", "2024-09-02": "89.6",
            "2024-10-01": "92.8", "2024-11-01": "94.4", "2024-12-02": "96.8",
            "2025-01-02": "98.4", "2025-02-03": "100", "2025-03-03": "97.6",
            "2025-04-01": "102.4", "2025-05-01": "104.8", "2025-06-02": "104",
            "2025-07-01": "107.2", "2025-08-01": "109.6", "2025-09-01": "108.8",
            "2025-10-01": "112", "2025-11-03": "113.6", "2025-12-01": "116",
            "2026-01-02": "117.6",
        },
    },
    "VAGP": {
        "currency": "GBP",
        "kind": "total_return",
        "closes": {
            "2024-01-02": "20", "2024-02-01": "20.1", "2024-03-01": "20.2",
            "2024-04-02": "20.15", "2024-05-01": "20.3", "2024-06-03": "20.25",
            "2024-07-01": "20.4", "2024-08-01": "20.5", "2024-09-02": "20.45",
            "2024-10-01": "20.6", "2024-11-01": "20.7", "2024-12-02": "20.65",
            "2025-01-02": "20.8", "2025-02-03": "20.9", "2025-03-03": "20.85",
            "2025-04-01": "21", "2025-05-01": "21.1", "2025-06-02": "21.05",
            "2025-07-01": "21.2", "2025-08-01": "21.3", "2025-09-01": "21.25",
            "2025-10-01": "21.4", "2025-11-03": "21.5", "2025-12-01": "21.6",
            "2026-01-02": "21.7",
        },
    },
    "CASH": {
        "currency": "GBP",
        "kind": "cash",
        "closes": {day: "1" for day in (
            "2024-01-02", "2024-02-01", "2024-03-01", "2024-04-02", "2024-05-01",
            "2024-06-03", "2024-07-01", "2024-08-01", "2024-09-02", "2024-10-01",
            "2024-11-01", "2024-12-02", "2025-01-02", "2025-02-03", "2025-03-03",
            "2025-04-01", "2025-05-01", "2025-06-02", "2025-07-01", "2025-08-01",
            "2025-09-01", "2025-10-01", "2025-11-03", "2025-12-01", "2026-01-02",
        )},
    },
}


def offline():
    return bool(os.environ.get("CI") or os.environ.get("ALPHOLIO_OFFLINE"))


def _series(symbol, currency, kind, closes):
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
    return dict(symbol=symbol, currency=currency, kind=kind, closes=parsed,
                _dates=sorted(parsed))


CORE_SYMBOLS = ("VWRL", "VUSA", "VWRP", "VUAG", "IGLT", "SGLN", "CSH2")
OPTIONAL_SYMBOLS = ("VHVG", "VAGP")
CASH_SYMBOLS = ("CASH", "BOE_CASH")


def _canonical_symbol(symbol):
    raw = (symbol or "").strip().upper()
    if raw.endswith(".L"):
        raw = raw[:-2]
    if raw == "BOE_CASH":
        return "CASH"
    return raw


def _macro_snapshot(macro=None, cache_path=None):
    if macro is not None:
        return macro
    from alpholio.macro import load_macro
    return load_macro(cache_path=cache_path)


def _cash_series(days, *, macro=None, cache_path=None, source=None):
    from alpholio.macro import cash_series
    item = cash_series(days, _macro_snapshot(macro, cache_path))
    if source:
        item["source"] = source
    item["_dates"] = sorted(item["closes"])
    return item


def load_fixture(symbols=None, *, macro=None, cache_path=None):
    wanted = tuple(_canonical_symbol(symbol) for symbol in (symbols or tuple(FIXTURE)))
    missing = [symbol for symbol in wanted if symbol not in FIXTURE]
    if missing:
        raise PriceError("Unknown fixture symbol")
    series = {}
    days = None
    for symbol in wanted:
        if symbol == "CASH":
            continue
        series[symbol] = _series(symbol, FIXTURE[symbol]["currency"], FIXTURE[symbol]["kind"],
                                 FIXTURE[symbol]["closes"])
        days = sorted(series[symbol]["closes"]) if days is None else days
    if "CASH" in wanted:
        calendar_days = days or [date.fromisoformat(day) for day in FIXTURE["CASH"]["closes"]]
        series["CASH"] = _cash_series(calendar_days, macro=macro, cache_path=cache_path, source="fixture")
    return {symbol: series[symbol] for symbol in wanted}


def load_csv(path, *, currency=BASE):
    series = {}
    with Path(path).open(newline="") as source:
        for row in csv.DictReader(source):
            symbol = row["symbol"].strip()
            if row.get("currency", currency) != currency:
                raise PriceError("Price currency must match the GBP base")
            item = series.setdefault(symbol, dict(currency=currency, kind=row.get("kind") or "total_return",
                                                  closes={}))
            day = date.fromisoformat(row["date"])
            if day in item["closes"]:
                raise PriceError("Duplicate quote")
            item["closes"][day] = Decimal(row["close"])
    return {symbol: _series(symbol, item["currency"], item["kind"], item["closes"])
            for symbol, item in series.items()}


def load_cache(path):
    data = json.loads(Path(path).read_text())
    return {symbol: _series(symbol, item["currency"], item.get("kind") or "total_return",
                            item["closes"])
            for symbol, item in data.items()}


def save_cache(path, series):
    payload = {symbol: dict(currency=item["currency"], kind=item["kind"],
                            closes={day.isoformat(): format(close, "f")
                                    for day, close in item["closes"].items()})
               for symbol, item in series.items()}
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    Path(path).write_text(json.dumps(payload, indent=2, sort_keys=True))


def fetch_stooq(symbols, *, currency=BASE, macro=None, cache_path=None):
    if offline():
        raise PriceError("Live price fetch is disabled")
    import httpx

    series = {}
    for symbol in symbols:
        if symbol in CASH_SYMBOLS:
            continue
        ticker = symbol.lower() + (".uk" if currency == "GBP" and "." not in symbol else "")
        url = f"https://stooq.com/q/d/l/?s={ticker}&i=d"
        response = httpx.get(url, timeout=20, follow_redirects=False)
        response.raise_for_status()
        closes = {}
        reader = csv.DictReader(response.text.splitlines())
        for row in reader:
            if not row.get("Date") or not row.get("Close"):
                continue
            closes[date.fromisoformat(row["Date"])] = Decimal(row["Close"])
        item = _series(symbol, currency, "total_return", closes)
        item["source"] = "stooq"
        series[symbol] = item
    if "CASH" in symbols or "BOE_CASH" in symbols:
        days = sorted({day for item in series.values() for day in item["closes"]})
        series["CASH"] = _cash_series(days, macro=macro, cache_path=cache_path, source="stooq")
    return series


def fetch_live(symbols, *, currency=BASE, start=None, end=None, getter=None,
               macro=None, cache_path=None):
    """Yahoo Finance first, Stooq second. Fixture is never used here."""
    if offline():
        raise PriceError("Live price fetch is disabled")
    from datetime import date as date_cls
    from alpholio.market.yahoo import fetch_yahoo

    start = start or date_cls(2019, 1, 1)
    end = end or date_cls.today()
    try:
        series = fetch_yahoo(symbols, start=start, end=end, currency=currency, getter=getter,
                             macro=macro, cache_path=cache_path)
        source = "yahoo"
    except Exception:
        series = fetch_stooq(symbols, currency=currency, macro=macro, cache_path=cache_path)
        source = "stooq"
    for item in series.values():
        item.setdefault("source", source)
    return series


DISPLAY_TICKERS = {
    "VWRL": "VWRL.L",
    "VUSA": "VUSA.L",
    "VWRP": "VWRP.L",
    "VUAG": "VUAG.L",
    "IGLT": "IGLT.L",
    "SGLN": "SGLN.L",
    "CSH2": "CSH2.L",
    "VHVG": "VHVG.L",
    "VAGP": "VAGP.L",
    "CASH": "BOE Bank Rate",
    "BOE_CASH": "BOE Bank Rate",
}
BENCHMARK_TICKERS = tuple(f"{symbol}.L" for symbol in CORE_SYMBOLS) + CORE_SYMBOLS + ("CASH", "BOE_CASH")


def cache_meta_path(cache_path):
    path = Path(cache_path)
    return path.with_name(path.name + ".meta.json")


def _coverage(series):
    rows = []
    for symbol, item in sorted(series.items()):
        days = sorted(item["closes"])
        rows.append(dict(
            ticker=DISPLAY_TICKERS.get(symbol, symbol),
            symbol=symbol,
            currency=item["currency"],
            kind=item["kind"],
            first_date=days[0].isoformat() if days else None,
            last_date=days[-1].isoformat() if days else None,
            row_count=len(days),
        ))
    return rows


def price_status(*, csv_path=None, cache_path=None, db=None):
    last_refresh = None
    source = "fixture"
    error = None
    series = {}
    sqlite_rows = []
    try:
        if csv_path and Path(csv_path).is_file():
            series = load_csv(csv_path)
            source = "csv"
        elif db is not None:
            from alpholio.market.cache import cache_coverage, sqlite_has_symbols
            if sqlite_has_symbols(db, ("VWRL", "VUSA", "VWRP")):
                sqlite_rows, meta = cache_coverage(db)
                source = "cache"
                last_refresh = meta.get("last_refresh")
        if not series and not sqlite_rows and cache_path and Path(cache_path).is_file():
            series = load_cache(cache_path)
            source = "cache"
            meta = cache_meta_path(cache_path)
            if meta.is_file():
                last_refresh = json.loads(meta.read_text()).get("refreshed_at")
            else:
                last_refresh = datetime_mtime(cache_path)
        if not series and not sqlite_rows:
            series = load_fixture()
            source = "fixture"
    except (OSError, PriceError, json.JSONDecodeError, KeyError, ValueError) as exc:
        error = str(exc) or type(exc).__name__
        series = load_fixture()
        source = "fixture"
        sqlite_rows = []
    tickers = sqlite_rows or _coverage(series)
    present = {row["ticker"] for row in tickers} | {row["symbol"] for row in tickers}
    for ticker in tuple(f"{symbol}.L" for symbol in CORE_SYMBOLS):
        if ticker not in present and ticker.split(".")[0] not in present:
            tickers.append(dict(ticker=ticker, symbol=ticker.split(".")[0], currency="GBP",
                                kind=None, first_date=None, last_date=None, row_count=0))
    for row in tickers:
        row.setdefault("rows", row.get("row_count") or 0)
        row.setdefault("source", source)
    return dict(
        ok=error is None,
        source=source,
        price_source=source,
        tickers=tickers,
        last_refresh=last_refresh,
        cache_path=None if cache_path is None else str(cache_path),
        offline=offline(),
        error=error,
        fixture_fallback=source == "fixture",
    )


def datetime_mtime(path):
    stamp = Path(path).stat().st_mtime
    from datetime import UTC, datetime
    return datetime.fromtimestamp(stamp, UTC).isoformat(timespec="seconds")


def _refresh_start(db):
    from datetime import date as date_cls
    floor = date_cls(2019, 1, 1)
    if db is None:
        return floor
    try:
        row = db.execute("SELECT min(occurred_at) FROM events").fetchone()
    except Exception:
        return floor
    if not row or not row[0]:
        return floor
    from datetime import datetime
    from zoneinfo import ZoneInfo
    stamp = datetime.fromisoformat(row[0]).astimezone(ZoneInfo("Europe/London")).date()
    return min(stamp, floor)


def refresh_prices(*, symbols=None, cache_path=None, currency=BASE, db=None, getter=None,
                   macro=None, macro_cache=None):
    """Refresh cached quotes. Network and offline failures stay in the payload."""
    wanted = tuple(_canonical_symbol(symbol) for symbol in (symbols or (*CORE_SYMBOLS, "CASH")))
    start = _refresh_start(db)
    from datetime import date as date_cls
    end = date_cls.today()
    per_ticker = []
    try:
        if offline():
            raise PriceError("Live price fetch is disabled")
        series = fetch_live(wanted, currency=currency, start=start, end=end, getter=getter,
                            macro=macro, cache_path=macro_cache)
        source = next((item.get("source") for item in series.values() if item.get("source")), "yahoo")
        if db is not None:
            from alpholio.market.cache import save_sqlite_prices
            refreshed = save_sqlite_prices(db, series, source=source)
        else:
            refreshed = None
        if cache_path:
            save_cache(cache_path, series)
            from datetime import UTC, datetime
            refreshed = refreshed or datetime.now(UTC).isoformat(timespec="seconds")
            cache_meta_path(cache_path).write_text(json.dumps(dict(refreshed_at=refreshed, source=source)))
        for symbol in wanted:
            item = series.get(symbol) or {}
            days = sorted(item.get("closes") or {})
            quoted = item.get("quoted_currency") or item.get("currency") or currency
            per_ticker.append(dict(
                ticker=DISPLAY_TICKERS.get(symbol, symbol if symbol in CASH_SYMBOLS else f"{symbol}.L"),
                symbol=symbol,
                rows=len(days),
                row_count=len(days),
                first_date=days[0].isoformat() if days else None,
                last_date=days[-1].isoformat() if days else None,
                currency=quoted,
                source=item.get("source") or source,
                ok=bool(days),
            ))
        status = price_status(cache_path=cache_path, db=db)
        status["ok"] = True
        status["refreshed"] = True
        status["source"] = source
        status["price_source"] = source
        status["tickers"] = per_ticker or status["tickers"]
        status["start"] = start.isoformat()
        status["end"] = end.isoformat()
        return status
    except Exception as exc:
        status = price_status(cache_path=cache_path, db=db)
        status["ok"] = False
        status["refreshed"] = False
        status["error"] = _refresh_error(exc)
        status["tickers"] = [
            dict(ticker=DISPLAY_TICKERS.get(symbol, symbol), symbol=symbol, rows=0,
                 row_count=0, first_date=None, last_date=None, currency=None,
                 source=None, ok=False, error=status["error"])
            for symbol in wanted
        ]
        return status


def _refresh_error(exc):
    text = str(exc) or type(exc).__name__
    lowered = text.lower()
    if offline() or "disabled" in lowered:
        return "Live price fetch is disabled"
    if "404" in text or "not found" in lowered:
        return "Market data provider returned no quotes"
    if any(token in lowered for token in ("connect", "timed out", "timeout", "network", "offline")):
        return "Could not reach the market data provider"
    return "Could not refresh market data"


def _rebuild_cash(series, symbols, *, macro=None, cache_path=None, source=None):
    if "CASH" not in symbols:
        return series
    days = sorted({
        day
        for symbol, item in series.items()
        if symbol != "CASH"
        for day in item.get("closes") or {}
    })
    if not days and series.get("CASH"):
        days = sorted(series["CASH"]["closes"])
    if not days:
        return series
    rebuilt = dict(series)
    rebuilt["CASH"] = _cash_series(
        days, macro=macro, cache_path=cache_path,
        source=source or (series.get("CASH") or {}).get("source"),
    )
    return rebuilt


def resolve_prices(*, symbols, csv_path=None, cache_path=None, live=False, currency=BASE,
                   db=None, getter=None, macro=None, macro_cache=None):
    """Load prices and report the source actually used."""
    symbols = tuple(_canonical_symbol(symbol) for symbol in symbols)
    source = "fixture"
    series = {}
    if csv_path:
        series = load_csv(csv_path, currency=currency)
        source = "csv"
    elif db is not None:
        from alpholio.market.cache import load_sqlite_prices, sqlite_has_symbols
        if sqlite_has_symbols(db, symbols):
            series = load_sqlite_prices(db, symbols, currency=currency, macro=macro,
                                        cache_path=macro_cache)
            source = "cache"
    if not series and cache_path and Path(cache_path).is_file():
        loaded = load_cache(cache_path)
        loaded = {_canonical_symbol(symbol): item for symbol, item in loaded.items()}
        needed = [symbol for symbol in symbols if symbol != "CASH"]
        if needed and all(symbol in loaded for symbol in needed):
            series = loaded
            source = "cache"
        elif all(symbol in loaded for symbol in symbols):
            series = loaded
            source = "cache"
    if not series and live:
        series = fetch_live(symbols, currency=currency, getter=getter, macro=macro,
                            cache_path=macro_cache)
        source = next((item.get("source") for item in series.values() if item.get("source")), "yahoo")
        if db is not None:
            from alpholio.market.cache import save_sqlite_prices
            save_sqlite_prices(db, series, source=source)
        if cache_path:
            save_cache(cache_path, series)
    if not series:
        series = load_fixture(macro=macro, cache_path=macro_cache)
        source = "fixture"
    missing = [symbol for symbol in symbols if symbol not in series]
    if missing and live and not csv_path:
        extra = fetch_live(missing, currency=currency, getter=getter, macro=macro,
                           cache_path=macro_cache)
        series.update(extra)
        missing = [symbol for symbol in symbols if symbol not in series]
    if missing:
        fixture = load_fixture(macro=macro, cache_path=macro_cache)
        filled = False
        for symbol in missing:
            if symbol in fixture:
                series[symbol] = fixture[symbol]
                filled = True
        missing = [symbol for symbol in symbols if symbol not in series]
        if filled and source != "fixture":
            source = "fixture" if all(symbol in fixture for symbol in symbols) else source
        if missing:
            raise PriceError("Missing price series")
        if filled and source == "cache":
            # Cached history missed a requested symbol; fixture filled the gap.
            source = "fixture"
    series = _rebuild_cash(series, symbols, macro=macro, cache_path=macro_cache, source=source)
    return {symbol: series[symbol] for symbol in symbols}, source


def load_prices(*, symbols, csv_path=None, cache_path=None, live=False, currency=BASE,
                db=None, getter=None, macro=None, macro_cache=None):
    series, _source = resolve_prices(
        symbols=symbols, csv_path=csv_path, cache_path=cache_path, live=live,
        currency=currency, db=db, getter=getter, macro=macro, macro_cache=macro_cache,
    )
    return series


def _dates(series):
    dates = series.get("_dates")
    if dates is None:
        dates = sorted(series["closes"])
        series["_dates"] = dates
    return dates


def close_on_or_after(series, day, *, limit=5):
    dates = _dates(series)
    index = bisect.bisect_left(dates, day)
    if index >= len(dates):
        raise PriceError("No recent closing price")
    stamp = dates[index]
    if (stamp - day).days > limit:
        raise PriceError("Missing execution price")
    return stamp, series["closes"][stamp]


def close_on_or_before(series, day, *, limit=5):
    dates = _dates(series)
    index = bisect.bisect_right(dates, day) - 1
    if index < 0:
        raise PriceError("No recent closing price")
    stamp = dates[index]
    if (day - stamp).days > limit:
        raise PriceError("No recent closing price")
    return stamp, series["closes"][stamp]


def calendar(series_map, start, end):
    """Executable dates shared by every leg, regardless of strategy order."""
    common = set.intersection(*(set(item["closes"]) for item in series_map.values()))
    return sorted(day for day in common if start <= day <= end)
