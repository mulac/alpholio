import os
import tempfile
import unittest
from datetime import date, timedelta
from decimal import Decimal
from pathlib import Path
from unittest.mock import patch

from alpholio.backtest.engine import compare_strategies, run
from alpholio.backtest.metrics import cpih_real_xirr, xirr
from alpholio.backtest.prices import load_fixture
from alpholio.macro import (
    bank_rate_on,
    cash_closes,
    cpih_on,
    fallback_snapshot,
    inflate_to,
    load_macro,
    parse_boe_csv,
    parse_ons_csv,
    refresh_macro,
)
from alpholio.macro_fallback import BANK_RATE_AS_OF, CPIH_AS_OF, CPIH_INDEX
from alpholio.market.yahoo import parse_yahoo_chart
from alpholio.mcp import call_tool
from alpholio.sample import build_sample_db
from alpholio.config import Settings


ONS_L522 = '''"Title","CPIH INDEX 00: ALL ITEMS 2015=100"
"CDID","L522"
"2018 JAN","104.5"
"2018 Q1","104.8"
"2026 NOV","144.4"
'''

BOE_CSV = """DATE,IUDBEDR
02 Jan 2018,0.5
03 Jan 2018,0.5
02 Aug 2018,0.75
"""


class MacroFallbackTests(unittest.TestCase):
    def test_bundled_cpih_covers_january_2018_through_november_2026(self):
        self.assertEqual(CPIH_AS_OF, "2026-11")
        self.assertEqual(CPIH_INDEX["2018-01"], "104.5")
        self.assertEqual(CPIH_INDEX["2026-11"], "144.4")
        self.assertEqual(len(CPIH_INDEX), 107)
        snapshot = fallback_snapshot()
        self.assertEqual(cpih_on(snapshot, date(2026, 12, 26)), Decimal("144.4"))
        self.assertEqual(snapshot["inflation_as_of"], "2026-11")
        self.assertEqual(BANK_RATE_AS_OF, "2026-12-23")
        self.assertEqual(bank_rate_on(snapshot, date(2026, 12, 26)), Decimal("4"))
        self.assertEqual(bank_rate_on(snapshot, date(2020, 3, 19)), Decimal("0.1"))

    def test_cpih_never_extrapolates_beyond_the_last_published_month(self):
        snapshot = fallback_snapshot()
        november = cpih_on(snapshot, date(2026, 11, 15))
        later = cpih_on(snapshot, date(2027, 3, 1))
        self.assertEqual(november, later)
        self.assertEqual(later, Decimal("144.4"))

    def test_offline_load_uses_bundled_fallback_without_network(self):
        with patch.dict(os.environ, {"ALPHOLIO_OFFLINE": "1", "CI": "1"}):
            snapshot = load_macro(live=True)
            failed = refresh_macro()
        self.assertEqual(snapshot["source"], "fallback")
        self.assertEqual(snapshot["inflation_as_of"], "2026-11")
        self.assertFalse(failed["ok"])
        self.assertIn("disabled", failed["error"].lower())
        self.assertEqual(failed["inflation_as_of"], "2026-11")


class MacroParseTests(unittest.TestCase):
    def test_ons_and_boe_csv_parsers_keep_official_observations(self):
        monthly = parse_ons_csv(ONS_L522, series="L522")
        self.assertEqual(monthly["2018-01"], Decimal("104.5"))
        self.assertEqual(monthly["2026-11"], Decimal("144.4"))
        self.assertNotIn("2018-Q1", monthly)
        rates = parse_boe_csv(BOE_CSV)
        self.assertEqual(rates[date(2018, 1, 2)], Decimal("0.5"))
        self.assertEqual(rates[date(2018, 8, 2)], Decimal("0.75"))


class RealReturnMathTests(unittest.TestCase):
    def test_cpih_restatement_and_real_xirr(self):
        snapshot = fallback_snapshot()
        start = date(2024, 1, 2)
        end = date(2026, 1, 2)
        nominal_terminal = Decimal("110")
        real_today = inflate_to(nominal_terminal, end, end, snapshot)
        self.assertEqual(real_today, nominal_terminal)
        contributions_today = inflate_to(Decimal("100"), start, end, snapshot)
        self.assertGreater(contributions_today, Decimal("100"))
        real_profit = real_today - contributions_today
        self.assertLess(real_profit, Decimal("10"))
        flows = [(start, Decimal("-100")), (end, Decimal("110"))]
        nominal = xirr(flows)
        real = cpih_real_xirr(flows, snapshot)
        self.assertIsNotNone(nominal)
        self.assertIsNotNone(real)
        self.assertLess(real, nominal)

    def test_backtest_returns_real_fields_alongside_nominal(self):
        db = build_sample_db()
        self.addCleanup(db.close)
        prices = load_fixture()
        result = run(db, prices, weights={"VWRL": Decimal(1)}, as_of=date(2026, 1, 2)).as_dict()
        metrics = result["strategy"]["metrics"]
        self.assertIn("terminal_value", metrics)
        self.assertIn("real_terminal_value", metrics)
        self.assertIn("real_net_contributions", metrics)
        self.assertIn("real_profit", metrics)
        self.assertIn("real_xirr", metrics)
        self.assertEqual(result["inflation_as_of"], "2026-11")
        self.assertGreater(Decimal(metrics["real_net_contributions"]), Decimal(metrics["net_contributions"]))
        self.assertLess(Decimal(metrics["real_xirr"]), Decimal(metrics["xirr"]))
        compared = compare_strategies(db, prices, as_of=date(2026, 1, 2), real=True)
        book = compared["strategies"][0]["metrics"]
        self.assertIn("real_terminal_value", book)
        self.assertIn("real_net_contributions", book)
        self.assertEqual(compared["inflation_as_of"], "2026-11")
        self.assertEqual(len(compared["strategies"]), 5)


