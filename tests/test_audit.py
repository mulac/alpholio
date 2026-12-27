import json
import tempfile
import threading
import unittest
from datetime import UTC, date, datetime
from decimal import Decimal
from http.client import HTTPConnection
from pathlib import Path
from unittest.mock import Mock, patch
from zoneinfo import ZoneInfo

from alpholio.backtest.engine import Strategy, compare_strategies, funding_total, simulate
from alpholio.backtest.prices import load_fixture, refresh_prices, resolve_prices
from alpholio.config import Settings
from alpholio.core.models import Batch, Event, Position, Snapshot
from alpholio.database import connect
from alpholio.ledger import current_positions, funding_breakdown, overview
from alpholio.market.cache import load_sqlite_prices, save_sqlite_prices
from alpholio.market.yahoo import fetch_yahoo, parse_yahoo_chart, yahoo_symbol
from alpholio.mcp import call_tool
from alpholio.planning import contribution_pace
from alpholio.portfolio.management import sync
from alpholio.sample import build_sample_db
from alpholio.server import Status, handler_for
from alpholio.sync import prepare_storage

LONDON = ZoneInfo("Europe/London")
NOW = datetime(2024, 1, 2, 12, tzinfo=UTC)


def _prices_from_closes(symbol, closes):
    parsed = {date.fromisoformat(day): Decimal(value) for day, value in closes.items()}
    return {symbol: dict(symbol=symbol, currency="GBP", kind="total_return", closes=parsed)}


def _flow(day, amount, kind="deposit"):
    return dict(day=day, flow_type=kind, amount=Decimal(amount), provider="trading212", label="isa")


class FlowAlignmentTests(unittest.TestCase):
    def _assert_invariant(self, flows, prices, as_of=None):
        result = simulate(flows, prices, Strategy(weights={"VWRL": 1}), as_of=as_of)
        applied = Decimal(result["metrics"]["net_contributions"])
        unapplied = Decimal(result["unapplied_after_price_end_gbp"])
        total = funding_total(flows, as_of=as_of)
        self.assertEqual(applied + unapplied, total)
        self.assertEqual(
            Decimal(result["metrics"]["total_eligible_funding_gbp"]),
            total,
        )
        return result

    def test_weekend_and_gap_flows_land_on_next_price_date(self):
        prices = _prices_from_closes("VWRL", {
            "2024-01-05": "100",  # Friday
            "2024-01-08": "101",  # Monday
            "2024-01-31": "102",
        })
        flows = [
            _flow(date(2024, 1, 5), "1000"),
            _flow(date(2024, 1, 6), "250"),   # Saturday
            _flow(date(2024, 1, 7), "150"),   # Sunday
            _flow(date(2024, 1, 20), "400"),  # between monthly-style gap
        ]
        result = self._assert_invariant(flows, prices)
        self.assertEqual(Decimal(result["metrics"]["net_contributions"]), Decimal("1800"))
        self.assertEqual(result["unapplied_flow_count"], 0)
        by_date = {point["date"]: Decimal(point["contributions"]) for point in result["series"]}
        self.assertEqual(by_date["2024-01-05"], Decimal("1000"))
        self.assertEqual(by_date["2024-01-08"], Decimal("1400"))
        self.assertEqual(by_date["2024-01-31"], Decimal("1800"))

    def test_pre_start_flows_carry_to_first_price_date(self):
        prices = _prices_from_closes("VWRL", {"2024-01-08": "100", "2024-01-31": "110"})
        flows = [_flow(date(2024, 1, 6), "500"), _flow(date(2024, 1, 8), "100")]
        result = self._assert_invariant(flows, prices)
        self.assertEqual(Decimal(result["series"][0]["contributions"]), Decimal("600"))

    def test_flows_after_last_price_are_reported_not_dropped_silently(self):
        prices = _prices_from_closes("VWRL", {"2024-01-05": "100", "2024-01-08": "101"})
        flows = [_flow(date(2024, 1, 5), "1000"), _flow(date(2024, 1, 10), "250")]
        result = self._assert_invariant(flows, prices, as_of=date(2024, 1, 12))
        self.assertEqual(Decimal(result["metrics"]["net_contributions"]), Decimal("1000"))
        self.assertEqual(Decimal(result["unapplied_after_price_end_gbp"]), Decimal("250"))
        self.assertEqual(result["unapplied_flow_count"], 1)
        self.assertTrue(result["warnings"])

    def test_monthly_weekly_and_daily_grids_keep_the_invariant(self):
        grids = {
            "daily": {
                "2024-01-02": "100", "2024-01-03": "101", "2024-01-04": "102",
                "2024-01-05": "103", "2024-01-08": "104",
            },
            "weekly": {"2024-01-05": "100", "2024-01-12": "102", "2024-01-19": "101"},
            "monthly": {"2024-01-02": "100", "2024-02-01": "105", "2024-03-01": "107"},
        }
        flows = [
            _flow(date(2024, 1, 2), "1000"),
            _flow(date(2024, 1, 6), "200"),
            _flow(date(2024, 1, 13), "200"),
            _flow(date(2024, 2, 10), "200"),
            _flow(date(2024, 3, 15), "50", kind="withdrawal"),
        ]
        for closes in grids.values():
            prices = _prices_from_closes("VWRL", closes)
            last = max(date.fromisoformat(day) for day in closes)
            self._assert_invariant(flows, prices, as_of=last)


