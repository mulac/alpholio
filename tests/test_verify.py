import io
import unittest
from contextlib import redirect_stdout
from unittest.mock import patch

from alpholio.verify import verify


class VerifyTests(unittest.TestCase):
    def test_missing_secret(self):
        with self.assertRaisesRegex(SystemExit, "Missing account or credentials"):
            verify("isa", "test", "")

    @patch("alpholio.verify.sync", side_effect=ValueError("private payload"))
    def test_error_is_redacted(self, sync):
        with self.assertRaises(SystemExit) as error:
            verify("invest", "test", "secret")
        self.assertEqual(str(error.exception), "Response validation or ingestion failed")
        self.assertTrue(error.exception.__suppress_context__)

    @patch("alpholio.verify.sync")
    @patch("alpholio.verify.differences")
    def test_output_is_redacted(self, differences, sync):
        differences.return_value = {"total": 12345}
        with self.assertRaises(SystemExit) as error:
            verify("isa", "test", "secret")
        self.assertNotIn("12345", str(error.exception))
        differences.return_value = {}
        with redirect_stdout(io.StringIO()) as output:
            verify("isa", "test", "secret")
        self.assertEqual(output.getvalue().strip(),
                         "Summary, positions, ingestion and reconciliation passed")
