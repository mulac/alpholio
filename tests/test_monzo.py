import json
import tempfile
import unittest
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from unittest.mock import Mock
from urllib.parse import parse_qs, urlsplit

import httpx

from alpholio.custodians import monzo as m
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

    def test_both_clients_replay_one_ledger_identity(self):
        from alpholio.core.models import Batch
        from alpholio.ledger import cash_flows

        self.rows = [dict(TX, settled=iso(NOW)), dict(TX, id="two", decline_reason="declined")]
        sync(self.db, self.provider)
        typed = Mock(provider="monzo", label="personal")
        typed.sync.return_value = Batch(
            account="a", raw={"test": "{}"},
            events=tuple(e.ledger_event() for e in m.normalize_transactions(self.rows, "a")),
        )
        sync(self.db, typed)
        self.assertEqual([r["external_id"] for r in cash_flows(self.db)], ["tx:one"])
        self.assertEqual([r["status"] for r in cash_flows(self.db, posted_only=False)],
                         ["posted", "declined"])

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


# --- Standalone Monzo custodian adapter tests (offline, synthetic data only) ---

ADAPTER_NOW = datetime(2026, 6, 1, 12, 0, tzinfo=UTC)
ACC = "acc_test_0001"


def ts(dt):
    return m.iso(dt)


def tx(tx_id, created, amount=-100, **kw):
    row = dict(id=tx_id, account_id=ACC, created=ts(created), currency="GBP", amount=amount,
               description="Example", category="general", settled=ts(created + timedelta(days=1)),
               scheme="mastercard", metadata={}, notes="")
    row.update(kw)
    return row


class FakeMonzo:
    def __init__(self):
        self.rows = []
        self.requests = []
        self.overrides = {}
        self.accounts = [
            dict(id=ACC, description="Personal", type="uk_retail", closed=False,
                 created=ts(ADAPTER_NOW - timedelta(days=400)), currency="GBP",
                 owners=[dict(user_id="user_test")]),
            dict(id="acc_old", type="uk_retail", closed=True, created=ts(ADAPTER_NOW)),
        ]
        self.pots = [
            dict(id="pot_a", name="Holiday", balance=12345, currency="GBP", deleted=False),
            dict(id="pot_b", name="Old", balance=0, currency="GBP", deleted=True),
        ]

    def __call__(self, request):
        self.requests.append(request)
        path = request.url.path
        if path in self.overrides:
            result = self.overrides[path](request)
            if result is not None:
                return result
        if path == "/oauth2/token":
            form = parse_qs(request.content.decode())
            if form.get("code") == ["bad"]:
                return httpx.Response(400, json=dict(error="invalid_grant"))
            return httpx.Response(200, json=dict(access_token="synthetic-access",
                                                 refresh_token="synthetic-refresh",
                                                 expires_in=21600, token_type="Bearer",
                                                 user_id="user_test"))
        assert request.headers["Authorization"] == "Bearer synthetic-access"
        q = request.url.params
        if path == "/accounts":
            return httpx.Response(200, json=dict(accounts=self.accounts))
        if path == "/balance":
            return httpx.Response(200, json=dict(balance=5001, total_balance=17346,
                                                 currency="GBP", spend_today=-250))
        if path == "/pots":
            return httpx.Response(200, json=dict(pots=self.pots))
        assert path == "/transactions"
        rows = sorted(self.rows, key=lambda r: (r["created"], r["id"]))
        since = q.get("since")
        if since:
            if since.startswith("tx_"):
                ids = [r["id"] for r in rows]
                rows = rows[ids.index(since) + 1:] if since in ids else rows
            else:
                start = datetime.fromisoformat(since)
                rows = [r for r in rows if datetime.fromisoformat(r["created"]) > start]
        if q.get("before"):
            end = datetime.fromisoformat(q["before"])
            rows = [r for r in rows if datetime.fromisoformat(r["created"]) < end]
        return httpx.Response(200, json=dict(transactions=rows[: int(q["limit"])]))


class Base(unittest.TestCase):
    def setUp(self):
        self.api = FakeMonzo()
        self.sleeps = []
        self.client = m.MonzoCustodian("synthetic-access", transport=httpx.MockTransport(self.api),
                                       clock=lambda: ADAPTER_NOW, sleep=self.sleeps.append)



