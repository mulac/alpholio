"""Resolve local report inputs for CLI, HTTP and MCP on the caller's snapshot."""

from datetime import date

from alpholio.backtest.prices import load_fixture, resolve_prices
from alpholio.macro import default_cache_path, load_macro
from alpholio.planning import london_today
from alpholio.runtime_cache import CACHE, macro_fingerprint, price_fingerprint


def requested_as_of(raw):
    return date.fromisoformat(str(raw)) if raw else london_today()


def price_cache_path(settings):
    return settings.price_cache or settings.db.parent / "price-cache.json"


def report_prices(settings, symbols, *, db, live=False, sample=False, csv_path=None, cache_path=None):
    macro_path = default_cache_path(settings.db)
    if sample:
        return load_fixture(symbols, macro=load_macro(cache_path=macro_path)), "fixture"
    csv_path = csv_path or settings.price_series
    cache_path = cache_path or price_cache_path(settings)
    key = (
        str(settings.db), tuple(symbols),
        price_fingerprint(db, csv_path=csv_path, cache_path=cache_path),
        macro_fingerprint(macro_path),
    )
    cached = None if live else CACHE.get("prices", key)
    if cached is not None:
        return cached
    payload = resolve_prices(
        symbols=symbols, csv_path=csv_path, cache_path=cache_path, live=live, db=db,
        macro=load_macro(cache_path=macro_path), macro_cache=macro_path,
    )
    if not live:
        CACHE.set("prices", key, payload)
    return payload
