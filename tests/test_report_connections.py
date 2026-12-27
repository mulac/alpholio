import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

from alpholio.config import Settings
from alpholio.database import connect, report_connection
from alpholio.mcp import call_tool
from alpholio.server import snapshot


class ReportConnectionTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "portfolio.db"
        self.settings = Settings(
            db=self.path, monzo_token_file=Path(tmp.name) / "token.json"
        )

    def test_empty_reports_create_no_personal_files(self):
        self.assertEqual(snapshot(self.settings)["accounts"], [])
        call_tool(self.settings, "list_cashflows", {}, None)
        self.assertEqual(list(self.path.parent.iterdir()), [])

    def test_report_paths_do_not_migrate_or_change_bytes(self):
        connect(self.path).close()
        before = self.path.read_bytes()
        with patch(
            "alpholio.database.migrate",
            side_effect=AssertionError("unexpected migration"),
        ):
            connect(self.path).close()
            snapshot(self.settings)
            call_tool(self.settings, "list_cashflows", {}, None)
            with closing(report_connection(self.path)) as db:
                self.assertTrue(db.in_transaction)
                self.assertEqual(db.execute("PRAGMA query_only").fetchone(), (1,))
                with self.assertRaises(sqlite3.OperationalError):
                    db.execute("DELETE FROM events")
        self.assertEqual(before, self.path.read_bytes())

    def test_unknown_schema_fails_closed(self):
        with closing(connect(self.path)) as db:
            db.execute("PRAGMA user_version=999")
        for opener in (report_connection, connect):
            with self.assertRaisesRegex(ValueError, "schema"):
                opener(self.path)
