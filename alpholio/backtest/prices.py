"""Historical price series from fixtures, CSV, cache, or optional live fetch."""

import csv
import json
import os
from datetime import date
from decimal import Decimal
from pathlib import Path

from alpholio.flows import BASE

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


class PriceError(ValueError):
    pass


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
    return dict(symbol=symbol, currency=currency, kind=kind, closes=parsed)


def load_fixture(symbols=None):
    wanted = symbols or tuple(FIXTURE)
    missing = [symbol for symbol in wanted if symbol not in FIXTURE]
    if missing:
        raise PriceError("Unknown fixture symbol")
    return {symbol: _series(symbol, FIXTURE[symbol]["currency"], FIXTURE[symbol]["kind"],
                            FIXTURE[symbol]["closes"])
            for symbol in wanted}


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


def fetch_live(symbols, *, currency=BASE):
    if offline():
        raise PriceError("Live price fetch is disabled")
    import httpx

    series = {}
    for symbol in symbols:
        if symbol == "CASH":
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
        series[symbol] = _series(symbol, currency, "total_return", closes)
    if "CASH" in symbols:
        days = sorted({day for item in series.values() for day in item["closes"]})
        series["CASH"] = _series("CASH", currency, "cash", {day: Decimal(1) for day in days})
    return series


def load_prices(*, symbols, csv_path=None, cache_path=None, live=False, currency=BASE):
    if csv_path:
        series = load_csv(csv_path, currency=currency)
    elif cache_path and Path(cache_path).is_file():
        series = load_cache(cache_path)
    elif live:
        series = fetch_live(symbols, currency=currency)
        if cache_path:
            save_cache(cache_path, series)
    else:
        series = load_fixture()
    missing = [symbol for symbol in symbols if symbol not in series]
    if missing:
        if live and not csv_path:
            extra = fetch_live(missing, currency=currency)
            series.update(extra)
            missing = [symbol for symbol in symbols if symbol not in series]
        if missing:
            raise PriceError("Missing price series")
    return {symbol: series[symbol] for symbol in symbols}


def close_on_or_after(series, day, *, limit=5):
    dates = sorted(series["closes"])
    for stamp in dates:
        if stamp >= day:
            if (stamp - day).days > limit:
                raise PriceError("Missing execution price")
            return stamp, series["closes"][stamp]
    raise PriceError("No recent closing price")


def close_on_or_before(series, day, *, limit=5):
    chosen = None
    for stamp in sorted(series["closes"]):
        if stamp <= day:
            chosen = stamp
        else:
            break
    if chosen is None or (day - chosen).days > limit:
        raise PriceError("No recent closing price")
    return chosen, series["closes"][chosen]


def calendar(series_map, start, end):
    days = sorted({day for item in series_map.values() for day in item["closes"]
                   if start <= day <= end})
    if not days:
        raise PriceError("No prices in range")
    return days
