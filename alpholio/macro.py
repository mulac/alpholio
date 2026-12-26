"""Official UK CPIH inflation and Bank of England Bank Rate series."""

from __future__ import annotations

import bisect
import csv
import json
import os
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal, localcontext
from io import StringIO
from pathlib import Path

from alpholio.database import number
from alpholio.macro_fallback import (
    BANK_RATE_AS_OF,
    BANK_RATE_CHANGES,
    BANK_RATE_SERIES,
    CPIH_ANNUAL_RATE,
    CPIH_ANNUAL_SERIES,
    CPIH_AS_OF,
    CPIH_INDEX,
    CPIH_SERIES,
)

ONS_CSV = "https://www.ons.gov.uk/generator?format=csv&uri=/economy/inflationandpriceindices/timeseries/{series}/mm23"
BOE_CSV = (
    "https://www.bankofengland.co.uk/boeapps/iadb/fromshowcolumns.asp"
    "?csv.x=yes&Datefrom=01/Jan/2018&Dateto={end}&SeriesCodes=IUDBEDR"
    "&CSVF=TN&UsingCodes=Y&VPD=Y&VFD=N"
)
USER_AGENT = "Alpholio/0.1 (https://github.com/mulac/alpholio; official UK macro cache)"
MONTHS = {
    "JAN": 1, "FEB": 2, "MAR": 3, "APR": 4, "MAY": 5, "JUN": 6,
    "JUL": 7, "AUG": 8, "SEP": 9, "OCT": 10, "NOV": 11, "DEC": 12,
}
ZERO = Decimal(0)


class MacroError(ValueError):
    pass


def offline():
    return bool(os.environ.get("CI") or os.environ.get("ALPHOLIO_OFFLINE"))


def default_cache_path(db_path=None):
    if db_path:
        return Path(db_path).expanduser().resolve().parent / "macro-cache.json"
    return Path("/data/macro-cache.json")


def _dec(value):
    return value if isinstance(value, Decimal) else Decimal(str(value))


def _month_key(day):
    if isinstance(day, datetime):
        day = day.date()
    if isinstance(day, date):
        return f"{day.year:04d}-{day.month:02d}"
    text = str(day)
    if len(text) >= 7 and text[4] == "-":
        return text[:7]
    raise MacroError("Invalid month")


def _parse_ons_month(label):
    parts = str(label).strip().split()
    if len(parts) != 2 or not parts[0].isdigit():
        return None
    month = MONTHS.get(parts[1].upper())
    if not month:
        return None
    return f"{int(parts[0]):04d}-{month:02d}"


def parse_ons_csv(text, *, series):
    """Parse an ONS MM23 CSV and keep monthly observations only."""
    reader = csv.reader(StringIO(text))
    monthly = {}
    found = None
    for row in reader:
        if len(row) < 2:
            continue
        key, value = row[0].strip(), row[1].strip()
        if key == "CDID":
            found = value
            continue
        month = _parse_ons_month(key)
        if not month or not value:
            continue
        amount = _dec(value)
        if not amount.is_finite():
            continue
        monthly[month] = amount
    if found and found.upper() != series.upper():
        raise MacroError("ONS series mismatch")
    if not monthly:
        raise MacroError("ONS CSV contained no monthly observations")
    return monthly


def parse_boe_csv(text):
    """Parse the Bank of England IADB CSV for IUDBEDR."""
    reader = csv.DictReader(StringIO(text))
    if not reader.fieldnames or "DATE" not in reader.fieldnames:
        raise MacroError("Bank of England CSV is missing a DATE column")
    rate_key = "IUDBEDR" if "IUDBEDR" in reader.fieldnames else reader.fieldnames[-1]
    rates = {}
    for row in reader:
        raw_day = (row.get("DATE") or "").strip()
        raw_rate = (row.get(rate_key) or "").strip()
        if not raw_day or not raw_rate:
            continue
        try:
            day = datetime.strptime(raw_day, "%d %b %Y").date()
        except ValueError:
            try:
                day = date.fromisoformat(raw_day)
            except ValueError as exc:
                raise MacroError("Invalid Bank Rate date") from exc
        rate = _dec(raw_rate)
        if not rate.is_finite() or rate < 0:
            raise MacroError("Invalid Bank Rate")
        rates[day] = rate
    if not rates:
        raise MacroError("Bank of England CSV contained no observations")
    return rates