class OAuthTests(unittest.TestCase):
    def setUp(self):
        self.api = FakeMonzo()
        self.transport = httpx.MockTransport(self.api)

    def test_authorize_url_contains_state_and_code_response(self):
        url = m.build_authorize_url("client_test", "https://example.test/callback", "nonce-123")
        parts = urlsplit(url)
        self.assertEqual((parts.scheme, parts.netloc), ("https", "auth.monzo.com"))
        q = parse_qs(parts.query)
        self.assertEqual(q, {"client_id": ["client_test"],
                             "redirect_uri": ["https://example.test/callback"],
                             "response_type": ["code"], "state": ["nonce-123"]})

    def test_authorize_url_requires_state(self):
        with self.assertRaises(ValueError):
            m.build_authorize_url("client_test", "https://example.test/callback", "")

    def test_exchange_authorization_code(self):
        tokens = m.exchange_authorization_code("client_test", "secret_test",
                                               "https://example.test/callback", "code_test",
                                               transport=self.transport)
        self.assertEqual(tokens.access_token, "synthetic-access")
        self.assertEqual(tokens.refresh_token, "synthetic-refresh")
        self.assertEqual(tokens.expires_in, 21600)
        self.assertEqual(tokens.expires_at(ADAPTER_NOW), ADAPTER_NOW + timedelta(hours=6))
        self.assertNotIn("synthetic", repr(tokens))
        request = self.api.requests[-1]
        self.assertEqual(request.method, "POST")
        self.assertEqual(str(request.url), "https://api.monzo.com/oauth2/token")
        form = parse_qs(request.content.decode())
        self.assertEqual(form["grant_type"], ["authorization_code"])
        self.assertEqual(form["code"], ["code_test"])
        self.assertEqual(form["redirect_uri"], ["https://example.test/callback"])

    def test_exchange_failure_is_auth_error_without_secrets(self):
        with self.assertRaises(m.MonzoAuthError) as ctx:
            m.exchange_authorization_code("client_test", "secret_test",
                                          "https://example.test/callback", "bad",
                                          transport=self.transport)
        self.assertEqual(ctx.exception.status_code, 400)
        self.assertEqual(ctx.exception.code, "invalid_grant")
        self.assertNotIn("secret_test", str(ctx.exception))
        self.assertIsInstance(ctx.exception, m.MonzoError)

    def test_refresh_access_token_rotates(self):
        tokens = m.refresh_access_token("client_test", "secret_test", "refresh_old",
                                        transport=self.transport)
        self.assertEqual(tokens.refresh_token, "synthetic-refresh")
        form = parse_qs(self.api.requests[-1].content.decode())
        self.assertEqual(form["grant_type"], ["refresh_token"])
        self.assertEqual(form["refresh_token"], ["refresh_old"])

    def test_refresh_rejected_raises_auth_error(self):
        self.api.overrides["/oauth2/token"] = lambda r: httpx.Response(
            401, json=dict(error="invalid_grant"))
        with self.assertRaises(m.MonzoAuthError):
            m.refresh_access_token("client_test", "secret_test", "refresh_old",
                                   transport=self.transport)

    def test_token_endpoint_rate_limit(self):
        self.api.overrides["/oauth2/token"] = lambda r: httpx.Response(429)
        with self.assertRaises(m.MonzoRateLimitError):
            m.refresh_access_token("c", "s", "r", transport=self.transport)


