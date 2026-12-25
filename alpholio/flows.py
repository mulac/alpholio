"""Canonical cash-flow typing and GBP conversion for the unified ledger."""

from decimal import Decimal, InvalidOperation

BASE = "GBP"

FLOW_TYPES = (
    "deposit", "withdrawal", "dividend", "interest", "fee",
    "buy", "sell", "transfer", "spending", "fx", "corporate_action", "other",
)

EXTERNAL = frozenset({"deposit", "withdrawal", "transfer"})
INCOME = frozenset({"dividend", "interest"})
COSTS = frozenset({"fee"})


def _decimal(value):
    if value is None or value == "":
        return None
    if isinstance(value, Decimal):
        return value
    try:
        return Decimal(str(value))
    except (InvalidOperation, ValueError):
        return None


def classify(provider, kind, amount=None, category=None, description=None):
    """Map a provider-native event kind onto a stable cash-flow type."""
    kind = kind or ""
    amount = _decimal(amount) or Decimal(0)
    category = (category or "").lower()
    text = f"{kind} {category} {description or ''}".lower()

    if kind in FLOW_TYPES:
        return kind
    if kind in {"buy", "sell", "fx"}:
        return kind
    if kind.startswith("corporate_action"):
        return "corporate_action"
    if kind.startswith("transfer"):
        return "transfer"
    if kind == "pot_transfer":
        return "transfer"
    if kind == "bank_transaction":
        if category in {"transfers", "savings", "savings_goals"} or "transfer" in text:
            return "transfer"
        return "deposit" if amount > 0 else "spending"

    native = kind.split(":", 1)[-1] if kind.startswith("cash:") else kind
    token = native.lower().replace("_", " ").replace("/", " ")

    if any(word in token for word in ("deposit", "withdraw")):
        if "withdraw" in token and "deposit" not in token:
            return "withdrawal"
        if "deposit" in token and "withdraw" not in token:
            return "deposit"
        return "deposit" if amount > 0 else "withdrawal"
    if "dividend" in token or "payment in lieu" in token:
        return "dividend"
    if "interest" in token:
        return "interest"
    if any(word in token for word in ("fee", "commission", "withholding", "tax")):
        return "fee"
    if "transfer" in token:
        return "transfer"
    if provider == "trading212":
        mapping = {
            "DEPOSIT": "deposit", "WITHDRAW": "withdrawal", "FEE": "fee",
            "TRANSFER": "transfer", "INTEREST_ON_FREE_CASH": "interest",
            "LENDING_INTEREST": "interest",
        }
        if native in mapping:
            return mapping[native]
    return "other"


def fx_rate(currency, fx_to_base, *, base=BASE):
    if currency == base:
        return Decimal(1)
    rate = _decimal(fx_to_base)
    if rate is None or rate <= 0:
        return None
    return rate


def to_base(amount, currency, fx_to_base, *, base=BASE):
    amount = _decimal(amount)
    rate = fx_rate(currency, fx_to_base, base=base)
    if amount is None or rate is None:
        return None
    return amount * rate


def signed_external(flow_type, amount_base):
    """Positive amounts increase invested capital; withdrawals reduce it."""
    if amount_base is None:
        return None
    if flow_type == "deposit":
        return abs(amount_base)
    if flow_type == "withdrawal":
        return -abs(amount_base)
    if flow_type == "transfer":
        return amount_base
    return Decimal(0)
