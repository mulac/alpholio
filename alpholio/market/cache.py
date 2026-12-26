"""Persistent SQLite cache of daily GBP closes."""

from datetime import UTC, date, datetime
from decimal import Decimal

from alpholio.database import number
from alpholio.flows import BASE
from alpholio.market.yahoo import PriceError, _series

SCHEMA = """
CREATE TABLE IF NOT EXISTS market_prices(
    symbol TEXT NOT NULL,
    date TEXT NOT NULL,
    close_gbp TEXT NOT NULL,
    source TEXT NOT NULL,
    fetched_at TEXT NOT NULL,
    PRIMARY KEY(symbol, date)
);
CREATE TABLE IF NOT EXISTS market_price_meta(
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
"""


def ensure_price_tables(db):
    db.executescript(SCHEMA)


def _now():
    return datetime.now(UTC).isoformat(timespec="seconds")


def save_sqlite_prices(db, series, *, source):
    ensure_price_tables(db)
    fetched = _now()
    rows = []
    for symbol, item in series.items():
        origin = item.get("source") or source
        for day, close in item["closes"].items():
            stamp = day.isoformat() if isinstance(day, date) else str(day)
            rows.append((symbol, stamp, number(close if isinstance(close, Decimal) else Decimal(str(close))),
                         origin, fetched))
    with db:
        db.executemany(
            "INSERT INTO market_prices(symbol, date, close_gbp, source, fetched_at) "
            "VALUES(?,?,?,?,?) ON CONFLICT(symbol, date) DO UPDATE SET "
            "close_gbp=excluded.close_gbp, source=excluded.source, fetched_at=excluded.fetched_at",
            rows,
        )
        db.execute(
            "INSERT INTO market_price_meta(key, value) VALUES('last_refresh', ?) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (fetched,),
        )
        db.execute(
            "INSERT INTO market_price_meta(key, value) VALUES('last_source', ?) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (source,),
        )
    from alpholio.runtime_cache import bump_price_generation
    bump_price_generation()
    return fetched


def sqlite_has_symbols(db, symbols):
    ensure_price_tables(db)
    wanted = [symbol for symbol in symbols if symbol not in {"CASH", "BOE_CASH"}]
    if not wanted:
        return False
    present = {row[0] for row in db.execute("SELECT DISTINCT symbol FROM market_prices")}
    return all(symbol in present for symbol in wanted)


def load_sqlite_prices(db, symbols, *, currency=BASE, macro=None, cache_path=None):
    ensure_price_tables(db)
    series = {}
    for symbol in symbols:
        if symbol in {"CASH", "BOE_CASH"}:
            continue
        rows = db.execute(
            "SELECT date, close_gbp, source FROM market_prices WHERE symbol=? ORDER BY date",
            (symbol,),
        ).fetchall()
        if not rows:
            continue
        closes = {date.fromisoformat(day): Decimal(close) for day, close, _source in rows}
        item = _series(symbol, currency, "total_return", closes)
        item["source"] = "cache"
        item["cached_from"] = rows[-1][2]
        series[symbol] = item
    if "CASH" in symbols or "BOE_CASH" in symbols:
        days = sorted({day for item in series.values() for day in item["closes"]})
        if not days:
            raise PriceError("Empty price series")
        from alpholio.backtest.prices import _cash_series
        series["CASH"] = _cash_series(days, macro=macro, cache_path=cache_path, source="cache")
    missing = [symbol for symbol in symbols if symbol not in series]
    if missing:
        raise PriceError("Missing price series")
    return {symbol: series[symbol] for symbol in symbols}


def cache_coverage(db):
    ensure_price_tables(db)
    rows = []
    for symbol, first, last, count, source in db.execute(
        "SELECT symbol, min(date), max(date), count(*), max(source) "
        "FROM market_prices GROUP BY symbol ORDER BY symbol"
    ):
        rows.append(dict(
            ticker=symbol if "." in symbol or symbol == "CASH" else f"{symbol}.L",
            symbol=symbol,
            currency="GBP",
            kind="cash" if symbol in {"CASH", "BOE_CASH"} else "total_return",
            first_date=first,
            last_date=last,
            row_count=count,
            rows=count,
            source=source,
        ))
    meta = {key: value for key, value in db.execute("SELECT key, value FROM market_price_meta")}
    return rows, meta