class ErrorHandlingTests(Base):
    def test_401_raises_auth_error(self):
        self.api.overrides["/accounts"] = lambda r: httpx.Response(
            401, json=dict(code="unauthorized.bad_access_token", message="secret-body"))
        with self.assertRaises(m.MonzoAuthError) as ctx:
            self.client.list_accounts()
        self.assertEqual(ctx.exception.status_code, 401)
        self.assertNotIn("secret-body", str(ctx.exception))
        self.assertNotIn("synthetic-access", str(ctx.exception))

    def test_401_refreshes_once_when_refresh_supplied(self):
        calls = []

        def handler(request):
            calls.append(request.headers["Authorization"])
            if len(calls) == 1:
                return httpx.Response(401, json=dict(code="unauthorized.bad_access_token"))
            return httpx.Response(200, json=dict(accounts=[]))

        client = m.MonzoCustodian("stale", transport=httpx.MockTransport(handler),
                                  refresh=lambda: "fresh", clock=lambda: ADAPTER_NOW)
        self.assertEqual(client.list_accounts(), ())
        self.assertEqual(calls, ["Bearer stale", "Bearer fresh"])

    def test_403_on_accounts_requires_approval(self):
        self.api.overrides["/accounts"] = lambda r: httpx.Response(
            403, json=dict(code="forbidden.verification_required"))
        with self.assertRaises(m.MonzoSCARequiredError) as ctx:
            self.client.list_accounts()
        self.assertIn("Approve access in your Monzo app", str(ctx.exception))

    def test_403_insufficient_permissions_on_old_history_is_sca(self):
        self.api.overrides["/transactions"] = lambda r: httpx.Response(
            403, json=dict(code="forbidden.insufficient_permissions",
                           message="Insufficient permissions"))
        with self.assertRaises(m.MonzoSCARequiredError) as ctx:
            self.client.list_transactions(ACC, since=ADAPTER_NOW - timedelta(days=200))
        self.assertIn("90 days", str(ctx.exception))
        self.assertIn("89 days", str(ctx.exception))
        self.assertEqual(ctx.exception.code, "forbidden.insufficient_permissions")

    def test_sync_clamps_to_89_days_by_default(self):
        seen = []

        def record(request):
            seen.append(datetime.fromisoformat(request.url.params["since"]))
            return None

        self.api.overrides["/transactions"] = record
        result = self.client.sync_account(since=ADAPTER_NOW - timedelta(days=300))
        self.assertTrue(result.history_clamped)
        self.assertEqual(result.since, ADAPTER_NOW - timedelta(days=89))
        self.assertTrue(all(s >= ADAPTER_NOW - timedelta(days=89, milliseconds=1) for s in seen))

    def test_full_history_backfill_surfaces_sca_error(self):
        def deny_old(request):
            since = datetime.fromisoformat(request.url.params["since"])
            if since < ADAPTER_NOW - timedelta(days=90):
                return httpx.Response(403, json=dict(code="forbidden.insufficient_permissions"))
            return None

        self.api.overrides["/transactions"] = deny_old
        with self.assertRaises(m.MonzoSCARequiredError):
            self.client.sync_account(since=ADAPTER_NOW - timedelta(days=300), clamp_history=False)
        result = self.client.sync_account(since=ADAPTER_NOW - timedelta(days=300))
        self.assertEqual(result.events, ())

    def test_clamp_helper(self):
        self.assertEqual(m.clamp_since_for_refresh(None, ADAPTER_NOW), ADAPTER_NOW - timedelta(days=89))
        self.assertEqual(m.clamp_since_for_refresh(ADAPTER_NOW - timedelta(days=365), ADAPTER_NOW),
                         ADAPTER_NOW - timedelta(days=89))
        recent = ADAPTER_NOW - timedelta(days=3)
        self.assertEqual(m.clamp_since_for_refresh(recent, ADAPTER_NOW), recent)
        with self.assertRaises(ValueError):
            m.clamp_since_for_refresh(datetime(2026, 1, 1), ADAPTER_NOW)

    def test_429_retries_with_retry_after_then_succeeds(self):
        attempts = []

        def limited(request):
            attempts.append(1)
            if len(attempts) < 3:
                return httpx.Response(429, headers={"Retry-After": "2"})
            return None

        self.api.overrides["/balance"] = limited
        self.assertEqual(self.client.get_balance(ACC).balance, Decimal("50.01"))
        self.assertEqual(self.sleeps, [2.0, 2.0])

    def test_429_exhausted_raises_rate_limit(self):
        self.api.overrides["/balance"] = lambda r: httpx.Response(
            429, headers={"Retry-After": "7"})
        with self.assertRaises(m.MonzoRateLimitError) as ctx:
            self.client.get_balance(ACC)
        self.assertEqual(ctx.exception.retry_after, 7.0)
        self.assertEqual(len(self.sleeps), 4)

    def test_500_raises_api_error(self):
        self.api.overrides["/pots"] = lambda r: httpx.Response(418)
        with self.assertRaises(m.MonzoAPIError) as ctx:
            self.client.list_pots(ACC)
        self.assertEqual(ctx.exception.status_code, 418)
        self.assertNotIsInstance(ctx.exception, m.MonzoRateLimitError)


