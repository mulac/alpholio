from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from types import MappingProxyType
from typing import ClassVar, Mapping


@dataclass(frozen=True, slots=True)
class Currency:
    code: str
    exponent: int
    name: str | None = None

    _REGISTRY: ClassVar[dict[str, "Currency"]] = {}

    def __post_init__(self):
        c = self.code
        if not (len(c) == 3 and c.isascii() and c.isalpha() and c.isupper()):
            raise ValueError(f"Invalid currency code: {c!r}")
        if not (0 <= self.exponent <= 6):
            raise ValueError(f"Invalid exponent for {c}: {self.exponent}")

        object.__setattr__(self, "code", c)

        existing = type(self)._REGISTRY.setdefault(c, self)
        if existing is not self and existing != self:
            raise ValueError(
                f"Currency {c} already registered with different attributes."
            )

    @property
    def quantum(self) -> Decimal:
        return Decimal(1).scaleb(-self.exponent)

    @classmethod
    def __class_getitem__(cls, code: str) -> "Currency":
        try:
            return cls._REGISTRY[code.upper()]
        except KeyError as e:
            raise ValueError(f"Unknown currency: {code!r}") from e

    @classmethod
    def known(cls) -> Mapping[str, Currency]:
        return MappingProxyType(cls._REGISTRY)


USD = Currency("USD", exponent=2, name="US Dollar")
EUR = Currency("EUR", exponent=2, name="Euro")
GBP = Currency("GBP", exponent=2, name="Pound Sterling")


@dataclass(frozen=True)
class StockSplit:
    symbol: str
    date: date
    ratio: float
