"""Parse Trading 212, IBKR and Monzo CSV exports into canonical ledger events."""

import csv
import hashlib
import io
from datetime import UTC, datetime
from decimal import Decimal, InvalidOperation
from zoneinfo import ZoneInfo

from alpholio.core.models import Batch, Event
from alpholio.database import connect, number, readonly_connect
from alpholio.flows import to_base
from alpholio.portfolio.management import sync

LONDON = ZoneInfo("Europe/London")
MAX_CSV_BYTES = 10 * 1024 * 1024
PROVIDERS = {
    "trading212": ("trading212", "csv"),
    "t212": ("trading212", "csv"),
    "isa": ("trading212", "csv"),
    "invest": ("trading212", "csv"),
    "ibkr": ("ibkr", "csv"),
    "monzo": ("monzo", "csv"),
}


class ImportError(ValueError):
    pass


def _text(value):
    return (value or "").strip()


def _decimal(value):
    text = _text(value).replace(",", "")
    if not text:
        return None
    try:
        amount = Decimal(text)
    except (InvalidOperation, ValueError):
        raise ImportError("Invalid amount") from None
    if not amount.is_finite():
        raise ImportError("Invalid amount")
    return amount


def _digest(*parts):
    payload = "|".join("" if part is None else str(part) for part in parts)
    return hashlib.sha256(payload.encode()).hexdigest()[:24]


def _aware(stamp, default=UTC):
    if stamp.tzinfo is None:
        return stamp.replace(tzinfo=default)
    return stamp


def _parse_time(value, *, dayfirst=False, default=UTC):
    text = _text(value)
    if not text:
        raise ImportError("Missing timestamp")
    text = text.replace("Z", "+00:00")
    for fmt in (
        "%Y-%m-%d %H:%M:%S%z", "%Y-%m-%d %H:%M:%S", "%Y-%m-%dT%H:%M:%S%z",
        "%Y-%m-%dT%H:%M:%S", "%Y-%m-%d, %H:%M:%S", "%Y-%m-%d",
        "%d/%m/%Y %H:%M:%S", "%d/%m/%Y", "%Y%m%d", "%Y%m%d;%H%M%S",
    ):
        try:
            parsed = datetime.strptime(text, fmt)
            return _aware(parsed, default)
        except ValueError:
            continue
    try:
        parsed = datetime.fromisoformat(text)
        return _aware(parsed, default)
    except ValueError:
        pass
    if dayfirst:
        raise ImportError("Unrecognised date")
    raise ImportError("Unrecognised date")


def _header_map(row):
    return {_text(name).lower(): index for index, name in enumerate(row)}


def _cell(row, headers, *names):
    for name in names:
        index = headers.get(name.lower())
        if index is not None and index < len(row):
            return row[index]
    return ""


def _read_rows(text):
    if text.startswith("\ufeff"):
        text = text[1:]
    sample = text[:4096]
    try:
        dialect = csv.Sniffer().sniff(sample, delimiters=",;\t")
    except csv.Error:
        dialect = csv.excel
    return list(csv.reader(io.StringIO(text), dialect))


def _t212_kind(action):
    token = _text(action).lower()
    if token in {"deposit"}:
        return "deposit", 1
    if token in {"withdrawal", "withdraw"}:
        return "withdrawal", -1
    if "interest" in token:
        return "interest", 1
    if token.startswith("dividend"):
        return "dividend", 1
    if "buy" in token:
        return "buy", -1
    if "sell" in token:
        return "sell", 1
    if "conversion" in token or token == "fx":
        return "fx", 1
    if "fee" in token or "stamp duty" in token:
        return "fee", -1
    if "transfer" in token:
        return "transfer", 1
    return "other", 1