def _fallback_cpih():
    return {month: _dec(value) for month, value in CPIH_INDEX.items()}


def _fallback_annual():
    return {month: _dec(value) for month, value in CPIH_ANNUAL_RATE.items()}


def _fallback_bank_rate():
    changes = sorted((date.fromisoformat(day), _dec(rate)) for day, rate in BANK_RATE_CHANGES.items())
    start = changes[0][0]
    end = date.fromisoformat(BANK_RATE_AS_OF)
    rates = {}
    cursor = start
    index = 0
    current = changes[0][1]
    while cursor <= end:
        while index + 1 < len(changes) and changes[index + 1][0] <= cursor:
            index += 1
            current = changes[index][1]
        rates[cursor] = current
        cursor += timedelta(days=1)
    return rates


def fallback_snapshot():
    cpih = _fallback_cpih()
    annual = _fallback_annual()
    bank = _fallback_bank_rate()
    return dict(
        cpih=cpih,
        cpih_annual=annual,
        bank_rate=bank,
        inflation_as_of=CPIH_AS_OF,
        bank_rate_as_of=BANK_RATE_AS_OF,
        source="fallback",
        cpih_series=CPIH_SERIES,
        cpih_annual_series=CPIH_ANNUAL_SERIES,
        bank_rate_series=BANK_RATE_SERIES,
        fetched_at=None,
    )


def _serialise(snapshot):
    return dict(
        cpih={month: format(value, "f") for month, value in sorted(snapshot["cpih"].items())},
        cpih_annual={month: format(value, "f") for month, value in sorted(snapshot["cpih_annual"].items())},
        bank_rate={day.isoformat(): format(rate, "f") for day, rate in sorted(snapshot["bank_rate"].items())},
        inflation_as_of=snapshot["inflation_as_of"],
        bank_rate_as_of=snapshot["bank_rate_as_of"],
        source=snapshot.get("source") or "cache",
        cpih_series=snapshot.get("cpih_series") or CPIH_SERIES,
        cpih_annual_series=snapshot.get("cpih_annual_series") or CPIH_ANNUAL_SERIES,
        bank_rate_series=snapshot.get("bank_rate_series") or BANK_RATE_SERIES,
        fetched_at=snapshot.get("fetched_at"),
    )


def _deserialise(payload):
    cpih = {month: _dec(value) for month, value in (payload.get("cpih") or {}).items()}
    annual = {month: _dec(value) for month, value in (payload.get("cpih_annual") or {}).items()}
    bank = {date.fromisoformat(day): _dec(rate) for day, rate in (payload.get("bank_rate") or {}).items()}
    if not cpih or not bank:
        raise MacroError("Macro cache is incomplete")
    inflation_as_of = payload.get("inflation_as_of") or max(cpih)
    bank_as_of = payload.get("bank_rate_as_of") or max(bank).isoformat()
    return dict(
        cpih=cpih,
        cpih_annual=annual,
        bank_rate=bank,
        inflation_as_of=inflation_as_of,
        bank_rate_as_of=bank_as_of,
        source=payload.get("source") or "cache",
        cpih_series=payload.get("cpih_series") or CPIH_SERIES,
        cpih_annual_series=payload.get("cpih_annual_series") or CPIH_ANNUAL_SERIES,
        bank_rate_series=payload.get("bank_rate_series") or BANK_RATE_SERIES,
        fetched_at=payload.get("fetched_at"),
    )


def load_cache(path):
    payload = json.loads(Path(path).read_text())
    return _deserialise(payload)


def save_cache(path, snapshot):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(_serialise(snapshot), indent=2, sort_keys=True))
    return snapshot


def _http_get(url, getter=None):
    if getter is not None:
        return getter(url)
    import httpx

    response = httpx.get(url, headers={"User-Agent": USER_AGENT, "Accept": "text/csv"},
                         timeout=30, follow_redirects=True)
    response.raise_for_status()
    return response.text


