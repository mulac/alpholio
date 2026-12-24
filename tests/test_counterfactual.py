import unittest
from datetime import date
from decimal import Decimal as D

from alpholio.counterfactual import compare
from trusted.export_flows import export
from trusted.history import Ledger


A, B, C = (date(2025, 1, i) for i in (3, 6, 7))
PRICES = {A: D(10), B: D(20), C: D(30)}


class Scenarios(unittest.TestCase):
    def test_whole_account(self):
        result = compare({A: D(100), B: D(100), C: D(-30)}, PRICES, C, D(400))
        self.assertEqual(result.alternative, 420)
        self.assertEqual(result.difference, 20)
        self.assertEqual(result.contributed_net, 170)

    def test_keep_other_assets(self):
        result = compare({A: D(100), B: D(-40)}, PRICES, C, D(1000), D(200))
        self.assertEqual(result.alternative, 1040)

    def test_weekend_and_cost(self):
        result = compare({date(2025, 1, 4): D(101)}, PRICES, C, D(90), cost_bps=100)
        self.assertEqual(result.alternative, D(150))

    def test_fail_closed(self):
        for flows in ({A: D(10), B: D(-50)}, {date(2020, 1, 1): D(10)}, {B: D(-10)}):
            with self.assertRaises(ValueError):
                compare(flows, PRICES, C, D(100))

    def test_export(self):
        book = Ledger("GBP")
        book.add("transactions", {"reference": "r", "type": "DEPOSIT", "currency": "GBP",
                                  "dateTime": "2025-01-03T10:00:00Z", "amount": 100})
        summary = {"currency": "GBP", "totalValue": 100,
                   "cash": {"availableToTrade": 100, "inPies": 0, "reservedForOrders": 0}}
        self.assertEqual(export(book, summary, [], "EXACT_EXACT", None, C)["flows"],
                         {"2025-01-03": "100"})
        with self.assertRaises(ValueError):
            export(book, summary, [], "EXACT_SMALL", None, C)
