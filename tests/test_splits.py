from datetime import date
from decimal import Decimal as D
import unittest

from trusted.export_flows import export
from trusted.history import Ledger
from trusted.share_replay import capture

ISIN = "US88160R1014"


def trade(i, date_str, quantity, amount, security=ISIN, kind="TRADE"):
    return {
        "order": {"id": i, "side": "BUY" if D(quantity) > 0 else "SELL",
                  "instrument": {"ticker": "SAMPLE", "isin": security}},
        "fill": {"id": i, "quantity": D(quantity), "type": kind,
                 "filledAt": date_str + "T15:00:00Z",
                 "walletImpact": {"netValue": amount, "currency": "GBP"}},
    }


def held(quantity, security=ISIN):
    return [{"instrument": {"ticker": "SAMPLE", "isin": security},
             "quantity": D(quantity), "walletImpact": {"currentValue": 100}}]


class SplitTests(unittest.TestCase):
    def setUp(self):
        self.orders = [
            trade(1, "2020-08-28", "1.25", 10),
            trade(2, "2020-08-31", "-0.25", 2),
            trade(3, "2022-08-24", "1", 4),
            trade(4, "2022-08-25", "-1", 3),
        ]
        self.book = Ledger("GBP")
        self.book.add("transactions", dict(type="DEPOSIT", reference="d", amount=20,
                                           currency="GBP", dateTime="2020-01-01T10:00:00Z"))
        self.summary = {"currency": "GBP", "totalValue": 111,
                        "cash": {"availableToTrade": 11, "reservedForOrders": 0, "inPies": 0}}

    def test_two_splits_keep_cash_and_native_fills(self):
        for row in reversed(self.orders * 2):
            self.book.add("orders", row)
        self.assertEqual(self.book.units["SAMPLE"], 1)
        self.assertEqual(self.book.reconcile(self.summary, held(20)), ("EXACT_WITH_EVENTS", "EXACT"))
        self.assertEqual([a.ratio for a in self.book.resolution.applied], [5, 3])
        self.assertEqual(self.book.reconcile(self.summary, held(1)), ("EXACT", "EXACT"))
        self.assertEqual(self.book.reconcile(self.summary, held("20.000001")), ("GAP", "EXACT"))
        data = export(self.book, self.summary, held(20), "EXACT_EXACT", "SAMPLE", date.today())
        self.assertEqual(sum(map(D, data["flows"].values())), 9)
        self.assertEqual(capture(self.orders, held(20))["fills"], [])
        self.assertEqual(len(capture(self.orders, held(21))["fills"]), 4)

    def test_closed_position(self):
        self.book.add("orders", trade(1, "2020-08-28", 1, 10))
        self.book.add("orders", trade(2, "2022-08-25", -15, 1))
        self.assertFalse(self.book.unmatched([]))

    def test_no_guessing(self):
        for security in (None, "UNKNOWN"):
            self.assertTrue(capture(self.orders, held(20, security))["fills"])
            mixed = self.orders + [trade(5, "2024-03-21", 1, 2, security=security)]
            self.assertTrue(capture(mixed, held(21))["fills"])
        # Explicit events take precedence even when a different basis could match.
        rows = self.orders + [trade(5, "2022-08-25", 3, 0, kind="STOCK_SPLIT")]
        self.assertFalse(capture(rows, held(4))["fills"])
        self.assertTrue(capture(rows, held(20))["fills"])

    def test_exchange_date(self):
        for timestamp, target in [("2022-08-25T00:01:00Z", 3), ("2022-08-25T14:00:00Z", 1)]:
            order = trade(1, "2022-08-25", 1, 1)
            order["fill"]["filledAt"] = timestamp
            book = Ledger("GBP")
            book.add("orders", order)
            self.assertFalse(book.unmatched(held(target)))
            self.assertTrue(book.unmatched(held(4)))