class AccountsBalancePotsTests(Base):
    def test_list_accounts_skips_closed_by_default(self):
        accounts = self.client.list_accounts()
        self.assertEqual([a.id for a in accounts], [ACC])
        self.assertTrue(accounts[0].is_uk_current)
        self.assertEqual(accounts[0].owners, ("user_test",))
        self.assertEqual(accounts[0].created, ADAPTER_NOW - timedelta(days=400))
        self.assertEqual(len(self.client.list_accounts(include_closed=True)), 2)

    def test_balance_decimal_gbp(self):
        balance = self.client.get_balance(ACC)
        self.assertEqual(balance.balance, Decimal("50.01"))
        self.assertEqual(balance.total_balance, Decimal("173.46"))
        self.assertEqual(balance.pots_balance, Decimal("123.45"))
        self.assertEqual(balance.spend_today, Decimal("-2.50"))
        self.assertIsInstance(balance.balance, Decimal)

    def test_balance_rejects_float_minor_units(self):
        self.api.overrides["/balance"] = lambda r: httpx.Response(
            200, json=dict(balance=10.5, total_balance=10, currency="GBP"))
        with self.assertRaises(m.MonzoAPIError):
            self.client.get_balance(ACC)

    def test_pots_filter_deleted_and_convert(self):
        pots = self.client.list_pots(ACC)
        self.assertEqual([(p.id, p.balance) for p in pots], [("pot_a", Decimal("123.45"))])
        all_pots = self.client.list_pots(ACC, include_deleted=True)
        self.assertEqual([p.deleted for p in all_pots], [False, True])
        self.assertEqual(self.api.requests[-1].url.params["current_account_id"], ACC)

    def test_minor_unit_conversion_exact(self):
        self.assertEqual(m.minor_to_decimal(-1), Decimal("-0.01"))
        self.assertEqual(m.minor_to_decimal(123456789), Decimal("1234567.89"))
        self.assertEqual(m.minor_to_decimal(-1500, "JPY"), Decimal("-1500"))
        self.assertEqual(str(m.minor_to_decimal(10)), "0.10")


class PaginationTests(Base):
    def test_multi_page_saturated_windows_and_ties(self):
        rows = []
        for i in range(450):
            created = ADAPTER_NOW - timedelta(days=150) + timedelta(hours=i * 8)
            rows.append(tx(f"tx_{i:04d}", created))
        # Tied timestamps across a page boundary.
        tie = ADAPTER_NOW - timedelta(days=20)
        rows += [tx(f"tx_tie_{i}", tie) for i in range(5)]
        self.api.rows = rows[::-1]
        events = self.client.list_transactions(ACC, since=ADAPTER_NOW - timedelta(days=160))
        ids = [e.transaction_id for e in events]
        self.assertEqual(len(ids), 455)
        self.assertEqual(len(set(ids)), 455)
        self.assertEqual(events, tuple(sorted(events, key=lambda e: (e.occurred_at, e.external_id))))
        pages = [r for r in self.api.requests if r.url.path == "/transactions"]
        self.assertGreater(len(pages), 5)

    def test_long_range_is_chunked_into_89_day_windows(self):
        self.api.rows = [tx(f"tx_{i}", ADAPTER_NOW - timedelta(days=d))
                         for i, d in enumerate((5, 100, 200, 300))]
        events = self.client.list_transactions(ACC, since=ADAPTER_NOW - timedelta(days=350))
        self.assertEqual(len(events), 4)
        for request in self.api.requests:
            q = request.url.params
            span = datetime.fromisoformat(q["before"]) - datetime.fromisoformat(q["since"])
            self.assertLessEqual(span, timedelta(days=89, milliseconds=1))

    def test_cursor_pagination_by_transaction_id(self):
        self.api.rows = [tx(f"tx_{i:04d}", ADAPTER_NOW - timedelta(days=30) + timedelta(hours=i))
                         for i in range(230)]
        all_pots = self.client.list_transactions(ACC, limit=100)
        self.assertEqual(len(all_pots), 230)
        after = self.client.list_transactions(ACC, since="tx_0199", limit=100)
        self.assertEqual([e.transaction_id for e in after][0], "tx_0200")
        self.assertEqual(len(after), 30)

    def test_before_bound_and_empty_range(self):
        self.api.rows = [tx("tx_a", ADAPTER_NOW - timedelta(days=3)), tx("tx_b", ADAPTER_NOW - timedelta(days=1))]
        events = self.client.list_transactions(ACC, since=ADAPTER_NOW - timedelta(days=5),
                                               before=ADAPTER_NOW - timedelta(days=2))
        self.assertEqual([e.transaction_id for e in events], ["tx_a"])
        self.assertEqual(self.client.list_transactions(ACC, since=ADAPTER_NOW, before=ADAPTER_NOW), ())

    def test_idempotent_repeated_listing(self):
        self.api.rows = [tx(f"tx_{i:04d}", ADAPTER_NOW - timedelta(days=100) + timedelta(hours=i * 9))
                         for i in range(260)]
        first = self.client.list_transactions(ACC, since=ADAPTER_NOW - timedelta(days=120))
        self.api.rows = self.api.rows[::-1]
        second = self.client.list_transactions(ACC, since=ADAPTER_NOW - timedelta(days=120))
        self.assertEqual(first, second)
        self.assertEqual(len({e.external_id for e in first}), len(first))

    def test_unsplittable_page_fails_closed(self):
        stamp = ADAPTER_NOW - timedelta(days=1)
        self.api.rows = [tx(f"tx_{i}", stamp) for i in range(100)]
        with self.assertRaises(m.MonzoAPIError):
            self.client.list_transactions(ACC, since=stamp - timedelta(milliseconds=1),
                                          before=stamp + timedelta(milliseconds=1))

    def test_invalid_limit(self):
        for limit in (0, 101):
            with self.assertRaises(ValueError):
                self.client.list_transactions(ACC, limit=limit)


