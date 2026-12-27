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


# Synthetic statements modelled on the element and attribute shapes IBKR emits.
# All accounts, identifiers, strikes, quantities and amounts below are invented.
OPTIONS = b"""<FlexQueryResponse queryName="synthetic" type="AF"><FlexStatements count="1">
<FlexStatement accountId="U_SYNTH" fromDate="20250101" toDate="20250331" period="Last365CalendarDays">
<AccountInformation currency="GBP"/>
<EquitySummaryInBase>
  <EquitySummaryByReportDateInBase currency="BASE_SUMMARY" reportDate="20250331" cash="100" total="750"/>
</EquitySummaryInBase>
<OpenPositions>
  <OpenPosition accountId="U_SYNTH" assetCategory="OPT" subCategory="C" symbol="SYNTH  250620C00100000"
      conid="5001" currency="USD" fxRateToBase="0.8" multiplier="100" strike="100" expiry="20250620"
      putCall="C" underlyingSymbol="SYNTH" position="2" markPrice="5" positionValue="1000"
      costBasisMoney="800" side="Long" isin="" reportDate="20250331" levelOfDetail="SUMMARY"/>
  <OpenPosition accountId="U_SYNTH" assetCategory="OPT" subCategory="P" symbol="SYNTH  250620P00090000"
      conid="5002" currency="USD" fxRateToBase="0.8" multiplier="100" strike="90" expiry="20250620"
      putCall="P" underlyingSymbol="SYNTH" position="-1" markPrice="2.5" positionValue="-250"
      costBasisMoney="-300" side="Short" isin="" reportDate="20250331" levelOfDetail="SUMMARY"/>
  <OpenPosition accountId="U_SYNTH" assetCategory="CASH" symbol="USD" conid="5003" currency="USD"
      fxRateToBase="0.8" multiplier="1" position="62.5" markPrice="1" positionValue="62.5"
      costBasisMoney="62.5" reportDate="20250331" levelOfDetail="SUMMARY"/>
</OpenPositions>
<Trades>
  <Trade transactionID="7001" dateTime="20250110;150000" assetCategory="OPT" symbol="SYNTH  250620C00100000"
      conid="5001" currency="USD" fxRateToBase="0.8" multiplier="100" levelOfDetail="EXECUTION"
      buySell="BUY" quantity="2" netCash="-800"/>
  <Trade transactionID="7002" dateTime="20250214;150000" assetCategory="CASH" symbol="USD.GBP"
      conid="5004" currency="GBP" fxRateToBase="1" levelOfDetail="EXECUTION"
      buySell="SELL" quantity="-100" netCash="80"/>
  <Trade transactionID="7003" dateTime="20250321;160000" assetCategory="OPT" symbol="SYNTH  250321C00110000"
      conid="5005" currency="USD" fxRateToBase="0.79" multiplier="100" levelOfDetail="EXECUTION"
      transactionType="Expiration" quantity="-1" netCash="0" notes="Ep"/>
</Trades>
<CashTransactions>
  <CashTransaction transactionID="8001" dateTime="20250102" type="Deposits/Withdrawals"
      currency="GBP" amount="500" levelOfDetail="DETAIL"/>
  <CashTransaction transactionID="8002" dateTime="20250201" type="Dividends"
      currency="USD" fxRateToBase="0.8" amount="10" conid="12" levelOfDetail="DETAIL"/>
  <CashTransaction transactionID="8003" dateTime="20250201" type="Withholding Tax"
      currency="USD" fxRateToBase="0.8" amount="-1.5" conid="12" levelOfDetail="DETAIL"/>
  <CashTransaction transactionID="8004" dateTime="20250203" type="Broker Interest Received"
      currency="GBP" amount="0.42" levelOfDetail="DETAIL"/>
  <CashTransaction transactionID="8005" dateTime="20250203" type="Broker Interest Paid"
      currency="USD" fxRateToBase="0.8" amount="-0.10" levelOfDetail="DETAIL"/>
  <CashTransaction transactionID="8006" dateTime="20250204" type="Other Fees"
      currency="USD" fxRateToBase="0.8" amount="-2" levelOfDetail="DETAIL"/>
</CashTransactions>
</FlexStatement></FlexStatements></FlexQueryResponse>"""


