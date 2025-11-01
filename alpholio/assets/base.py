from abc import ABC, abstractmethod


class Asset(ABC):
    """Abstract base class for all asset types."""

    def __init__(self, symbol, name):
        self.symbol = symbol
        self.name = name

    @abstractmethod
    def get_value(self):
        """Get the current market value of the asset."""
        pass
