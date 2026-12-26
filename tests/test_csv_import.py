import json
import tempfile
import threading
import unittest
from http.client import HTTPConnection
from pathlib import Path

from alpholio.config import Settings
from alpholio.csv_import import import_csv, parse_ibkr, parse_monzo, parse_trading212
from alpholio.database import connect
from alpholio.ledger import cash_flows
from alpholio.server import Status, handler_for
from alpholio.sync import prepare_storage

T212 = """Action,Time (UTC),ISIN,Ticker,Name,Notes,ID,No. of shares,Price / share,Currency (Price / share),Exchange rate,Result,Currency (Result),Total,Currency (Total)
Deposit,2024-01-10 09:00:02+00:00,,,,Initial deposit,T212-DEP-001,,,,,,,1000.00,GBP
Market buy,2024-01-15 08:30:11+00:00,IE00B3RBWM25,VWRL,Vanguard FTSE All-World,,T212-BUY-001,5.0000000000,100.00,GBP,1.00000000,,,500.00,GBP
Dividend (Dividend),2024-03-15 08:00:00+00:00,IE00B3RBWM25,VWRL,Vanguard FTSE All-World,,T212-DIV-001,5.0000000000,1.20,GBP,,,,6.00,GBP
Interest on cash,2024-04-30 23:59:59+00:00,,,,,T212-INT-001,,,,,,,2.15,GBP
Withdrawal,2024-06-01 10:00:00+00:00,,,,,T212-WD-001,,,,,,,50.00,GBP
"""

IBKR = """Deposits & Withdrawals,Header,Currency,Settle Date,Description,Amount
Deposits & Withdrawals,Data,GBP,2024-01-15,Electronic Fund Transfer,1000
Deposits & Withdrawals,Data,GBP,2024-06-01,Disbursement,-100
Dividends,Header,Currency,Date,Description,Amount
Dividends,Data,GBP,2024-03-15,VWRL Cash Dividend,8.40
Trades,Header,DataDiscriminator,Asset Category,Currency,Symbol,Date/Time,Quantity,T. Price,C. Price,Proceeds,Comm/Fee,Basis,Realized P/L,MTM P/L,Code
Trades,Data,Order,Stocks,GBP,VWRL,"2024-01-16, 10:30:00",5,100,100,-500,-1,501,0,0,O
"""

MONZO = """Transaction ID,Date,Time,Type,Name,Emoji,Category,Amount,Currency,Local amount,Local currency,Notes and #tags,Address,Receipt,Description,Category split
tx_salary,02/01/2024,09:00:00,Faster payment,Employer,,income,2850.00,GBP,2850.00,GBP,,,,SALARY,
tx_isa,02/01/2024,09:15:00,Faster payment,Trading 212,,transfers,-500.00,GBP,-500.00,GBP,,,,ISA TRANSFER,
tx_coffee,03/01/2024,08:12:00,Card payment,Pret,,eating_out,-3.40,GBP,-3.40,GBP,,,,PRET A MANGER,
tx_pot,04/01/2024,19:00:00,Pot transfer,Savings,,savings,-150.00,GBP,-150.00,GBP,,,,pot_abc,
"""


class ParserTests(unittest.TestCase):
    def test_trading212_rows(self):
        events = parse_trading212(T212)
        kinds = [event.kind for event in events]
        self.assertEqual(kinds, ["deposit", "buy", "dividend", "interest", "withdrawal"])
        self.assertEqual(events[0].amount, 1000)
        self.assertEqual(events[1].amount, -500)
        self.assertEqual(events[4].amount, -50)
        self.assertEqual(events[0].external_id, "csv:T212-DEP-001")

    def test_ibkr_sections(self):
        events = parse_ibkr(IBKR)
        kinds = {event.kind for event in events}
        self.assertIn("cash:Deposits/Withdrawals", kinds)
        self.assertIn("cash:Dividends", kinds)
        self.assertIn("buy", kinds)
        deposit = next(event for event in events if event.amount == 1000)
        self.assertEqual(deposit.currency, "GBP")

    def test_monzo_rows(self):
        events = parse_monzo(MONZO)
        self.assertEqual(len(events), 4)
        self.assertEqual(events[0].external_id, "tx:tx_salary")
        self.assertEqual(events[3].kind, "pot_transfer")
        self.assertEqual(str(events[2].amount), "-3.40")


class ImportTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.db = Path(folder.name) / "alpholio.sqlite"

    def test_dry_run_does_not_write(self):
        summary = import_csv(self.db, "trading212", T212, dry_run=True)
        self.assertTrue(summary["dry_run"])
        self.assertEqual(summary["rows"], 5)
        self.assertEqual(summary["start"], "2024-01-10")
        self.assertEqual(summary["end"], "2024-06-01")
        db = connect(self.db)
        self.assertEqual(db.execute("SELECT count(*) FROM events").fetchone()[0], 0)
        db.close()

    def test_idempotent_upsert_for_each_provider(self):
        for provider, payload in (("trading212", T212), ("ibkr", IBKR), ("monzo", MONZO)):
            first = import_csv(self.db, provider, payload)
            second = import_csv(self.db, provider, payload)
            self.assertGreater(first["inserted"], 0, provider)
            self.assertEqual(second["inserted"], 0, provider)
            self.assertEqual(second["skipped"], first["rows"], provider)
        db = connect(self.db)
        flows = cash_flows(db)
        types = {(row["provider"], row["flow_type"]) for row in flows}
        self.assertIn(("trading212", "deposit"), types)
        self.assertIn(("ibkr", "deposit"), types)
        self.assertIn(("monzo", "transfer"), types)
        self.assertIn(("monzo", "spending"), types)
        db.close()


class ImportHttpTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.settings = Settings(db=self.root / "alpholio.sqlite",
                                 monzo_token_file=self.root / "monzo.json")
        prepare_storage(self.settings)
        self.status = Status(self.settings)
        from http.server import ThreadingHTTPServer
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), handler_for(self.status))
        self.port = self.server.server_address[1]
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.addCleanup(self._stop)

    def _stop(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(2)

    def origin(self):
        return f"http://127.0.0.1:{self.port}"

    def post(self, payload, origin=True):
        conn = HTTPConnection("127.0.0.1", self.port, timeout=5)
        headers = {"Content-Type": "application/json"}
        if origin:
            headers["Origin"] = self.origin()
        conn.request("POST", "/api/import/csv", body=json.dumps(payload).encode(), headers=headers)
        response = conn.getresponse()
        raw = response.read()
        conn.close()
        return response.status, json.loads(raw)

    def test_csrf_required(self):
        status, body = self.post(dict(provider="monzo", csv=MONZO, dry_run=True), origin=False)
        self.assertEqual(status, 403)

    def test_preview_then_commit(self):
        status, preview = self.post(dict(provider="trading212", csv=T212, dry_run=True))
        self.assertEqual(status, 200)
        self.assertTrue(preview["dry_run"])
        self.assertEqual(preview["rows"], 5)
        db = connect(self.settings.db)
        self.assertEqual(db.execute("SELECT count(*) FROM events").fetchone()[0], 0)
        db.close()
        status, committed = self.post(dict(provider="trading212", csv=T212, dry_run=False))
        self.assertEqual(status, 200)
        self.assertEqual(committed["inserted"], 5)
        status, again = self.post(dict(provider="trading212", csv=T212))
        self.assertEqual(again["inserted"], 0)
        self.assertEqual(again["skipped"], 5)