class OptionsAndDiagnosticsTests(unittest.TestCase):
    def setUp(self):
        self.db = connect(":memory:")
        self.addCleanup(self.db.close)

    def sync_bytes(self, data):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        path = Path(folder.name) / "report.xml"
        path.write_bytes(data)
        return sync(self.db, InteractiveBrokers("broker", file=path))

    def test_fx_principal_is_not_a_fee_and_commission_is_booked_once(self):
        from alpholio.tax_export import tax_summary
        report = OPTIONS.replace(b'netCash="80"', b'netCash="78" ibCommission="-2" ibCommissionCurrency="GBP"')
        for _ in range(2):
            batch = self.sync_bytes(report)
            legs = [e for e in batch.events if e.external_id.endswith(":7002")]
            self.assertEqual({e.kind: e.amount for e in legs}, {"fx": 80, "fee": -2})
            self.assertEqual(sum(e.amount for e in legs), 78)
        year = tax_summary(self.db)["years"][0]
        self.assertEqual(year["gia"]["fx_fees"], "2")

    def test_fx_principal_without_reported_cost(self):
        from alpholio.tax_export import tax_summary
        self.sync_bytes(OPTIONS)
        self.assertEqual(tax_summary(self.db)["years"][0]["gia"]["fx_fees"], "0")

    def test_commission_in_third_currency_needs_its_own_rate(self):
        from alpholio.tax_export import tax_summary
        self.sync_bytes(OPTIONS.replace(b'netCash="80"', b'netCash="80" ibCommission="-2" ibCommissionCurrency="EUR"'))
        report = tax_summary(self.db)
        self.assertFalse(report["complete"])
        self.assertEqual([row["currency"] for row in report["missing_fx"]], ["EUR"])

    def test_option_positions_use_position_value_once_and_convert_to_gbp(self):
        batch = parse(OPTIONS)
        snapshot = batch.snapshot
        self.assertEqual(snapshot.currency, "GBP")
        call, put, cash = snapshot.positions
        # positionValue already includes multiplier=100: 2 x 5 x 100 = 1000 USD.
        self.assertEqual(call.value, Decimal("800.0"))
        self.assertEqual(call.cost, Decimal("640.0"))
        self.assertEqual(call.quantity, Decimal("2"))
        self.assertEqual(call.isin, None)
        self.assertEqual(put.value, Decimal("-200.0"))
        self.assertEqual(put.quantity, Decimal("-1"))
        self.assertEqual(cash.value, Decimal("50.00"))
        self.assertEqual(sum(p.value for p in snapshot.positions), Decimal("650.0"))
        self.assertEqual(snapshot.investments, Decimal("650"))
        self.assertEqual(differences(snapshot), {})

    def test_option_trades_fx_and_expiry_events(self):
        buy, fx, expiry = parse(OPTIONS).events[:3]
        self.assertEqual((buy.kind, buy.quantity, buy.amount, buy.category),
                         ("buy", Decimal("2"), Decimal("-800"), "OPT"))
        self.assertEqual(buy.fx_to_base, Decimal("0.8"))
        self.assertEqual((fx.kind, fx.currency, fx.fx_to_base), ("fx", "GBP", Decimal("1")))
        self.assertEqual((expiry.kind, expiry.quantity, expiry.amount),
                         ("sell", Decimal("-1"), Decimal("0")))
        self.assertEqual(expiry.external_id, "Trade:7003")

    def test_assignment_without_buysell_uses_signed_quantity(self):
        data = OPTIONS.replace(
            b'transactionType="Expiration" quantity="-1"',
            b'transactionType="Assignment" quantity="-1"').replace(
            b'levelOfDetail="EXECUTION"\n      transactionType', b'transactionType')
        expiry = parse(data).events[2]
        self.assertEqual((expiry.kind, expiry.quantity), ("sell", Decimal("-1")))

    def test_trades_without_level_of_detail_or_ids_are_stable(self):
        data = OPTIONS.replace(b' levelOfDetail="EXECUTION"', b"")
        data = data.replace(b'transactionID="7001" ', b"").replace(b'transactionID="7002" ', b"")
        first = parse(data).events
        second = parse(data).events
        self.assertEqual([e.external_id for e in first], [e.external_id for e in second])
        self.assertEqual(len({e.external_id for e in first}), len(first))
        self.assertEqual([e.kind for e in first[:2]], ["buy", "fx"])

    def test_identical_unidentified_fills_stay_distinct_and_idempotent(self):
        fill = (b'<Trade dateTime="20250110;150000" assetCategory="OPT" conid="5001" symbol="SYNTH"'
                b' currency="USD" fxRateToBase="0.8" buySell="BUY" quantity="1" netCash="-400"/>')
        data = OPTIONS.replace(b'<Trade transactionID="7001"', fill + b'<Trade transactionID="7001"', 1)
        data = data.replace(b'<Trade transactionID="7001" dateTime="20250110;150000" assetCategory="OPT" symbol="SYNTH  250620C00100000"\n      conid="5001" currency="USD" fxRateToBase="0.8" multiplier="100" levelOfDetail="EXECUTION"\n      buySell="BUY" quantity="2" netCash="-800"/>', fill)
        events = parse(data).events
        derived = [e.external_id for e in events if ":derived:" in e.external_id]
        self.assertEqual(len(derived), 2)
        self.assertEqual(len(set(derived)), 2)
        self.sync_bytes(data)
        self.sync_bytes(data)
        self.assertEqual(self.db.execute("SELECT count(*) FROM posted_events").fetchone()[0],
                         len(events))

    def test_cancelled_trades_reverse_direction(self):
        data = OPTIONS.replace(b"</Trades>", b"""
  <Trade transactionID="7004" dateTime="20250110;150500" assetCategory="OPT" conid="5001"
      currency="USD" fxRateToBase="0.8" levelOfDetail="EXECUTION" buySell="BUY (Ca.)"
      quantity="-2" netCash="800"/>
</Trades>""")
        cancel = next(e for e in parse(data).events if e.external_id == "Trade:7004")
        self.assertEqual((cancel.kind, cancel.quantity, cancel.amount),
                         ("sell", Decimal("-2"), Decimal("800")))

    def test_order_rows_ignored_when_executions_present(self):
        data = OPTIONS.replace(b"</Trades>", b"""
  <Trade transactionID="7005" dateTime="20250110;150000" assetCategory="OPT" conid="5001"
      currency="USD" fxRateToBase="0.8" levelOfDetail="ORDER" buySell="BUY"
      quantity="2" netCash="-800"/>
</Trades>""")
        self.assertEqual(len(parse(data).events), len(parse(OPTIONS).events))

    def test_lot_rows_ignored_when_summary_present(self):
        lot = (b'<OpenPosition accountId="U_SYNTH" assetCategory="OPT" conid="5001" currency="USD"'
               b' fxRateToBase="0.8" multiplier="100" position="2" markPrice="5" positionValue="1000"'
               b' costBasisMoney="800" reportDate="20250331" levelOfDetail="LOT"/>')
        data = OPTIONS.replace(b"</OpenPositions>", lot + b"</OpenPositions>")
        self.assertEqual(parse(data).snapshot.positions, parse(OPTIONS).snapshot.positions)
        with self.assertRaises(FlexError):
            parse(OPTIONS.replace(b'levelOfDetail="SUMMARY"', b'levelOfDetail="LOT"'))

    def test_trade_date_fallback(self):
        data = OPTIONS.replace(b'dateTime="20250110;150000"', b'tradeDate="20250110"')
        self.assertEqual(parse(data).events[0].occurred_at.date().isoformat(), "2025-01-10")

    def test_cash_types_keep_signs_and_do_not_double_count(self):
        events = {e.external_id: e for e in parse(OPTIONS).events}
        expected = {
            "CashTransaction:8001": ("cash:Deposits/Withdrawals", Decimal("500")),
            "CashTransaction:8002": ("cash:Dividends", Decimal("10")),
            "CashTransaction:8003": ("cash:Withholding Tax", Decimal("-1.5")),
            "CashTransaction:8004": ("cash:Broker Interest Received", Decimal("0.42")),
            "CashTransaction:8005": ("cash:Broker Interest Paid", Decimal("-0.10")),
            "CashTransaction:8006": ("cash:Other Fees", Decimal("-2")),
        }
        for key, (kind, amount) in expected.items():
            self.assertEqual((events[key].kind, events[key].amount), (kind, amount))
        self.assertEqual(events["CashTransaction:8003"].fx_to_base, Decimal("0.8"))
        self.assertEqual(events["CashTransaction:8001"].fx_to_base, Decimal("1"))

    def test_missing_fx_rate_names_field(self):
        data = OPTIONS.replace(b'conid="12" levelOfDetail="DETAIL"/>\n  <CashTransaction transactionID="8003"',
                               b'conid="12" levelOfDetail="DETAIL"/>\n  <CashTransaction transactionID="8003"', 1)
        data = OPTIONS.replace(
            b'type="Withholding Tax"\n      currency="USD" fxRateToBase="0.8"',
            b'type="Withholding Tax"\n      currency="USD"')
        self.assertNotEqual(data, OPTIONS)
        with self.assertRaises(FlexError) as ctx:
            parse(data)
        self.assertIn("fxRateToBase", str(ctx.exception))

    def test_missing_sections_name_portal_checkboxes(self):
        from alpholio.custodians.ibkr import inspect_statement
        no_info = OPTIONS.replace(b'<AccountInformation currency="GBP"/>', b"")
        report = inspect_statement(no_info)
        self.assertFalse(report["ok"])
        self.assertIn("Account Information", report["error"])
        self.assertIn("Client Portal", report["error"])
        with self.assertRaises(FlexError) as ctx:
            parse(no_info)
        self.assertIn("Account Information", str(ctx.exception))
        self.assertIn("Client Portal", str(ctx.exception))

        no_nav = OPTIONS.replace(b"<EquitySummaryInBase>", b"<Nothing>").replace(
            b"</EquitySummaryInBase>", b"</Nothing>")
        report = inspect_statement(no_nav)
        self.assertFalse(report["ok"])
        self.assertIn("Net Asset Value (NAV) in Base", report["error"])
        self.assertIn("Report Date, Cash and Total", report["error"])
        with self.assertRaises(FlexError) as ctx:
            parse(no_nav)
        self.assertIn("Net Asset Value (NAV) in Base", str(ctx.exception))

        no_currency = OPTIONS.replace(b'<AccountInformation currency="GBP"/>',
                                      b"<AccountInformation/>")
        with self.assertRaises(FlexError) as ctx:
            parse(no_currency)
        self.assertIn("Currency", str(ctx.exception))

    def test_zero_nav_with_open_positions_is_rejected(self):
        from alpholio.custodians.ibkr import inspect_statement
        data = OPTIONS.replace(b'cash="100" total="750"', b'cash="0" total="0"')
        with self.assertRaises(FlexError) as ctx:
            parse(data)
        self.assertIn("Cash and Total", str(ctx.exception))
        report = inspect_statement(data)
        self.assertFalse(report["ok"])
        self.assertIn("Net Asset Value (NAV) in Base", report["error"])
        # A genuinely empty account still parses.
        import xml.etree.ElementTree as ET
        root = ET.fromstring(data)
        root.find("./FlexStatements/FlexStatement/OpenPositions").clear()
        self.assertEqual(parse(ET.tostring(root)).snapshot.positions, ())

    def test_one_day_period_warning_names_period_setting(self):
        from alpholio.custodians.ibkr import inspect_statement
        short = OPTIONS.replace(b'fromDate="20250101"', b'fromDate="20250331"').replace(
            b'period="Last365CalendarDays"', b'period="LastBusinessDay"')
        report = inspect_statement(short)
        self.assertTrue(report["ok"])
        self.assertTrue(any("Last 365 Calendar Days" in w and "Period" in w
                            for w in report["warnings"]))

    def test_missing_dates_do_not_raise_keyerror(self):
        for data in (OPTIONS.replace(b' fromDate="20250101"', b""),
                     OPTIONS.replace(b'reportDate="20250331" cash', b'cash')):
            with self.assertRaises(FlexError):
                parse(data)
            folder = tempfile.TemporaryDirectory()
            self.addCleanup(folder.cleanup)
            path = Path(folder.name) / "r.xml"
            path.write_bytes(data)
            with self.assertRaises(FlexError):
                InteractiveBrokers("broker", file=path).sync(None)

    def test_resync_overlapping_period_is_idempotent(self):
        self.sync_bytes(OPTIONS)
        counts = self.db.execute("SELECT count(*) FROM posted_events").fetchone()
        self.sync_bytes(OPTIONS)
        overlap = OPTIONS.replace(b'fromDate="20250101"', b'fromDate="20250201"')
        self.sync_bytes(overlap)
        self.assertEqual(self.db.execute("SELECT count(*) FROM posted_events").fetchone(), counts)
        self.assertEqual(self.db.execute("SELECT count(*) FROM snapshots").fetchone(), (1,))
        self.assertEqual(counts[0], len(parse(OPTIONS).events))


