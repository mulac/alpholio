import sqlite3
from datetime import datetime
from decimal import Decimal
from alpholio.core.models import Trade, Cashflow
from alpholio.core.types import Currency


class Database:
    def __init__(self, db_path):
        self.db_path = db_path
        self.conn = None

    def connect(self):
        self.conn = sqlite3.connect(self.db_path)

    def close(self):
        if self.conn:
            self.conn.close()

    def create_tables(self):
        cursor = self.conn.cursor()
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS trades (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                symbol TEXT NOT NULL,
                quantity TEXT NOT NULL,
                price TEXT NOT NULL,
                timestamp TEXT NOT NULL,
                currency TEXT NOT NULL,
                custodian TEXT NOT NULL
            )
        """)
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS cashflows (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                amount TEXT NOT NULL,
                timestamp TEXT NOT NULL,
                currency TEXT NOT NULL,
                custodian TEXT NOT NULL
            )
        """)
        self.conn.commit()

    def insert_trade(self, trade: Trade):
        cursor = self.conn.cursor()
        cursor.execute(
            """
            INSERT INTO trades (symbol, quantity, price, timestamp, currency, custodian)
            VALUES (?, ?, ?, ?, ?, ?)
        """,
            (
                trade.symbol,
                str(trade.quantity),
                str(trade.price),
                trade.timestamp.isoformat(sep=" "),
                trade.currency.code,
                trade.custodian,
            ),
        )
        self.conn.commit()

    def insert_cashflow(self, cashflow: Cashflow):
        cursor = self.conn.cursor()
        cursor.execute(
            """
            INSERT INTO cashflows (amount, timestamp, currency, custodian)
            VALUES (?, ?, ?, ?)
        """,
            (
                str(cashflow.amount),
                cashflow.timestamp.isoformat(sep=" "),
                cashflow.currency.code,
                cashflow.custodian,
            ),
        )
        self.conn.commit()

    def get_trades(self) -> list[Trade]:
        cursor = self.conn.cursor()
        cursor.execute(
            "SELECT symbol, quantity, price, currency, timestamp, custodian FROM trades"
        )
        trades = cursor.fetchall()
        return [
            Trade(
                symbol=symbol,
                quantity=Decimal(quantity),
                price=Decimal(price),
                currency=Currency[currency],
                timestamp=datetime.fromisoformat(timestamp),
                custodian=custodian,
            )
            for symbol, quantity, price, currency, timestamp, custodian in trades
        ]

    def get_cashflows(self) -> list[Cashflow]:
        cursor = self.conn.cursor()
        cursor.execute("SELECT amount, currency, timestamp, custodian FROM cashflows")
        trades = cursor.fetchall()
        return [
            Cashflow(
                amount=Decimal(amount),
                currency=Currency[currency],
                timestamp=datetime.fromisoformat(timestamp),
                custodian=custodian,
            )
            for amount, currency, timestamp, custodian in trades
        ]
