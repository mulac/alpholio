import unittest
from unittest.mock import patch
from decimal import Decimal as D

from trusted.history import Ledger, pages, audit

STAMP = "2024-01-12T15:00:00Z"


def execution(i, side, units, value, kind="TRADE"):
    return {"order": {"id": 1, "side": side, "ticker": "A", "filledQuantity": 999},
            "fill": {"id": i, "type": kind, "filledAt": STAMP, "quantity": D(units),
                     "walletImpact": {"currency": "GBP", "netValue": D(value)}}}


def summary(cash):
    return {"currency": "GBP", "cash": {"availableToTrade": cash,
            "reservedForOrders": 0, "inPies": 0}}


def positions(units):
    return [{"instrument": {"ticker": "A"}, "quantity": D(units)}]


class History(unittest.TestCase):
    def test_partial_fills_overlap_and_cash(self):
        book = Ledger("GBP")
        for fill in (execution(1, "BUY", "0.25", -3), execution(2, "BUY", "0.75", 7),
                     execution(2, "BUY", "0.75", 7), execution(3, "SELL", "-0.5", 6)):
            book.add("orders", fill)
        book.add("transactions", dict(reference="d", currency="GBP", amount=20,
                                      type="DEPOSIT", dateTime=STAMP))
        book.add("dividends", dict(reference="d", currency="GBP", amount=1,
                                   ticker="A", paidOn=STAMP))
        self.assertEqual(book.reconcile(summary(17), positions(".5")), ("EXACT", "EXACT"))
        self.assertEqual(book.reconcile(summary(16), []), ("GAP", "GAP"))
        self.assertEqual(sum(book.external.values()), 20)
        self.assertEqual(sum(book.sleeves["A"].values()), 3)
        with self.assertRaises(ValueError):
            book.add("orders", execution(1, "BUY", 8, 4))

    def test_distributions_and_closed_positions(self):
        book = Ledger("GBP")
        book.add("orders", execution(1, "BUY", 1, 10))
        book.add("orders", execution(2, "BUY", 2, 0, "STOCK_SPLIT"))
        self.assertEqual(book.reconcile(summary(0), positions(3))[0], "EXACT_WITH_EVENTS")
        self.assertEqual(book.reconcile(summary(0), positions(1))[0], "TRADES_ONLY_MATCH")
        book.add("orders", execution(3, "SELL", 3, 11))
        self.assertEqual(book.reconcile(summary(1), []), ("EXACT_WITH_EVENTS", "EXACT"))

    @patch("trusted.history.collect.HTTPSConnection")
    @patch("trusted.history.collect.read")
    def test_cursor(self, read, client):
        read.side_effect = ['{"items":[1],"nextPagePath":"/api/v0/equity/history/orders?cursor=4"}',
                            '{"items":[2],"nextPagePath":null}']
        self.assertEqual(list(pages("orders", "fake")), [1, 2])
        self.assertEqual(read.call_args.args[1], "history/orders?cursor=4")
        read.side_effect = ['{"items":[],"nextPagePath":"https://example.com/x"}']
        with self.assertRaises(ValueError):
            list(pages("orders", "fake"))

    @patch.dict("os.environ", KEY="fake", SECRET="fake")
    @patch("trusted.history.download", side_effect=ValueError("private"))
    def test_redaction(self, download):
        self.assertEqual(audit(), "INCOMPLETE")
