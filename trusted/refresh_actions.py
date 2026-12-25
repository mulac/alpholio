"""Fetch the US reference universe without reading broker credentials or holdings."""

import argparse
import hashlib
import json
import os
import re
import sys
import tempfile
import time
from datetime import date, datetime, timezone
from decimal import Decimal
from http.client import HTTPSConnection
from pathlib import Path
from urllib.parse import urlencode

if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    import actions
else:
    from trusted import actions

HOST = "data.alpaca.markets"
PATH = "/v1/corporate-actions"
TYPES = {
    "forward_split": "split", "reverse_split": "split",
    "stock_dividend": "stock_dividend", "spin_off": "spin_off",
    "stock_merger": "merger", "name_change": "rename",
}


def us_isin(cusip):
    """US domestic identifiers embed the CUSIP plus an ISIN check digit."""
    if not isinstance(cusip, str) or not re.fullmatch("[A-Z0-9]{9}", cusip):
        raise ValueError("Missing security identifier")
    stem = "US" + cusip
    digits = "".join(str(int(c, 36)) for c in stem)
    total = sum(sum(divmod(int(c) * (2 if i % 2 == 0 else 1), 10))
                for i, c in enumerate(reversed(digits)))
    return stem + str(-total % 10)


def security(row, prefix=""):
    explicit = row.get(prefix + "isin")
    cusip = row.get(prefix + "cusip")
    if explicit and explicit.startswith("US") and cusip and explicit != us_isin(cusip):
        raise ValueError("Contradictory identifiers")
    return explicit or us_isin(cusip)


def normalize(kind, row):
    old_key, new_key = {
        "reverse_split": ("old_", "new_"),
        "stock_merger": ("acquiree_", "acquirer_"),
        "spin_off": ("source_", "new_"),
        "name_change": ("old_", "new_"),
    }.get(kind, ("", ""))
    original = security(row, old_key)
    target = security(row, new_key) if new_key else original
    effective = {"stock_merger": "effective_date", "name_change": "process_date"}.get(kind, "ex_date")
    if kind == "name_change":
        old, new = 1, 1
    elif kind == "stock_dividend":
        old = 1
        new = row.get("rate")
        if new is None:
            new = 1 + row["additional_rate"]
        if "additional_rate" in row and new != 1 + row["additional_rate"]:
            raise ValueError("Contradictory dividend rates")
    elif kind in ("forward_split", "reverse_split"):
        old, new = row["old_rate"], row["new_rate"]
        if (kind == "forward_split" and new <= old) or (kind == "reverse_split" and new >= old):
            raise ValueError("Invalid split direction")
    else:
        old, new = row[old_key + "rate"], row[new_key + "rate"]
    if not row["id"]:
        raise ValueError("Missing action ID")
    return {"id": "alpaca:" + row["id"], "source": "https://" + HOST + PATH,
            "kind": TYPES[kind], "isin": original, "target": target,
            "old": str(old), "new": str(new), "effective": row[effective],
            "zone": "America/New_York"}


def request(params, headers):
    for delay in (1, 3, 10, None):
        conn = HTTPSConnection(HOST, timeout=30)
        try:
            conn.request("GET", PATH + "?" + urlencode(params), headers=headers)
            response = conn.getresponse()
            if response.status == 200:
                data = response.read(16 * 1024 * 1024 + 1)
                if len(data) > 16 * 1024 * 1024:
                    raise ValueError("Oversize page")
                return json.loads(data, parse_float=Decimal)
            if delay is None or response.status not in (429, 502, 503, 504):
                raise ValueError("Feed unavailable")
        finally:
            conn.close()
        time.sleep(delay)


def snapshot(headers, start, end):
    params = {"types": ",".join(TYPES), "region": "us", "data_quality": "complete",
              "start": start.isoformat(), "end": end.isoformat(), "limit": 1000}
    seen, events = set(), {}
    while True:
        page = request(params, headers)
        groups = page["corporate_actions"]
        if not isinstance(groups, dict):
            raise ValueError("Missing groups")
        for group, rows in groups.items():
            if not rows:
                continue
            if not group.endswith("s") or group[:-1] not in TYPES:
                raise ValueError("Unexpected group")
            for raw in rows:
                event = normalize(group[:-1], raw)
                if events.setdefault(event["id"], event) != event:
                    raise ValueError("Conflicting revisions")
        token = page.get("next_page_token")
        if not token:
            break
        if not isinstance(token, str) or token in seen or len(seen) >= 1000:
            raise ValueError("Invalid pagination")
        seen.add(token)
        params["page_token"] = token
    if not events:
        raise ValueError("Empty feed")
    rows = sorted(events.values(), key=lambda row: row["id"])
    actions.Catalog(rows)
    return {"version": 1, "events": rows, "start": start.isoformat(),
            "end": end.isoformat(), "fetched": datetime.now(timezone.utc).isoformat()}


def install(data, path):
    """Keep immutable versions. Replace the active file only after validation."""
    raw = json.dumps(data, sort_keys=True, separators=(",", ":")).encode()
    path.parent.mkdir(parents=True, exist_ok=True)
    revision = path.with_name(path.name + "." + hashlib.sha256(raw).hexdigest())
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as tmp:
        tmp.write(raw)
    candidate = Path(tmp.name)
    try:
        actions.Catalog.load(candidate)
        if not revision.exists():
            os.link(candidate, revision)
        os.replace(candidate, path)
    finally:
        candidate.unlink(missing_ok=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("path", type=Path)
    parser.add_argument("--start", type=date.fromisoformat, default=date(2013, 1, 1))
    parser.add_argument("--optional", action="store_true")
    args = parser.parse_args()
    key, secret = os.getenv("APCA_API_KEY_ID"), os.getenv("APCA_API_SECRET_KEY")
    if args.optional and not key and not secret:
        print("Using bundled actions only")
        return
    if not key or not secret:
        raise SystemExit("Missing market data credentials")
    headers = {"APCA-API-KEY-ID": key, "APCA-API-SECRET-KEY": secret}
    try:
        install(snapshot(headers, args.start, datetime.now(timezone.utc).date()), args.path)
    except Exception:
        raise SystemExit("Action refresh failed. Previous snapshot unchanged.") from None
    if args.optional:
        with open(os.environ["GITHUB_ENV"], "a") as out:
            print("ALPHOLIO_ACTIONS=" + str(args.path.resolve()), file=out)
    print("US action snapshot validated")


if __name__ == "__main__":
    main()
