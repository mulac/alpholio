import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from alpholio.backtest.prices import PriceError, resolve_prices


class PriceEvidenceTests(unittest.TestCase):
    def test_no_fixture_substitution_in_user_csv(self):
        with TemporaryDirectory() as dest:
            path = Path(dest) / "prices.csv"
            path.write_text(
                "date,symbol,currency,close,kind\n2026-01-01,ABC,GBP,100,total_return\n"
            )
            with self.assertRaises(PriceError):
                resolve_prices(symbols=["ABC", "VWRL"], csv_path=path)

    def test_require_units_adjustment_and_source(self):
        from alpholio.market.yahoo import parse_yahoo_chart

        with self.assertRaises(PriceError):
            resolve_prices(symbols=["VWRL"])
        for currency, data in (("USD", "adjclose"), ("GBP", "quote")):
            quote = dict(
                meta={"currency": currency},
                timestamp=[1704182400],
                indicators={
                    data: [{"adjclose" if data == "adjclose" else "close": [100]}]
                },
            )
            with self.assertRaises(PriceError):
                parse_yahoo_chart({"chart": {"result": [quote]}}, symbol="VWRL")
        with TemporaryDirectory() as dest:
            path = Path(dest) / "test.csv"
            for kind in ("", "price"):
                path.write_text(
                    f"date,symbol,currency,close,kind\n2026-01-02,VWRL,GBP,100,{kind}\n"
                )
                with self.assertRaises(PriceError):
                    resolve_prices(symbols=["VWRL"], csv_path=path)

    def test_unverified_legacy_prices_need_refresh(self):
        from alpholio.database import connect

        db = connect(":memory:")
        self.addCleanup(db.close)
        db.execute(
            "INSERT INTO market_prices(symbol,date,close_gbp,source,fetched_at) VALUES('VWRL','2026-01-02','100','yahoo','2026-01-02')"
        )
        with self.assertRaises(PriceError):
            resolve_prices(symbols=["VWRL"], db=db)

    def test_quote_revision_replaces_the_whole_adjusted_history(self):
        from alpholio.database import connect
        from alpholio.market.cache import save_sqlite_prices
        from datetime import date

        db = connect(":memory:")
        self.addCleanup(db.close)
        item = dict(
            currency="GBP",
            kind="total_return",
            quoted_currency="GBp",
            closes={"2026-01-01": 100, "2026-01-02": 102},
        )
        save_sqlite_prices(db, {"A": item, "B": item}, source="yahoo")
        save_sqlite_prices(
            db, {"A": dict(item, closes={"2026-01-02": 51})}, source="yahoo"
        )
        quotes, _ = resolve_prices(symbols=["A", "B"], db=db)
        self.assertEqual(quotes["A"]["closes"], {date(2026, 1, 2): 51})
        self.assertEqual(quotes["A"]["quoted_currency"], "GBp")
        self.assertEqual(len(quotes["B"]["closes"]), 2)

    def test_demo_prices_cannot_be_relabelled_via_cache(self):
        from alpholio.database import connect
        from alpholio.backtest.prices import load_fixture, save_cache
        from alpholio.market.cache import save_sqlite_prices

        db = connect(":memory:")
        self.addCleanup(db.close)
        fixture = load_fixture(["VWRL"])
        with self.assertRaises(PriceError):
            save_sqlite_prices(db, fixture, source="yahoo")
        with TemporaryDirectory() as dest, self.assertRaises(PriceError):
            save_cache(Path(dest) / "demo.json", fixture)
