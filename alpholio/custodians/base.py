from abc import ABC, abstractmethod
from typing import List
from alpholio.core.models import Trade, Cashflow


class CustodianConnector(ABC):
    """Abstract base class for all custodian connectors."""

    def __init__(self, name: str):
        self.account_name = name

    @abstractmethod
    def get_trades(self) -> List[Trade]:
        """Retrieve a list of trades from the custodian."""
        pass

    @abstractmethod
    def get_cashflows(self) -> List[Cashflow]:
        """Retrieve a list of cashflows from the custodian."""
        pass
