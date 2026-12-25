import json
import tempfile
import unittest
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from unittest.mock import Mock
from urllib.parse import parse_qs

import httpx

from alpholio.custodians.monzo import Monzo, MonzoError, iso, transaction
from alpholio.custodians.monzo_auth import Tokens, callback_code
from alpholio.database import connect
from alpholio.portfolio.management import differences, sync

NOW = datetime(2026, 1, 5, tzinfo=UTC)
TX = dict(id="one", account_id="a", created=iso(NOW - timedelta(days=1)), currency="GBP",
          amount=-101, description="Coffee", category="eating_out", settled="")


class MonzoTests(unittest.TestCase):
    def setUp(self):
        self.db = connect(":memory:")
        self.addCleanup(self.db.close)
        self.rows = [TX.copy()]
        self.accounts = [dict(id="a", created=iso(NOW - timedelta(days=365)), type="uk_retail")]
        self.pages = []
        self.tokens = Mock()
        self.tokens.access.return_value = "test-access"
        self.provider = Monzo("personal", self.tokens, backfill=True, transport=httpx.MockTransport(self.handle),
                              clock=lambda: NOW)

    def handle(self, request):
        self.assertEqual(request.method, "GET")
        self.assertEqual(request.url.host, "api.monzo.com")
        self.assertEqual(request.headers["Authorization"], "Bearer test-access")
        query = request.url.params
        path = request.url.path
        if path == "/accounts":
            result = dict(accounts=self.accounts)
        elif path == "/balance":
            self.assertEqual(query["account_id"], "a")
            result = dict(currency="GBP", balance=-12, total_balance=988)
        elif path == "/pots":
            self.assertEqual(query["current_account_id"], "a")
            result = dict(pots=[dict(id="p", name="Saving", balance=1000, currency="GBP"),
                                dict(id="gone", deleted=True)])
        else:
            self.assertEqual(path, "/transactions")
            left, right = (datetime.fromisoformat(query[k]) for k in ("since", "before"))
            self.pages.append((left, right))
            rows = [r for r in self.rows if left < datetime.fromisoformat(r["created"]) < right]
            result = dict(transactions=rows[::-1][:int(query["limit"])])
        return httpx.Response(200, json=result)

    def test_lifecycle_and_cash(self):
        self.rows += [dict(TX, id="two", scheme="uk_pot", settled=iso(NOW)),
                      dict(TX, id="three", decline_reason="declined")]
        batch = sync(self.db, self.provider)
        self.assertEqual(differences(batch.snapshot), {})
        self.assertEqual(batch.snapshot.total, Decimal("9.88"))
        self.assertEqual(self.db.execute("SELECT kind FROM posted_events").fetchall(),
                         [("pot_transfer",)])
        self.assertEqual(self.db.execute("SELECT amount FROM current_balance_parts "
                                         "WHERE component='current'").fetchone(), ("-0.12",))
        self.provider.backfill = False
        self.rows[0].update(settled=iso(NOW), amount=-122)
        sync(self.db, self.provider)
        sync(self.db, self.provider)
        self.assertEqual(self.db.execute("SELECT amount,description FROM posted_events "
                                         "WHERE kind='bank_transaction'").fetchall(),
                         [("-1.22", "Coffee")])
        self.rows[0].update(reversed=True)
        sync(self.db, self.provider)
        self.assertEqual(self.db.execute("SELECT count(*) FROM posted_events").fetchone(), (1,))
        self.assertEqual(self.db.execute("SELECT count(*) FROM events").fetchone(), (3,))
        self.assertEqual(self.db.execute("SELECT count(distinct digest) FROM run_sources JOIN source_records USING(digest) "
                                         "WHERE name LIKE 'transactions/%' AND payload LIKE '%Coffee%'").fetchone(), (3,))
        self.assertFalse(any("test-access" in r[0] for r in self.db.execute(
            "SELECT payload FROM source_records")))

    def test_split_windows_ties_and_full_backfill(self):
        self.rows = [dict(TX, id=str(i), created=iso(NOW - timedelta(days=364, seconds=i//2)))
                     for i in range(250)]
        batch = sync(self.db, self.provider)
        self.assertEqual(len(batch.events), 250)
        self.assertGreater(len(self.pages), 5)
        self.assertTrue(all(b-a < timedelta(days=90) for a,b in self.pages))

    def test_gap_and_unsplittable_page_fail_closed(self):
        self.provider.backfill = False
        with self.assertRaises(MonzoError):
            self.provider.sync(None)
        with self.assertRaises(MonzoError):
            self.provider.sync(iso(NOW - timedelta(days=92)))
        self.provider.backfill = True
        self.rows = [dict(TX, id=str(i)) for i in range(100)]
        with self.assertRaises(MonzoError):
            sync(self.db, self.provider)
        self.assertEqual(self.db.execute("SELECT count(*) FROM accounts").fetchone(), (0,))

    def test_id_currency_and_status(self):
        self.accounts.append(dict(self.accounts[0], id="b"))
        with self.assertRaises(MonzoError):
            self.provider.sync(None)
        self.provider.account_id = "a"
        sync(self.db, self.provider)
        for changes in (dict(currency="USD"), dict(amount=10.4), dict(account_id="b")):
            with self.assertRaises(MonzoError):
                transaction(dict(TX, **changes), "a")
        self.assertEqual(transaction(dict(TX, metadata={"pot_id": "p"}), "a").kind, "pot_transfer")

    def test_refresh_on_unauthorised_once(self):
        requests = []

        def handler(request):
            requests.append(request)
            return httpx.Response(401, text="sensitive")

        self.provider.transport = httpx.MockTransport(handler)
        with self.assertRaises(MonzoError) as ctx:
            sync(self.db, self.provider)
        self.assertNotIn("sensitive", str(ctx.exception))
        self.assertEqual(len(requests), 2)
        self.tokens.access.assert_any_call(rejected="test-access")

    def test_expired_history_does_not_advance(self):
        self.provider.history_deadline = 0
        with self.assertRaises(MonzoError):
            sync(self.db, self.provider)
        self.assertEqual(self.db.execute("SELECT count(*) FROM accounts").fetchone(), (0,))

    def test_callback_validation(self):
        self.assertEqual(callback_code("/callback?state=a&code=b", "a"), "b")
        for path in ("/callback?state=x&code=b", "/callback?state=a&code=b&code=c",
                     "/callback?state=a&code=b&error=denied", "/other?state=a&code=b"):
            self.assertIsNone(callback_code(path, "a"))

    def test_rotating_tokens_and_permissions(self):
        calls = []

        def handler(request):
            self.assertEqual(str(request.url), "https://api.monzo.com/oauth2/token")
            calls.append(parse_qs(request.content.decode()))
            return httpx.Response(200, json=dict(access_token=f"a{len(calls)}",
                                                 refresh_token=f"r{len(calls)}", expires_in=3600))

        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "oauth.json"
            tokens = Tokens(path, "client", "secret", transport=httpx.MockTransport(handler))
            self.assertEqual(tokens.access(code="code"), "a1")
            self.assertEqual(tokens.access(), "a1")
            self.assertEqual(tokens.access(rejected="a1"), "a2")
            self.assertEqual(tokens.access(rejected="a1"), "a2")
            self.assertEqual(calls[1]["refresh_token"], ["r1"])
            self.assertEqual(len(calls), 2)
            self.assertEqual(json.loads(path.read_text())["refresh_token"], "r2")
            self.assertNotIn("secret", path.read_text())
            self.assertEqual(path.stat().st_mode & 0o777, 0o600)
            path.chmod(0o644)
            with self.assertRaises(MonzoError):
                tokens.access()
