import unittest
from types import SimpleNamespace
from alpholio.custodians.ibkr import parse
from alpholio.database import connect
from alpholio.ledger import cash_flows
from alpholio.portfolio.management import sync


class FxTargetTests(unittest.TestCase):
    def setUp(self):
        self.db = connect(":memory:")
        self.addCleanup(self.db.close)

    def flex(self):
        return b"""<FlexQueryResponse><FlexStatements><FlexStatement accountId="test"
            fromDate="20260101" toDate="20260102"><AccountInformation currency="USD"/>
            <EquitySummaryInBase><EquitySummaryByReportDateInBase reportDate="20260102"
            currency="BASE_SUMMARY" cash="100" total="100" interestAccruals="0"
            dividendAccruals="0"/></EquitySummaryInBase><OpenPositions/><Trades/>
            <CashTransactions><CashTransaction transactionID="1" dateTime="20260101"
            type="Deposits/Withdrawals" currency="USD" amount="100" levelOfDetail="DETAIL"/>
            </CashTransactions></FlexStatement></FlexStatements></FlexQueryResponse>"""

    def test_usd_base_does_not_supply_gbp_fx(self):
        batch = parse(self.flex())
        sync(
            self.db,
            SimpleNamespace(provider="ibkr", label="test", sync=lambda _: batch),
        )
        row = cash_flows(self.db)[0]
        self.assertIsNone(row["amount_base"], "No USD to GBP rate was supplied")
        self.assertEqual(row["reported_fx_target"], "USD")
        self.assertEqual(row["reported_fx_rate"], "1")
        self.assertEqual(cash_flows(self.db, base="USD")[0]["amount_base"], "100")

    def test_rate_for_another_pair_is_not_gbp(self):
        from alpholio.tax_cgt import trade_lots_from_records, CgtInputError

        xml = self.flex().replace(
            b"<Trades/>",
            b"""<Trades><Trade transactionID="2" dateTime="20260101"
          buySell="BUY" quantity="1" netCash="-10" currency="EUR" conid="12"
          fxRateToBase="1.2" levelOfDetail="EXECUTION"/></Trades>""",
        )
        batch = parse(xml)
        with self.assertRaises(CgtInputError):
            trade_lots_from_records(batch.events, account_wrapper="gia")
        sync(
            self.db,
            SimpleNamespace(provider="ibkr", label="test", sync=lambda _: batch),
        )
        self.assertTrue(all(r["amount_base"] is None for r in cash_flows(self.db)))
        self.assertIn(
            "-12", [r["amount_base"] for r in cash_flows(self.db, base="USD")]
        )

    def test_upgrade_uses_the_original_observation(self):
        from alpholio.database import migrate

        batch = parse(self.flex())
        broker = SimpleNamespace(provider="ibkr", label="test", sync=lambda _: batch)
        sync(self.db, broker)
        self.db.execute("DROP VIEW posted_events")
        self.db.execute("ALTER TABLE event_details DROP COLUMN fx_target")
        migrate(self.db)
        self.assertEqual(
            self.db.execute("SELECT fx_target FROM posted_events").fetchone(), ("USD",)
        )
        sync(self.db, broker)
        self.assertIsNone(cash_flows(self.db)[0]["amount_base"])