def parse_trading212(text):
    rows = _read_rows(text)
    if not rows:
        raise ImportError("Empty CSV")
    headers = _header_map(rows[0])
    if "action" not in headers or not any(key.startswith("time") for key in headers):
        raise ImportError("Not a Trading 212 CSV export")
    events = []
    for row in rows[1:]:
        if not any(_text(cell) for cell in row):
            continue
        action = _cell(row, headers, "Action")
        if not _text(action):
            continue
        stamp = _parse_time(_cell(row, headers, "Time (UTC)", "Time"))
        kind, sign = _t212_kind(action)
        total = _decimal(_cell(row, headers, "Total")) or Decimal(0)
        currency = _text(_cell(row, headers, "Currency (Total)")) or "GBP"
        amount = abs(total) * sign if kind != "fx" else total
        if kind == "other" and total:
            amount = total
        identity = _text(_cell(row, headers, "ID")) or _digest(
            action, stamp.isoformat(), total, _cell(row, headers, "Ticker"),
            _cell(row, headers, "No. of shares"),
        )
        fx = _decimal(_cell(row, headers, "Exchange rate"))
        if currency == "GBP":
            fx_to_base = Decimal(1)
        elif fx and fx > 0:
            fx_to_base = fx
        else:
            fx_to_base = None
        quantity = _decimal(_cell(row, headers, "No. of shares"))
        if kind == "sell" and quantity is not None:
            quantity = -abs(quantity)
        events.append(Event(
            external_id="csv:" + identity, kind=kind, occurred_at=stamp,
            amount=amount, currency=currency, instrument=_text(_cell(row, headers, "Ticker")) or None,
            quantity=quantity, description=_text(_cell(row, headers, "Name", "Notes")) or action,
            category=action, fx_to_base=fx_to_base,
        ))
    if not events:
        raise ImportError("No Trading 212 rows found")
    return events


def _ibkr_sections(rows):
    sections = {}
    headers = {}
    currency = {}
    for row in rows:
        if len(row) < 2:
            continue
        section, kind = _text(row[0]), _text(row[1])
        if kind == "Header":
            headers[section] = [_text(cell) for cell in row[2:]]
            continue
        if kind != "Data":
            continue
        values = row[2:]
        header = headers.get(section) or []
        mapped = {header[i]: values[i] if i < len(values) else "" for i in range(len(header))}
        first = _text(values[0]) if values else ""
        if first in {"GBP", "USD", "EUR", "GBX"} and not any(_text(cell) for cell in values[1:]):
            currency[section] = first
            continue
        if first.lower().startswith("total"):
            continue
        mapped["_currency"] = mapped.get("Currency") or currency.get(section) or "GBP"
        sections.setdefault(section, []).append(mapped)
    return sections


def _ibkr_stamp(row):
    raw = row.get("Date/Time") or row.get("Date") or row.get("Settle Date") or ""
    return _parse_time(raw, default=LONDON)


def parse_ibkr(text):
    rows = _read_rows(text)
    if not rows:
        raise ImportError("Empty CSV")
    if not any(len(row) >= 2 and _text(row[1]) in {"Header", "Data"} for row in rows[:20]):
        raise ImportError("Not an IBKR Activity Statement CSV")
    sections = _ibkr_sections(rows)
    events = []

    def add(section, row, kind, amount, identity_parts, instrument=None, quantity=None):
        stamp = _ibkr_stamp(row)
        currency = _text(row.get("_currency") or row.get("Currency") or "GBP") or "GBP"
        identity = _digest(section, stamp.isoformat(), amount, currency, *identity_parts)
        events.append(Event(
            external_id="csv:" + identity, kind=kind, occurred_at=stamp,
            amount=amount, currency=currency, instrument=instrument, quantity=quantity,
            description=_text(row.get("Description") or row.get("Symbol") or section),
            category=section, fx_to_base=Decimal(1) if currency == "GBP" else None,
        ))

    seen = {}

    def uniq(parts):
        key = tuple(parts)
        seen[key] = seen.get(key, 0) + 1
        return (*parts, seen[key])

    for row in sections.get("Deposits & Withdrawals", []) + sections.get("Deposits/Withdrawals", []):
        amount = _decimal(row.get("Amount"))
        if amount is None:
            continue
        kind = "cash:Deposits/Withdrawals"
        add("Deposits & Withdrawals", row, kind, amount,
            uniq((row.get("Description"), amount)))
    for row in sections.get("Dividends", []):
        amount = _decimal(row.get("Amount"))
        if amount is None:
            continue
        add("Dividends", row, "cash:Dividends", amount, uniq((row.get("Description"), amount)))
    for row in sections.get("Withholding Tax", []):
        amount = _decimal(row.get("Amount"))
        if amount is None:
            continue
        add("Withholding Tax", row, "cash:Withholding Tax", amount, uniq((row.get("Description"), amount)))
    for row in sections.get("Interest", []):
        amount = _decimal(row.get("Amount"))
        if amount is None:
            continue
        add("Interest", row, "cash:Broker Interest Received", amount, uniq((row.get("Description"), amount)))
    for row in sections.get("Fees", []):
        amount = _decimal(row.get("Amount"))
        if amount is None:
            continue
        add("Fees", row, "cash:Other Fees", amount, uniq((row.get("Description"), amount)))
    for row in sections.get("Trades", []):
        discriminator = _text(row.get("DataDiscriminator") or "Order")
        if discriminator and discriminator not in {"Order", "Trade"}:
            continue
        quantity = _decimal(row.get("Quantity"))
        proceeds = _decimal(row.get("Proceeds"))
        commission = _decimal(row.get("Comm/Fee")) or Decimal(0)
        if quantity is None:
            continue
        kind = "buy" if quantity > 0 else "sell"
        amount = (proceeds or Decimal(0)) + commission
        add("Trades", row, kind, amount, uniq((row.get("Symbol"), quantity, proceeds)),
            instrument=_text(row.get("Symbol")) or None, quantity=quantity)
    if not events:
        raise ImportError("No IBKR cash-flow rows found")
    return events


