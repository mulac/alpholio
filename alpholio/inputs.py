"""Parse finite numbers, booleans, ISO dates and positive limits."""

import math
from datetime import date
from decimal import Decimal, InvalidOperation

TRUE_VALUES = frozenset({"1", "true", "yes"})
FALSE_VALUES = frozenset({"0", "false", "no"})


def parse_finite_decimal(value, *, name="value"):
    """Return a finite Decimal that also fits in an IEEE float."""
    if isinstance(value, bool) or value is None:
        raise ValueError(f"{name} must be a finite number")
    try:
        if isinstance(value, Decimal):
            amount = value
        elif isinstance(value, int):
            amount = Decimal(value)
        elif isinstance(value, float):
            if not math.isfinite(value):
                raise ValueError(f"{name} must be a finite number")
            amount = Decimal(str(value))
        else:
            text = str(value).strip()
            if not text:
                raise ValueError(f"{name} must be a finite number")
            amount = Decimal(text)
    except (InvalidOperation, ValueError, TypeError, ArithmeticError):
        raise ValueError(f"{name} must be a finite number") from None
    if not amount.is_finite():
        raise ValueError(f"{name} must be a finite number")
    try:
        converted = float(amount)
    except (OverflowError, ValueError):
        raise ValueError(f"{name} must be a finite number") from None
    if not math.isfinite(converted):
        raise ValueError(f"{name} must be a finite number")
    return amount


def parse_bool(value, *, name="value", default=False):
    """Accept JSON booleans and true/false/1/0/yes/no, case-insensitively."""
    if value is None or value == "":
        return default
    if isinstance(value, bool):
        return value
    if isinstance(value, int) and value in (0, 1):
        return bool(value)
    text = str(value).strip().lower()
    if text in TRUE_VALUES:
        return True
    if text in FALSE_VALUES:
        return False
    raise ValueError(f"{name} must be true or false")


def parse_iso_date(value, *, name="date"):
    if value in (None, ""):
        return None
    text = str(value).strip()
    try:
        date.fromisoformat(text)
    except ValueError:
        raise ValueError(f"{name} must be an ISO date") from None
    return text


def parse_limit(value, *, default=None, maximum=None, name="limit"):
    if value in (None, ""):
        return default
    if isinstance(value, bool):
        raise ValueError(f"{name} must be a positive integer")
    if isinstance(value, float) and (not math.isfinite(value) or not value.is_integer()):
        raise ValueError(f"{name} must be a positive integer")
    try:
        if isinstance(value, str):
            limit = int(value.strip(), 10)
        else:
            limit = int(value)
    except (TypeError, ValueError):
        raise ValueError(f"{name} must be a positive integer") from None
    if limit <= 0:
        raise ValueError(f"{name} must be a positive integer")
    if maximum is not None:
        limit = min(limit, maximum)
    return limit