def fetch_live(*, getter=None, today=None):
    if offline() and getter is None:
        raise MacroError("Live macro fetch is disabled")
    today = today or date.today()
    cpih = parse_ons_csv(_http_get(ONS_CSV.format(series="l522"), getter), series="L522")
    annual = parse_ons_csv(_http_get(ONS_CSV.format(series="l55o"), getter), series="L55O")
    end = today.strftime("%d/%b/%Y")
    bank = parse_boe_csv(_http_get(BOE_CSV.format(end=end), getter))
    inflation_as_of = max(cpih)
    bank_as_of = max(bank).isoformat()
    return dict(
        cpih=cpih,
        cpih_annual=annual,
        bank_rate=bank,
        inflation_as_of=inflation_as_of,
        bank_rate_as_of=bank_as_of,
        source="ons+boe",
        cpih_series=CPIH_SERIES,
        cpih_annual_series=CPIH_ANNUAL_SERIES,
        bank_rate_series=BANK_RATE_SERIES,
        fetched_at=datetime.now(UTC).isoformat(timespec="seconds"),
    )


def load_macro(*, cache_path=None, live=False, getter=None):
    """Load CPIH and Bank Rate from cache, live fetch, or the bundled fallback."""
    cache_path = Path(cache_path) if cache_path else None
    if live:
        try:
            snapshot = fetch_live(getter=getter)
            if cache_path:
                save_cache(cache_path, snapshot)
            from alpholio.runtime_cache import bump_macro_generation
            bump_macro_generation()
            return snapshot
        except Exception:
            pass
    if cache_path and cache_path.is_file():
        try:
            from alpholio.runtime_cache import CACHE, file_stamp
            stamp = file_stamp(cache_path)
            cached = CACHE.get("macro", stamp)
            if cached is not None:
                return cached
            snapshot = load_cache(cache_path)
            snapshot["source"] = snapshot.get("source") or "cache"
            if snapshot["source"] == "ons+boe":
                snapshot["source"] = "cache"
            CACHE.set("macro", stamp, snapshot)
            return snapshot
        except (OSError, MacroError, json.JSONDecodeError, KeyError, ValueError):
            pass
    from alpholio.runtime_cache import CACHE
    cached = CACHE.get("macro", ("fallback",))
    if cached is not None:
        return cached
    snapshot = fallback_snapshot()
    CACHE.set("macro", ("fallback",), snapshot)
    return snapshot


def refresh_macro(*, cache_path=None, getter=None):
    """Refresh official macro series. Failures stay in the payload."""
    cache_path = Path(cache_path) if cache_path else None
    try:
        snapshot = fetch_live(getter=getter)
        if cache_path:
            save_cache(cache_path, snapshot)
        from alpholio.runtime_cache import bump_macro_generation
        bump_macro_generation()
        status = macro_status(cache_path=cache_path, snapshot=snapshot)
        status["ok"] = True
        status["refreshed"] = True
        return status
    except Exception as exc:
        snapshot = load_macro(cache_path=cache_path, live=False)
        status = macro_status(cache_path=cache_path, snapshot=snapshot)
        status["ok"] = False
        status["refreshed"] = False
        status["error"] = _refresh_error(exc)
        return status


def _refresh_error(exc):
    text = str(exc) or type(exc).__name__
    lowered = text.lower()
    if offline() or "disabled" in lowered:
        return "Live macro fetch is disabled"
    if any(token in lowered for token in ("connect", "timed out", "timeout", "network", "offline")):
        return "Could not reach the official UK statistics provider"
    return "Could not refresh official UK macro data"