class NormalisationTests(Base):
    def test_declined_retained_and_pending_flagged_or_filtered(self):
        self.api.rows = [
            tx("tx_ok", ADAPTER_NOW - timedelta(days=2)),
            tx("tx_declined", ADAPTER_NOW - timedelta(days=2), decline_reason="INSUFFICIENT_FUNDS"),
            tx("tx_pending", ADAPTER_NOW - timedelta(days=1), settled=""),
            tx("tx_reversed", ADAPTER_NOW - timedelta(days=1), reversed=True),
        ]
        events = self.client.list_transactions(ACC, since=ADAPTER_NOW - timedelta(days=5))
        self.assertEqual({e.transaction_id: e.status for e in events},
                         {"tx_ok": "posted", "tx_declined": "declined", "tx_pending": "pending", "tx_reversed": "reversed"})
        pending = next(e for e in events if e.transaction_id == "tx_pending")
        self.assertTrue(pending.pending)
        settled_only = self.client.list_transactions(ACC, since=ADAPTER_NOW - timedelta(days=5),
                                                     include_pending=False)
        self.assertNotIn("tx_pending", [e.transaction_id for e in settled_only])

    def test_pot_transfer_marked_internal(self):
        self.api.rows = [
            tx("tx_pot", ADAPTER_NOW - timedelta(days=1), amount=-5000, scheme="uk_pot",
               metadata=dict(pot_id="pot_a"), description="pot_a"),
            tx("tx_pot2", ADAPTER_NOW - timedelta(days=1), amount=2500, scheme="uk_retail_pot"),
        ]
        events = {e.transaction_id: e for e in
                  self.client.list_transactions(ACC, since=ADAPTER_NOW - timedelta(days=5))}
        self.assertEqual(events["tx_pot"].kind, "pot_transfer")
        self.assertTrue(events["tx_pot"].internal_pot_transfer)
        self.assertEqual(events["tx_pot"].pot_id, "pot_a")
        self.assertEqual(events["tx_pot"].amount, Decimal("-50.00"))
        self.assertEqual(events["tx_pot"].scheme, "uk_pot")

    def test_faster_payments_outbound_to_broker(self):
        self.api.rows = [tx(
            "tx_t212", ADAPTER_NOW - timedelta(days=1), amount=-25000,
            scheme="payport_faster_payments", description="Trading 212",
            counterparty=dict(name="Trading 212 UK Ltd", sort_code="000000",
                              account_number="00000000"),
            notes="ISA top up")]
        (event,) = self.client.list_transactions(ACC, since=ADAPTER_NOW - timedelta(days=5))
        self.assertEqual(event.external_id, "tx:tx_t212")
        self.assertEqual(event.scheme, "payport_faster_payments")
        self.assertEqual(event.counterparty, "Trading 212 UK Ltd")
        details = event.counterparty_details
        assert details is not None
        self.assertEqual(details.sort_code, "000000")
        self.assertEqual(details.account_number, "00000000")
        self.assertEqual(event.reference, "ISA top up")
        self.assertEqual(event.amount, Decimal("-250.00"))
        self.assertEqual(event.direction, "out")
        self.assertEqual(event.kind, "bank_transaction")

    def test_inbound_broker_withdrawal_bacs(self):
        self.api.rows = [tx(
            "tx_ibkr", ADAPTER_NOW - timedelta(days=1), amount=100000, scheme="bacs",
            description="INTERACTIVE BROKERS", is_load=True,
            counterparty=dict(name="Interactive Brokers"),
            metadata=dict(reference="U0000000"))]
        (event,) = self.client.list_transactions(ACC, since=ADAPTER_NOW - timedelta(days=5))
        self.assertEqual(event.scheme, "bacs")
        self.assertEqual(event.counterparty, "Interactive Brokers")
        self.assertEqual(event.reference, "U0000000")
        self.assertEqual(event.amount, Decimal("1000.00"))
        self.assertEqual(event.direction, "in")
        self.assertTrue(event.is_load)

    def test_foreign_currency_card_spend(self):
        self.api.rows = [tx(
            "tx_eur", ADAPTER_NOW - timedelta(days=1), amount=-875, scheme="mastercard",
            local_amount=-1000, local_currency="EUR",
            merchant=dict(id="merch_test", name="Cafe Example")),
            tx("tx_jpy", ADAPTER_NOW - timedelta(days=1), amount=-520, local_amount=-1000,
               local_currency="JPY"),
            tx("tx_gbp", ADAPTER_NOW - timedelta(days=1), amount=-300, local_amount=-300,
               local_currency="GBP")]
        events = {e.transaction_id: e for e in
                  self.client.list_transactions(ACC, since=ADAPTER_NOW - timedelta(days=5))}
        eur = events["tx_eur"]
        self.assertEqual(eur.amount, Decimal("-8.75"))
        self.assertEqual(eur.currency, "GBP")
        self.assertEqual(eur.local_amount, Decimal("-10.00"))
        self.assertEqual(eur.local_currency, "EUR")
        self.assertEqual(eur.counterparty, "Cafe Example")
        eur_details = eur.counterparty_details
        assert eur_details is not None
        self.assertEqual(eur_details.merchant_id, "merch_test")
        self.assertEqual(events["tx_jpy"].local_amount, Decimal("-1000"))
        self.assertIsNone(events["tx_gbp"].local_currency)
        self.assertIsNone(events["tx_gbp"].local_amount)

    def test_rejects_other_account_or_currency(self):
        with self.assertRaises(m.MonzoAPIError):
            m.normalize_transaction(tx("tx_x", ADAPTER_NOW, account_id="acc_other"), ACC)
        with self.assertRaises(m.MonzoAPIError):
            m.normalize_transaction(tx("tx_x", ADAPTER_NOW, currency="USD"), ACC)

    def test_normalize_dedupes(self):
        row = tx("tx_dup", ADAPTER_NOW - timedelta(days=1))
        self.assertEqual(len(m.normalize_transactions([row, dict(row)], ACC)), 1)


