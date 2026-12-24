"""Read-only smoke check with output suitable for public CI logs."""

import os
from contextlib import closing
from decimal import Decimal

import httpx

from alpholio.custodians.trading212 import Trading212
from alpholio.database import connect
from alpholio.portfolio.management import differences, sync


def explain(snapshot, gaps):
    """Bound possible rounding of each component and its reported sum."""
    messages = []
    for field, label in (("total", "account total"), ("investments", "position sum")):
        if field not in gaps:
            continue
        reason = "mismatch"
        if snapshot.currency in {"GBP", "USD", "EUR"}:
            # Three cash components + investments + total, or positions + sum.
            terms = 5 if field == "total" else len(snapshot.positions) + 1
            bound = Decimal("0.005") * terms
            reason = ("within possible rounding" if abs(gaps[field]) <= bound
                      else "exceeds rounding bound")
        messages.append(f"{label} ({reason})")
    return ", ".join(messages)


def verify(account, key, secret):
    if account not in ("isa", "invest") or not key or not secret:
        raise SystemExit("Missing account or credentials")
    try:
        provider = Trading212(account, key, secret)
        with closing(connect(":memory:")) as db:
            snapshot = sync(db, provider).snapshot
            gaps = differences(snapshot)
    except httpx.HTTPStatusError as error:
        raise SystemExit(f"Broker returned HTTP {error.response.status_code}") from None
    except httpx.RequestError:
        raise SystemExit("Broker connection failed") from None
    except Exception:
        raise SystemExit("Response validation or ingestion failed") from None
    if gaps:
        raise SystemExit("Reconciliation failed for " + explain(snapshot, gaps))
    print("Summary, positions, ingestion and reconciliation passed")


if __name__ == "__main__":
    verify(os.getenv("ACCOUNT", "").lower(), os.getenv("KEY"), os.getenv("SECRET"))