def parse_monzo(text):
    rows = _read_rows(text)
    if not rows:
        raise ImportError("Empty CSV")
    headers = _header_map(rows[0])
    if "transaction id" not in headers or "amount" not in headers:
        raise ImportError("Not a Monzo CSV export")
    events = []
    for row in rows[1:]:
        if not any(_text(cell) for cell in row):
            continue
        identity = _text(_cell(row, headers, "Transaction ID"))
        if not identity:
            continue
        date = _text(_cell(row, headers, "Date"))
        time = _text(_cell(row, headers, "Time")) or "00:00:00"
        stamp = _parse_time(f"{date} {time}", dayfirst=True, default=LONDON)
        amount = _decimal(_cell(row, headers, "Amount"))
        if amount is None:
            continue
        currency = _text(_cell(row, headers, "Currency")) or "GBP"
        kind_name = _text(_cell(row, headers, "Type"))
        category = _text(_cell(row, headers, "Category"))
        description = _text(_cell(row, headers, "Name", "Description")) or kind_name
        token = f"{kind_name} {category} {description}".lower()
        kind = "pot_transfer" if "pot" in token else "bank_transaction"
        events.append(Event(
            external_id="tx:" + identity, kind=kind, occurred_at=stamp,
            amount=amount, currency=currency, description=description,
            category=category or kind_name, fx_to_base=Decimal(1) if currency == "GBP" else None,
        ))
    if not events:
        raise ImportError("No Monzo rows found")
    return events


PARSERS = {
    "trading212": parse_trading212,
    "ibkr": parse_ibkr,
    "monzo": parse_monzo,
}


def resolve_provider(name):
    key = _text(name).lower()
    if key not in PROVIDERS:
        raise ImportError("Unknown provider")
    return PROVIDERS[key]


def parse_csv(provider, text):
    resolved, _label = resolve_provider(provider)
    return resolved, PARSERS[resolved](text)


def _decode_csv(text):
    if isinstance(text, bytes):
        if len(text) > MAX_CSV_BYTES:
            raise ImportError("CSV exceeds 10 MB")
        return text.decode("utf-8-sig")
    if len(text.encode()) > MAX_CSV_BYTES:
        raise ImportError("CSV exceeds 10 MB")
    return text


def detect_provider(text):
    """Identify a Trading 212, IBKR or Monzo export from its header shape."""
    text = _decode_csv(text)
    rows = _read_rows(text)
    if not rows:
        raise ImportError("Empty CSV")
    headers = _header_map(rows[0])
    if "transaction id" in headers and "amount" in headers:
        return "monzo"
    if "action" in headers and any(key.startswith("time") for key in headers):
        return "trading212"
    if any(len(row) >= 2 and _text(row[1]) in {"Header", "Data"} for row in rows[:20]):
        return "ibkr"
    raise ImportError("Unrecognised CSV export")


def _existing_ids(db_path, provider, label):
    db = readonly_connect(db_path) if db_path else None
    if db is None:
        return set()
    try:
        rows = db.execute(
            "SELECT e.external_id FROM events e JOIN accounts a ON a.id=e.account "
            "WHERE a.provider=? AND a.label=?",
            (provider, label),
        ).fetchall()
        return {row[0] for row in rows}
    except Exception:
        return set()
    finally:
        db.close()


