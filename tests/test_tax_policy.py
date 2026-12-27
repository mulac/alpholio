"""The same civil day and schedule must apply across UK tax reports."""

import unittest
from datetime import date, datetime

from alpholio import dividends, planning, tax_cgt, tax_pack, uk_tax


class TaxPolicyTests(unittest.TestCase):
    def test_london_boundary_preserves_civil_dates(self):
        for value, expected in (
            (datetime.fromisoformat("2026-04-05T23:30:00+00:00"), "2026/27"),
            ("2026-04-05T23:30:00Z", "2026/27"),
            ("2026-04-05", "2025/26"),
            (date(2026, 4, 5), "2025/26"),
        ):
            self.assertEqual(tax_pack.uk_tax_year_for_date(value), expected)
            self.assertEqual(tax_cgt.tax_year_label(value), expected)
            self.assertEqual(dividends.tax_year_label(value), expected)
            self.assertEqual(planning.uk_tax_year(value)[2], expected)

    def test_verified_schedules_are_shared(self):
        for label, schedule in uk_tax.SCHEDULES.items():
            year = tax_pack.parse_uk_tax_year(label)
            self.assertEqual(
                tax_cgt.annual_exempt_amount(label),
                tax_pack.annual_exempt_amount(label),
            )
            self.assertEqual(
                dividends.default_dividend_allowance(year),
                tax_pack.dividend_allowance(label),
            )
            self.assertEqual(
                dividends.default_dividend_rates(year), schedule["dividend_rates"]
            )
            self.assertEqual(tax_cgt.cgt_rates(label), schedule["cgt_rates"])

    def test_unverified_future_tax_year_is_not_projected_as_policy(self):
        with self.assertRaises(tax_pack.TaxPackInputError):
            tax_pack.build_uk_tax_year_pack("2035/36")