class MovementReplayTests(unittest.TestCase):
    def test_unnumbered_movements_preserve_multiplicity_and_reject_restatements(self):
        db = connect(":memory:")
        self.addCleanup(db.close)
        transfer = b'<Transfer direction="IN" date="20250102" currency="GBP" cashTransfer="50"/>'
        action = b'<CorporateAction date="20250103" type="FS" currency="GBP" conid="12" quantity="1"/>'
        other = b'<Transfer direction="IN" date="20250104" currency="GBP" cashTransfer="2"/>'

        def ingest(transfers):
            data = REPORT.replace(b"</CorporateActions>", action * 2 + b"</CorporateActions>"
                                  b"<Transfers>" + transfers + b"</Transfers>")
            broker = InteractiveBrokers("test")
            broker.sync = lambda cursor: parse(data)
            sync(db, broker)

        ingest(transfer * 2 + other)
        ingest(other + transfer * 2)
        self.assertEqual(db.execute("SELECT count(*) FROM events WHERE kind='transfer:in'").fetchone(), (3,))
        self.assertEqual(db.execute("SELECT count(*) FROM events WHERE kind='corporate_action:FS'").fetchone(), (3,))
        with self.assertRaisesRegex(ValueError, "Reconcile"):
            ingest(other + transfer.replace(b'"50"', b'"51"') * 2)
        self.assertEqual(db.execute("SELECT count(*) FROM events WHERE kind='transfer:in'").fetchone(), (3,))