def preview(provider, text):
    resolved, events = parse_csv(provider, text)
    stamps = [event.occurred_at for event in events]
    kinds = {}
    for event in events:
        kinds[event.kind] = kinds.get(event.kind, 0) + 1
    return dict(
        provider=resolved, rows=len(events), kinds=kinds,
        start=min(stamps).date().isoformat(), end=max(stamps).date().isoformat(),
        sample=[dict(kind=event.kind, occurred_at=event.occurred_at.isoformat(),
                     amount=str(event.amount), currency=event.currency,
                     description=event.description) for event in events[:8]],
    )


def preview_csv(db_path, provider, text):
    """Parse a CSV and compare it with the ledger. Never writes to SQLite."""
    text = _decode_csv(text)
    detected = detect_provider(text)
    if provider:
        resolved, label = resolve_provider(provider)
        if resolved != detected:
            raise ImportError("CSV does not match the selected provider")
    else:
        resolved, label = resolve_provider(detected)
    events = PARSERS[resolved](text)
    existing = _existing_ids(db_path, resolved, label)
    seen = set()
    new_rows = 0
    duplicate_rows = 0
    inflow = Decimal(0)
    outflow = Decimal(0)
    missing_fx = 0
    preview_rows = []
    warnings = []
    for event in events:
        row_warnings = []
        in_file = event.external_id in seen
        in_ledger = event.external_id in existing
        duplicate = in_file or in_ledger
        if in_file:
            row_warnings.append("Duplicate ID in this file")
        elif in_ledger:
            row_warnings.append("Already in ledger")
        seen.add(event.external_id)
        if duplicate:
            duplicate_rows += 1
        else:
            new_rows += 1
        gbp = to_base(event.amount, event.currency, event.fx_to_base)
        if gbp is None:
            missing_fx += 1
            row_warnings.append("Missing GBP conversion rate")
        elif gbp > 0:
            inflow += gbp
        elif gbp < 0:
            outflow += -gbp
        if len(preview_rows) < 10:
            preview_rows.append(dict(
                kind=event.kind, occurred_at=event.occurred_at.isoformat(),
                amount=str(event.amount), currency=event.currency,
                amount_base=None if gbp is None else number(gbp),
                description=event.description, duplicate=duplicate,
                warnings=row_warnings,
            ))
    if missing_fx:
        warnings.append(f"{missing_fx} rows missing a GBP conversion rate")
    if duplicate_rows:
        warnings.append(f"{duplicate_rows} duplicate rows will be skipped")
    stamps = [event.occurred_at for event in events]
    start = min(stamps).date().isoformat()
    end = max(stamps).date().isoformat()
    return dict(
        ok=True, dry_run=True, provider=resolved, detected_provider=detected,
        rows=len(events), total_parsed_rows=len(events),
        new_rows=new_rows, duplicate_rows=duplicate_rows,
        min_date=start, max_date=end, start=start, end=end,
        net=dict(inflow=number(inflow), outflow=number(outflow),
                 net=number(inflow - outflow), currency="GBP", missing_fx=missing_fx),
        preview=preview_rows, sample=preview_rows[:8], warnings=warnings,
        inserted=0, skipped=duplicate_rows,
    )


class _CsvProvider:
    def __init__(self, provider, label, events):
        self.provider = provider
        self.label = label
        self.events = tuple(events)

    def sync(self, cursor):
        return Batch(account=f"csv:{self.provider}:{self.label}", raw={"csv": "import"},
                     events=self.events, cursor=cursor or "csv")


def import_csv(db_path, provider, text, *, dry_run=False):
    text = _decode_csv(text)
    if dry_run:
        if not provider:
            provider = detect_provider(text)
        return preview_csv(db_path, provider, text)
    if not provider:
        provider = detect_provider(text)
    summary = preview(provider, text)
    resolved, label = resolve_provider(provider)
    _resolved, events = parse_csv(provider, text)
    db = connect(db_path)
    try:
        before = db.execute("SELECT count(*) FROM events").fetchone()[0]
        sync(db, _CsvProvider(resolved, label, events))
        after = db.execute("SELECT count(*) FROM events").fetchone()[0]
    finally:
        db.close()
    inserted = after - before
    summary.update(ok=True, dry_run=False, inserted=inserted, skipped=len(events) - inserted)
    return summary