class YahooAndCacheTests(unittest.TestCase):
    def test_yahoo_symbol_maps_london_etfs(self):
        self.assertEqual(yahoo_symbol("VWRL"), "VWRL.L")
        self.assertEqual(yahoo_symbol("VUSA"), "VUSA.L")
        self.assertEqual(yahoo_symbol("CSH2"), "CSH2.L")
        self.assertEqual(yahoo_symbol("IGLT"), "IGLT.L")
        self.assertEqual(yahoo_symbol("VWRP"), "VWRP.L")
        self.assertEqual(yahoo_symbol("VUAG"), "VUAG.L")
        self.assertEqual(yahoo_symbol("VWRL.L"), "VWRL.L")

    def test_parser_keeps_gbp_and_converts_pence_only_when_quoted(self):
        stamp = int(datetime(2024, 1, 2, 8, tzinfo=UTC).timestamp())
        gbp = parse_yahoo_chart({
            "chart": {"result": [{
                "meta": {"currency": "GBP", "symbol": "VWRL.L"},
                "timestamp": [stamp],
                "indicators": {"adjclose": [{"adjclose": [123.45]}]},
            }], "error": None},
        }, symbol="VWRL")
        self.assertEqual(gbp["closes"][date(2024, 1, 2)], Decimal("123.45"))
        self.assertEqual(gbp["quoted_currency"], "GBP")

        pence = parse_yahoo_chart({
            "chart": {"result": [{
                "meta": {"currency": "GBp", "symbol": "VUSA.L"},
                "timestamp": [stamp],
                "indicators": {"adjclose": [{"adjclose": [9876]}]},
            }], "error": None},
        }, symbol="VUSA")
        self.assertEqual(pence["closes"][date(2024, 1, 2)], Decimal("98.76"))

        gbx = parse_yahoo_chart({
            "chart": {"result": [{
                "meta": {"currency": "GBX", "symbol": "VWRP.L"},
                "timestamp": [stamp],
                "indicators": {"adjclose": [{"adjclose": [10100]}],
                               "quote": [{"close": [99999]}]},
            }], "error": None},
        }, symbol="VWRP")
        self.assertEqual(gbx["closes"][date(2024, 1, 2)], Decimal("101"))

    def test_sqlite_cache_round_trip_and_refresh_errors(self):
        db = connect(":memory:")
        self.addCleanup(db.close)
        series = parse_yahoo_chart({
            "chart": {"result": [{
                "meta": {"currency": "GBP", "symbol": "VWRL.L"},
                "timestamp": [int(datetime(2024, 1, 2, 8, tzinfo=UTC).timestamp())],
                "indicators": {"adjclose": [{"adjclose": [110]}]},
            }], "error": None},
        }, symbol="VWRL")
        save_sqlite_prices(db, {"VWRL": series}, source="yahoo")
        loaded = load_sqlite_prices(db, ("VWRL", "CASH"))
        self.assertEqual(loaded["VWRL"]["closes"][date(2024, 1, 2)], Decimal("110"))
        self.assertEqual(loaded["CASH"]["closes"][date(2024, 1, 2)], Decimal("1"))
        self.assertGreaterEqual(loaded["CASH"]["closes"][date(2024, 1, 2)], Decimal("1"))
        chosen, source = resolve_prices(symbols=("VWRL", "CASH"), db=db)
        self.assertEqual(source, "cache")
        self.assertEqual(chosen["VWRL"]["closes"][date(2024, 1, 2)], Decimal("110"))

        with tempfile.TemporaryDirectory() as folder:
            cache = Path(folder) / "prices.json"
            with patch.dict("os.environ", {"ALPHOLIO_OFFLINE": "1", "CI": "1"}):
                failed = refresh_prices(cache_path=cache, db=db)
            self.assertFalse(failed["ok"])
            self.assertIn("disabled", failed["error"].lower())
            self.assertTrue(failed["tickers"])

    def test_fetch_yahoo_uses_injected_getter(self):
        stamp = int(datetime(2024, 1, 2, 8, tzinfo=UTC).timestamp())
        calls = []

        def getter(url, headers):
            calls.append((url, headers))
            return {
                "chart": {"result": [{
                    "meta": {"currency": "GBp", "symbol": "VWRL.L"},
                    "timestamp": [stamp],
                    "indicators": {"adjclose": [{"adjclose": [12345]}]},
                }], "error": None},
            }

        with patch("alpholio.market.yahoo.offline", return_value=False):
            series = fetch_yahoo(("VWRL",), start=date(2019, 1, 1), end=date(2024, 1, 3),
                                 getter=getter)
        self.assertEqual(series["VWRL"]["closes"][date(2024, 1, 2)], Decimal("123.45"))
        self.assertIn("VWRL.L", calls[0][0])
        self.assertIn("User-Agent", calls[0][1])
        self.assertIn("period1=", calls[0][0])