class BankRateCashTests(unittest.TestCase):
    def test_cash_compounds_bank_rate_over_calendar_days(self):
        snapshot = fallback_snapshot()
        start = date(2024, 1, 2)
        end = date(2025, 1, 2)
        closes = cash_closes([start, end], snapshot)
        self.assertEqual(closes[start], Decimal(1))
        from decimal import localcontext
        expected = Decimal(1)
        cursor = start
        with localcontext() as ctx:
            ctx.prec = 48
            while cursor < end:
                rate = bank_rate_on(snapshot, cursor) / Decimal(100)
                expected *= 1 + rate / Decimal(365)
                cursor += timedelta(days=1)
        self.assertEqual(closes[end], expected)
        self.assertGreater(closes[end], Decimal("1.04"))

    def test_fixture_cash_is_boe_compounded_rather_than_idle(self):
        prices = load_fixture(("CASH", "VWRL"))
        first = min(prices["CASH"]["closes"])
        last = max(prices["CASH"]["closes"])
        self.assertEqual(prices["CASH"]["closes"][first], Decimal(1))
        self.assertGreater(prices["CASH"]["closes"][last], Decimal(1))
        self.assertEqual(prices["CASH"]["kind"], "cash")


class GbpNormalisationTests(unittest.TestCase):
    def _chart(self, symbol, currency, close, adj=None):
        stamp = 1704182400  # 2024-01-02 08:00 UTC
        indicators = {"quote": [{"close": [close]}]}
        if adj is not None:
            indicators["adjclose"] = [{"adjclose": [adj]}]
        return parse_yahoo_chart({
            "chart": {"result": [{
                "meta": {"currency": currency, "symbol": symbol},
                "timestamp": [stamp],
                "indicators": indicators,
            }], "error": None},
        }, symbol=symbol.split(".")[0])

    def test_pound_listings_are_not_divided(self):
        cases = {
            "VWRL.L": ("GBP", 138.03),
            "VUSA.L": ("GBP", 109.60),
            "VWRP.L": ("GBP", 143.42),
            "VUAG.L": ("GBP", 112.22),
            "IGLT.L": ("GBP", 9.635),
            "VHVG.L": ("GBP", 114.42),
            "VAGP.L": ("GBP", 21.865),
        }
        for symbol, (currency, close) in cases.items():
            series = self._chart(symbol, currency, close)
            self.assertEqual(series["closes"][date(2024, 1, 2)], Decimal(str(close)))
            self.assertEqual(series["quoted_currency"], "GBP")

    def test_pence_listings_are_divided_by_one_hundred(self):
        sgln = self._chart("SGLN.L", "GBp", 5519)
        csh2 = self._chart("CSH2.L", "GBp", 506.8)
        self.assertEqual(sgln["closes"][date(2024, 1, 2)], Decimal("55.19"))
        self.assertEqual(csh2["closes"][date(2024, 1, 2)], Decimal("5.068"))
        gbx = self._chart("SGLN.L", "GBX", 5519)
        self.assertEqual(gbx["closes"][date(2024, 1, 2)], Decimal("55.19"))

    def test_undivided_pence_and_overdivided_pounds_are_caught(self):
        corrected = self._chart("SGLN.L", "GBP", 5519)
        self.assertEqual(corrected["closes"][date(2024, 1, 2)], Decimal("55.19"))
        with self.assertRaises(Exception):
            self._chart("VWRL.L", "GBp", 1.3803)

    def test_hundred_x_day_to_day_jump_is_rejected(self):
        stamps = [1704182400, 1704268800]
        with self.assertRaises(Exception):
            parse_yahoo_chart({
                "chart": {"result": [{
                    "meta": {"currency": "GBP", "symbol": "VWRL.L"},
                    "timestamp": stamps,
                    "indicators": {"quote": [{"close": [138.03, 13803]}]},
                }], "error": None},
            }, symbol="VWRL")


class McpRealReturnParityTests(unittest.TestCase):
    def test_compare_strategies_real_fields_match_http_engine(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        settings = Settings(db=Path(folder.name) / "alpholio.sqlite",
                            monzo_token_file=Path(folder.name) / "monzo.json")
        db = build_sample_db()
        self.addCleanup(db.close)
        prices = load_fixture()
        engine = compare_strategies(db, prices, as_of=date(2026, 1, 2), real=True)
        payload = call_tool(
            settings, "compare_strategies",
            {"sample": True, "as_of": "2026-01-02", "real": True},
            lambda symbols: (load_fixture(symbols), "fixture"),
        )
        self.assertEqual(payload["inflation_as_of"], engine["inflation_as_of"])
        self.assertEqual(len(payload["strategies"]), 5)
        for left, right in zip(payload["strategies"], engine["strategies"]):
            self.assertEqual(left["metrics"]["real_xirr"], right["metrics"]["real_xirr"])
            self.assertEqual(left["metrics"]["real_terminal_value"], right["metrics"]["real_terminal_value"])
            self.assertEqual(left["metrics"]["real_net_contributions"],
                             right["metrics"]["real_net_contributions"])
            self.assertEqual(left["metrics"]["xirr"], right["metrics"]["xirr"])
        summary = payload["summary"][0]
        self.assertIn("real_xirr", summary)
        self.assertIn("real_profit", summary)
