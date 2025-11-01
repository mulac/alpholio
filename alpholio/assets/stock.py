from .base import Asset


class Stock(Asset):
    """Represents a stock asset."""

    def __init__(self, symbol, name, quantity):
        super().__init__(symbol, name)
        self.quantity = quantity

    def get_value(self):
        # In a real implementation, this would fetch the current price
        # from a data source and multiply by the quantity.
        print(f"Fetching value for {self.name}...")
        return 0.0  # Placeholder
