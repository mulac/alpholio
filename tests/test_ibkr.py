import os
import subprocess
import sys
import tempfile
import unittest
from decimal import Decimal
from pathlib import Path
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

from alpholio.custodians.ibkr import FlexError, InteractiveBrokers, download, parse
from alpholio.database import connect
from alpholio.portfolio.management import differences, sync

REPORT = b"""<FlexQueryResponse type="AF"><FlexStatements count="1">
<FlexStatement accountId="U_TEST" fromDate="20250101" toDate="20250131">
<AccountInformation currency="GBP"/>
<EquitySummaryInBase>
  <EquitySummaryByReportDateInBase currency="BASE_SUMMARY" reportDate="20250131"
     cash="10.25" interestAccruals="-0.25" dividendAccruals="2" total="92"/>
</EquitySummaryInBase>
<OpenPositions>
  <OpenPosition accountId="U_TEST" position="2.5" conid="12" isin="XX0000000000"
      currency="USD" fxRateToBase="0.8" positionValue="100" costBasisMoney="90"
      reportDate="20250131" levelOfDetail="SUMMARY"/>
</OpenPositions>
<Trades>
  <Trade transactionID="1" dateTime="20250103;120010" symbol="TEST" conid="12"
      assetCategory="STK" currency="USD" fxRateToBase="0.75" levelOfDetail="EXECUTION"
      buySell="SELL" quantity="0.5" netCash="15.99"/>
</Trades>
<CashTransactions>
  <CashTransaction transactionID="1" dateTime="20250102" type="Deposits/Withdrawals"
      currency="GBP" amount="22" levelOfDetail="DETAIL"/>
  <CashTransaction transactionID="2" dateTime="20250110;012000" type="Dividends"
      currency="USD" amount="3" fxRateToBase="0.81" conid="12"/>
</CashTransactions>
<CorporateActions>
  <CorporateAction transactionID="3" dateTime="20250101" type="FS" quantity="1.5"
      conid="12" currency="USD" fxRateToBase="0.8" amount="99"/>
</CorporateActions>
</FlexStatement></FlexStatements></FlexQueryResponse>"""


class FlexTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.path = Path(folder.name) / "report.xml"
        self.path.write_bytes(REPORT)
        self.db = connect(":memory:")
        self.addCleanup(self.db.close)
        self.provider = InteractiveBrokers("broker", file=self.path)

    def test_nav_and_events(self):
        batch = sync(self.db, self.provider)
        sync(self.db, self.provider)
        snapshot = batch.snapshot
        self.assertEqual(differences(snapshot), {})
        self.assertEqual(snapshot.investments, 80)
        self.assertEqual(snapshot.positions[0].cost, 72)
        self.assertEqual(snapshot.positions[0].instrument, "IBKR:12")
        trade, deposit, dividend, split = batch.events
        self.assertEqual(trade.quantity, Decimal("-0.5"))
        self.assertEqual(trade.amount, Decimal("15.99"))
        self.assertEqual(trade.occurred_at.isoformat(), "2025-01-03T12:00:10+00:00")
        self.assertEqual(deposit.kind, "cash:Deposits/Withdrawals")
        self.assertEqual(dividend.fx_to_base, Decimal("0.81"))
        self.assertEqual((split.kind, split.quantity, split.amount),
                         ("corporate_action:FS", Decimal("1.5"), 0))
        self.assertEqual(self.db.execute("SELECT count(*) FROM posted_events").fetchone(), (4,))
        self.assertEqual(self.db.execute("SELECT count(*) FROM snapshots").fetchone(), (1,))
        self.assertEqual(self.db.execute("SELECT fx_to_base FROM posted_events "
                                         "WHERE kind='sell'").fetchone(), ("0.75",))
        self.assertEqual(self.db.execute("SELECT count(*) FROM source_records").fetchone(), (1,))

    def test_older_statements_and_gaps(self):
        sync(self.db, self.provider)
        self.path.write_bytes(REPORT.replace(b"202501", b"202503")
                             .replace(b'cash="10.25"', b'cash="11.25"').replace(b'"92"', b'"93"')
                             .replace(b'transactionID="', b'transactionID="m'))
        sync(self.db, self.provider)
        self.assertEqual(self.db.execute("SELECT missing_from,missing_to FROM statement_gaps")
                         .fetchall(), [("2025-02-01", "2025-02-28")])
        self.path.write_bytes(REPORT.replace(b"20250131", b"20250228"))
        sync(self.db, self.provider)
        self.assertEqual(self.db.execute("SELECT * FROM statement_gaps").fetchall(), [])
        self.assertEqual(self.db.execute("SELECT total FROM current_balances").fetchone(), ("93",))
        self.assertEqual(self.db.execute("SELECT cursor FROM accounts").fetchone(), ("2025-03-31",))

    def test_reject_conflicts_atomically(self):
        sync(self.db, self.provider)
        self.path.write_bytes(REPORT.replace(b"20250131", b"20250228").replace(b"15.99", b"16"))
        with self.assertRaises(ValueError):
            sync(self.db, self.provider)
        self.assertEqual(self.db.execute("SELECT count(*) FROM statement_periods").fetchone(), (1,))
        self.assertEqual(self.db.execute("SELECT count(*) FROM snapshots").fetchone(), (1,))
        self.assertEqual(self.db.execute("SELECT cursor FROM accounts").fetchone(), ("2025-01-31",))

    def test_transfers_are_distinct_from_trades(self):
        data = REPORT.replace(b"</FlexStatement>", b"""<Transfers>
        <Transfer direction="IN" transactionID="1" date="20250110" conid="12"
            quantity="3" currency="GBP"/>
        <Transfer direction="OUT" transactionID="2" date="20250111" currency="GBP"
            cashTransfer="-20"/>
        </Transfers></FlexStatement>""")
        units, cash = parse(data).events[-2:]
        self.assertEqual((units.kind, units.instrument, units.quantity), ("transfer:in", "IBKR:12", 3))
        self.assertEqual((cash.kind, cash.instrument, cash.amount), ("transfer:out", None, -20))

    def test_validation(self):
        for bad in (b"<!DOCTYPE x>" + REPORT, b"<broken", REPORT.replace(b"AF", b"TC"),
                    REPORT.replace(b"EXECUTION", b"ORDER"), REPORT.replace(b"SUMMARY", b"LOT"),
                    REPORT.replace(b'fxRateToBase="0.8"', b''), REPORT.replace(b'0.75', b'-1'),
                    REPORT.replace(b'position="2.5"', b'position="NaN"'),
                    REPORT.replace(b"CashTransactions", b"Missing"),
                    REPORT.replace(b'OpenPosition accountId="U_TEST"', b'OpenPosition accountId="B"'),
                    REPORT.replace(b"20250103;120010", b"20251026;013010"),
                    REPORT.replace(b"</FlexStatements>", b"<FlexStatement/></FlexStatements>")):
            with self.subTest(case=bad[:32]):
                self.path.write_bytes(bad)
                with self.assertRaises(FlexError):
                    self.provider.sync(None)
        with self.assertRaises(FlexError):
            parse(REPORT, account_id="other")

    def test_discrepancy_kept(self):
        batch = parse(REPORT.replace(b'positionValue="100"', b'positionValue="99"'))
        self.assertEqual(differences(batch.snapshot), {"investments": Decimal("0.8")})

    @patch("alpholio.custodians.ibkr.time.sleep")
    @patch("alpholio.custodians.ibkr.HTTPSConnection")
    def test_flex_protocol_and_fixed_origin(self, connection, sleep):
        service = connection.return_value
        response = service.getresponse.return_value
        response.status = 200
        response.read.side_effect = [
            b"<FlexStatementResponse><Status>Success</Status><ReferenceCode>ref</ReferenceCode>"
            b"<Url>https://untrusted.invalid</Url></FlexStatementResponse>",
            b"<FlexStatementResponse><ErrorCode>1019</ErrorCode></FlexStatementResponse>", REPORT]
        provider = InteractiveBrokers("broker", token="sensitive-test-token", query_id="query")
        sync(self.db, provider)
        calls = service.request.call_args_list
        self.assertEqual(len(calls), 3)
        for call, req, query in zip(connection.call_args_list, calls, ("query", "ref", "ref")):
            self.assertEqual(call.args[0], "ndcdyn.interactivebrokers.com")
            self.assertEqual(req.args[0], "GET")
            target = urlsplit(req.args[1])
            self.assertTrue(target.path.endswith("SendRequest" if query == "query" else "GetStatement"))
            self.assertEqual(parse_qs(target.query), dict(t=["sensitive-test-token"], q=[query], v=["3"]))
        self.assertEqual(self.db.execute("SELECT payload FROM source_records").fetchall(),
                         [(REPORT.decode(),)])

    @patch("alpholio.custodians.ibkr.request")
    def test_rejected_token_no_echo(self, request):
        request.return_value = (b"<FlexStatementResponse><ErrorCode>1015</ErrorCode>"
                                b"<ErrorMessage>private</ErrorMessage></FlexStatementResponse>")
        with self.assertRaises(FlexError) as ctx:
            download("private", "query")
        self.assertNotIn("private", str(ctx.exception))
        request.assert_called_once()

    def test_offline_cli(self):
        for data, code in ((REPORT, 0), (REPORT.replace(b'"92"', b'"91"'), 1),
                           (b"<private>malformed", 1)):
            self.path.write_bytes(data)
            result = subprocess.run(
                [sys.executable, "main.py", "ibkr", "--file", str(self.path)],
                env={**os.environ, "DB": ":memory:", "IBKR_ACCOUNT_ID": "U_TEST",
                     "IBKR_FLEX_TOKEN": "private"}, capture_output=True, timeout=10)
            self.assertEqual(result.returncode, code)
            for value in (b"private", b"U_TEST", b"10.25", b"Traceback"):
                self.assertNotIn(value, result.stdout + result.stderr)
