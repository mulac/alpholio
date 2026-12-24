import os
import unittest
from decimal import Decimal
from unittest.mock import patch

from alpholio.replay import CASES, DELTAS, fixture, replay
from trusted.collect import classify, observe


class ReplayTests(unittest.TestCase):
    def test_matrix(self):
        for case in CASES:
            for sign in (-1, 1):
                with self.subTest(case=case, sign=sign):
                    self.assertEqual(classify(*fixture(case, sign)), case)
                    expected = {name: sign * Decimal(DELTAS[label]) / 100
                                for name, label in zip(("total", "investments"), case.split("_"))
                                if label != "EXACT"}
                    self.assertEqual(replay(case, sign), expected)

    def test_no_arbitrary_input(self):
        with self.assertRaises(ValueError):
            fixture("untrusted")

    @patch.dict(os.environ, KEY="fake", SECRET="dummy")
    @patch("trusted.collect.HTTPSConnection")
    def test_fixed_requests(self, client):
        conn = client.return_value
        response = conn.getresponse.return_value
        response.status = 200
        response.read.side_effect = fixture("SMALL_GAP")
        self.assertEqual(observe(), "SMALL_GAP")
        client.assert_called_once_with("live.trading212.com", timeout=15)
        self.assertEqual([item.args for item in conn.request.call_args_list],
                         [("GET", "/api/v0/equity/account/summary"),
                          ("GET", "/api/v0/equity/positions")])
        conn.close.assert_called_once()

    @patch("trusted.collect.HTTPSConnection")
    def test_reject_redirects_and_private_errors(self, client):
        for status, expected in [(302, "HTTP"), (401, "AUTH"), (403, "AUTH"),
                                 (429, "RATE_LIMIT"), (200, "SCHEMA")]:
            with patch.dict(os.environ, KEY="fake", SECRET="dummy"):
                response = client.return_value.getresponse.return_value
                response.status = status
                response.read.return_value = b"private"
                self.assertEqual(observe(), expected)

    @patch.dict(os.environ, KEY="fake", SECRET="dummy")
    @patch("trusted.collect.fetch", side_effect=RuntimeError("private"))
    def test_no_error_details(self, fetch):
        self.assertEqual(observe(), "NETWORK")