class SyncAccountTests(Base):
    def test_sync_account_snapshot_and_events(self):
        self.api.rows = [
            tx("tx_1", ADAPTER_NOW - timedelta(days=10), amount=-1234),
            tx("tx_2", ADAPTER_NOW - timedelta(days=9), decline_reason="OTHER"),
            tx("tx_3", ADAPTER_NOW - timedelta(days=8), settled=""),
            tx("tx_old", ADAPTER_NOW - timedelta(days=120)),
        ]
        result = self.client.sync_account()
        self.assertEqual(result.account.id, ACC)
        self.assertEqual([e.transaction_id for e in result.events], ["tx_1", "tx_2", "tx_3"])
        self.assertEqual(result.skipped_pending, 0)
        snapshot = result.snapshot()
        self.assertEqual(snapshot.total, Decimal("173.46"))
        self.assertEqual([(p.component, p.amount) for p in snapshot.parts],
                         [("current", Decimal("50.01")), ("pot_a", Decimal("123.45"))])
        self.assertEqual([e.transaction_id for e in result.posted_events()], ["tx_1"])
        filtered = self.client.sync_account(ACC, include_pending=False)
        self.assertEqual(filtered.skipped_pending, 1)
        self.assertEqual([e.transaction_id for e in filtered.events], ["tx_1", "tx_2"])

    def test_sync_full_history_from_account_creation(self):
        self.api.rows = [tx("tx_old", ADAPTER_NOW - timedelta(days=300))]
        result = self.client.sync_account(clamp_history=False)
        self.assertEqual(result.since, ADAPTER_NOW - timedelta(days=400))
        self.assertFalse(result.history_clamped)
        self.assertEqual([e.transaction_id for e in result.events], ["tx_old"])

    def test_sync_requires_single_account(self):
        self.api.accounts.append(dict(id="acc_joint", type="uk_retail_joint", closed=False,
                                      created=ts(ADAPTER_NOW - timedelta(days=10))))
        with self.assertRaises(m.MonzoAPIError):
            self.client.sync_account()
        self.assertEqual(self.client.sync_account("acc_joint").account.id, "acc_joint")