class AsOfAndSavingsTests(unittest.TestCase):
    def test_effective_as_of_when_prices_end_early(self):
        db = connect(":memory:")
        self.addCleanup(db.close)
        mock = Mock(provider="trading212", label="isa")
        mock.sync.return_value = Batch(account="1", raw={"data": "{}"}, events=(
            Event(external_id="tx:1", kind="deposit", occurred_at=NOW, amount="1000", currency="GBP"),
        ))
        sync(db, mock)
        prices = load_fixture(("VWRL", "CASH"))
        from alpholio.backtest.engine import run
        result = run(db, prices, weights={"VWRL": 1}, as_of=date(2026, 12, 26),
                     price_source="fixture")
        payload = result.as_dict()
        self.assertEqual(payload["requested_as_of"], "2026-12-26")
        self.assertEqual(payload["effective_as_of"], "2026-01-02")
        self.assertEqual(payload["as_of"], "2026-01-02")
        self.assertTrue(any("2026-01-02" in item for item in payload["warnings"]))

    def test_transfers_do_not_inflate_savings_rate_above_one(self):
        db = connect(":memory:")
        self.addCleanup(db.close)
        mock = Mock(provider="trading212", label="isa")
        mock.sync.return_value = Batch(account="1", raw={"data": "{}"}, events=(
            Event(external_id="d1", kind="deposit", occurred_at=NOW, amount="1000", currency="GBP"),
            Event(external_id="t1", kind="transfer", occurred_at=NOW, amount="500", currency="GBP",
                  description="External ISA transfer in"),
            Event(external_id="w1", kind="withdrawal",
                  occurred_at=datetime(2024, 6, 3, tzinfo=UTC), amount="-100", currency="GBP"),
        ))
        sync(db, mock)
        summary = overview(db)
        savings = summary["savings"]
        self.assertEqual(Decimal(savings["deposits_gbp"]), Decimal("1000"))
        self.assertEqual(Decimal(savings["transfers_gbp"]), Decimal("500"))
        self.assertEqual(Decimal(savings["net_contributions_gbp"]), Decimal("1400"))
        self.assertLessEqual(Decimal(savings["savings_rate"]), Decimal("1"))
        pace = contribution_pace(db, as_of=date(2024, 6, 30))
        self.assertEqual(Decimal(pace["deposits_gbp"]), Decimal("1000"))
        self.assertEqual(Decimal(pace["transfers_gbp"]), Decimal("500"))
        self.assertEqual(Decimal(pace["net_contributions_gbp"]), Decimal("1400"))
        totals = funding_breakdown([
            dict(amount_base="1000", flow_type="deposit", excluded=False, internal_transfer=False),
            dict(amount_base="500", flow_type="transfer", excluded=False, internal_transfer=False),
        ])
        self.assertLessEqual(Decimal(totals["savings_rate"]), Decimal("1"))


