import logging
from dataclasses import dataclass
from decimal import Decimal
from alpholio.core.types import Currency
from alpholio.database import Database
from alpholio.custodians.base import CustodianConnector
from alpholio.portfolio import stock
from alpholio.config import settings


@dataclass
class Holding:
    symbol: str
    quantity: float
    net_price: float


class Portfolio:
    """Manages a collection of assets from various custodians."""

    def __init__(self):
        self.custodians: list[CustodianConnector] = []
        self.db = Database(settings.DB)
        self.db.connect()
        self.db.create_tables()
        self.holdings: dict[str, Holding] = {}
        self.cash: dict[Currency, Decimal] = {}

    def __del__(self):
        self.db.close()

    def add_custodian(self, custodian: CustodianConnector):
        self.custodians.append(custodian)

    def _sync_trades(self, custodian: CustodianConnector):
        trades = custodian.get_trades()
        logging.info(f"Got {len(trades)} trades from {custodian.account_name}")
        for trade in trades:
            trade = stock.apply_split(trade)
            # TODO: check if the trade already exists
            self.db.insert_trade(trade)

    def _sync_cashflows(self, custodian: CustodianConnector):
        cashflows = custodian.get_cashflows()
        logging.info(f"Got {len(cashflows)} cashflows from {custodian.account_name}")
        for cashflow in cashflows:
            # TODO: check if the cashflow already exists
            self.db.insert_cashflow(cashflow)

    def sync_data(self):
        """Fetch data from all configured custodians and store them."""
        logging.info("Syncing data...")
        for custodian in self.custodians:
            self._sync_trades(custodian)
            self._sync_cashflows(custodian)
        logging.info("Sync complete.")

    def _calculate_holdings(self):
        """Calculate current holdings from the trades in the database."""
        logging.info("Calculating holdings...")
        for trade in self.db.get_trades():
            if trade.symbol not in self.holdings:
                self.holdings[trade.symbol] = Holding(
                    symbol=trade.symbol, quantity=trade.quantity, net_price=trade.price
                )
                continue

            holding = self.holdings[trade.symbol]
            holding.quantity += trade.quantity
            holding.net_price += trade.price
        logging.info("Holdings calculation complete.")

    def _calculate_cash(self):
        """Calculate current cash from the cashflows in the database."""
        logging.info("Calculating cash...")
        for cashflow in self.db.get_cashflows():
            if cashflow.currency not in self.cash:
                self.cash[cashflow.currency] = cashflow.amount
                continue

            self.cash[cashflow.currency] += cashflow.amount
        logging.info("Cash calculation complete.")

    def process(self):
        self._calculate_holdings()
        self._calculate_cash()

    def display(self):
        """Display the current state of the portfolio."""
        print("\n--- Portfolio Holdings ---")
        if not self.holdings:
            print("No holdings to display.")
            return

        for symbol, holding in self.holdings.items():
            if holding.quantity != 0:
                print(
                    f"- {symbol}: {holding.quantity} shares @ avg cost of £{holding.net_price / holding.quantity:.2f}"
                )
        print("--------------------------")
        print("\n--- Cash Positions ---")
        for currency, amount in self.cash.items():
            if amount != 0:
                print(f"- {currency.code}: {amount:.2f}")
        print("----------------------")
