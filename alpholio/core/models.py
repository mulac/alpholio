from pydantic import BaseModel
from datetime import datetime
from decimal import Decimal

from alpholio.core.types import Currency


class Trade(BaseModel):
    symbol: str
    quantity: Decimal
    price: Decimal
    currency: Currency
    timestamp: datetime
    custodian: str


class Cashflow(BaseModel):
    amount: Decimal
    currency: Currency
    timestamp: datetime
    custodian: str