def macro_status(*, cache_path=None, snapshot=None):
    snapshot = snapshot or load_macro(cache_path=cache_path, live=False)
    latest_cpih = snapshot["cpih"].get(snapshot["inflation_as_of"])
    latest_rate = None
    if snapshot["bank_rate"]:
        latest_day = max(snapshot["bank_rate"])
        latest_rate = snapshot["bank_rate"][latest_day]
    return dict(
        ok=True,
        source=snapshot.get("source") or "fallback",
        inflation_as_of=snapshot["inflation_as_of"],
        bank_rate_as_of=snapshot["bank_rate_as_of"],
        cpih_series=snapshot.get("cpih_series") or CPIH_SERIES,
        bank_rate_series=snapshot.get("bank_rate_series") or BANK_RATE_SERIES,
        cpih_index=None if latest_cpih is None else number(latest_cpih),
        bank_rate_pct=None if latest_rate is None else number(latest_rate),
        cpih_months=len(snapshot["cpih"]),
        bank_rate_days=len(snapshot["bank_rate"]),
        fetched_at=snapshot.get("fetched_at"),
        cache_path=None if cache_path is None else str(cache_path),
        fallback=snapshot.get("source") == "fallback",
        hold_flat=True,
        offline=offline(),
    )


def cpih_on(snapshot, day):
    """CPIH index for a calendar day. Holds the last published month flat."""
    month = _month_key(day)
    series = snapshot["cpih"]
    if month in series:
        return series[month]
    published = snapshot.get("inflation_as_of") or max(series)
    if month > published:
        return series[published]
    earlier = [key for key in series if key <= month]
    if earlier:
        return series[max(earlier)]
    return series[min(series)]


def _bank_rate_days(snapshot):
    days = snapshot.get("_bank_rate_days")
    if days is None:
        days = sorted(snapshot["bank_rate"])
        snapshot["_bank_rate_days"] = days
    return days


def bank_rate_on(snapshot, day):
    """Bank Rate in percent for a calendar day. Holds the last published rate."""
    if isinstance(day, datetime):
        day = day.date()
    series = snapshot["bank_rate"]
    if day in series:
        return series[day]
    days = _bank_rate_days(snapshot)
    index = bisect.bisect_right(days, day) - 1
    if index >= 0:
        return series[days[index]]
    return series[days[0]]


def inflate_to(amount, day, as_of, snapshot):
    """Restate a GBP amount in as-of purchasing power using official CPIH."""
    amount = _dec(amount)
    base = cpih_on(snapshot, day)
    target = cpih_on(snapshot, as_of)
    if base <= 0:
        raise MacroError("Invalid CPIH index")
    return amount * target / base


def deflate_cpih(amount, origin, day, snapshot):
    """Restate a later GBP amount in origin-month purchasing power."""
    amount = _dec(amount)
    start = cpih_on(snapshot, origin)
    current = cpih_on(snapshot, day)
    if current <= 0:
        raise MacroError("Invalid CPIH index")
    return amount * start / current


def realised_cpi(snapshot, start, end):
    """Annualised CPIH change between two dates, or None if the window is empty."""
    start_index = cpih_on(snapshot, start)
    end_index = cpih_on(snapshot, end)
    if start_index <= 0 or end_index <= 0:
        return None
    days = (end - start).days if isinstance(end, date) and isinstance(start, date) else 0
    if days <= 0:
        return ZERO
    years = Decimal(days) / Decimal(365)
    with localcontext() as ctx:
        ctx.prec = 48
        return (end_index / start_index) ** (1 / years) - 1


def cash_closes(days, snapshot, *, start_value=Decimal(1)):
    """Compound a cash unit at Bank Rate / 365 for each calendar day."""
    ordered = sorted(days)
    if not ordered:
        raise MacroError("Empty cash calendar")
    closes = {}
    value = _dec(start_value)
    prev = ordered[0]
    closes[prev] = value
    with localcontext() as ctx:
        ctx.prec = 48
        daily = Decimal(365)
        hundred = Decimal(100)
        for day in ordered[1:]:
            cursor = prev
            while cursor < day:
                rate = bank_rate_on(snapshot, cursor) / hundred
                value *= 1 + rate / daily
                cursor += timedelta(days=1)
            closes[day] = value
            prev = day
    return closes


def cash_series(days, snapshot, *, currency="GBP"):
    closes = cash_closes(days, snapshot)
    return dict(
        symbol="CASH",
        currency=currency,
        kind="cash",
        closes=closes,
        source=snapshot.get("source") or "fallback",
        bank_rate_as_of=snapshot.get("bank_rate_as_of"),
        benchmark="boe_bank_rate",
    )