class PositionsAndActualTests(unittest.TestCase):
    def test_positions_and_compare_include_actual_portfolio(self):
        db = build_sample_db()
        self.addCleanup(db.close)
        held = current_positions(db)
        self.assertTrue(held["positions"])
        self.assertIn("ticker", held["positions"][0])
        self.assertIn("weight_pct", held["positions"][0])
        self.assertGreater(Decimal(held["total_value_gbp"]), Decimal("0"))
        prices = load_fixture()
        compared = compare_strategies(db, prices, as_of=date(2026, 1, 2), price_source="fixture")
        actual = compared["actual_portfolio"]
        self.assertEqual(actual["name"], "Actual portfolio")
        self.assertGreater(Decimal(actual["metrics"]["terminal_value"]), Decimal("0"))
        self.assertIsNotNone(actual["metrics"]["xirr"])
        self.assertEqual(len(compared["strategies"]), 5)

    def test_http_positions_and_mcp_compare_include_actual(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        settings = Settings(db=Path(folder.name) / "alpholio.sqlite",
                            monzo_token_file=Path(folder.name) / "monzo.json")
        prepare_storage(settings)
        status = Status(settings)
        from http.server import ThreadingHTTPServer
        server = ThreadingHTTPServer(("127.0.0.1", 0), handler_for(status))
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(lambda: (server.shutdown(), server.server_close(), thread.join(2)))
        conn = HTTPConnection("127.0.0.1", server.server_address[1], timeout=8)
        conn.request("GET", "/api/positions?sample=1")
        response = conn.getresponse()
        body = json.loads(response.read())
        self.assertEqual(response.status, 200)
        self.assertTrue(body["sample"])
        self.assertTrue(body["positions"])
        conn.request("GET", "/api/backtest/compare?sample=1&as_of=2026-12-26")
        compared = json.loads(conn.getresponse().read())
        self.assertEqual(compared["requested_as_of"], "2026-12-26")
        self.assertEqual(compared["effective_as_of"], "2026-01-02")
        self.assertIn("actual_portfolio", compared)
        self.assertEqual(compared["price_source"], "fixture")
        conn.close()

        payload = call_tool(settings, "compare_strategies", {"sample": True},
                            lambda symbols: load_fixture(symbols))
        names = [row["name"] for row in payload["summary"]]
        self.assertIn("Actual portfolio", names)
        self.assertIn("actual_portfolio", payload)


class SnapshotSeedTests(unittest.TestCase):
    def test_manual_snapshot_average_cost(self):
        db = connect(":memory:")
        self.addCleanup(db.close)
        mock = Mock(provider="trading212", label="isa")
        mock.sync.return_value = Batch(
            account="1", raw={"data": "{}"},
            events=(Event(external_id="tx:1", kind="deposit", occurred_at=NOW,
                          amount="1000", currency="GBP"),),
            snapshot=Snapshot(
                observed_at=NOW, currency="GBP", total=Decimal("1100"),
                cash=Decimal("100"), investments=Decimal("1000"),
                positions=(Position(instrument="VWRL", quantity=Decimal("10"),
                                    value=Decimal("1000"), cost=Decimal("900"),
                                    currency="GBP"),),
            ),
        )
        sync(db, mock)
        held = current_positions(db)
        self.assertEqual(held["positions"][0]["ticker"], "VWRL")
        self.assertEqual(Decimal(held["positions"][0]["average_cost_gbp"]), Decimal("90"))
        self.assertEqual(Decimal(held["cash_gbp"]), Decimal("100"))
