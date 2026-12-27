"""Synthetic tests for the UK tax-year summary pack and accountant exports.

All data is invented: fictional assets, providers and accounts only.
"""

import csv
import hashlib
import io
import json
import unittest
from datetime import date, datetime
from decimal import Decimal as D
from typing import Any, cast

from alpholio.tax_pack import (
    DisposalRecord,
    DividendRecord,
    InterestRecord,
    IsaSubscriptionRecord,
    TaxPackInputError,
    annual_exempt_amount,
    build_uk_tax_year_pack,
    canonical_summary_json,
    compute_reconciliation_digest,
    dividend_allowance,
    render_disposals_csv,
    render_dividends_csv,
    render_tax_pack_markdown,
    uk_tax_year_bounds,
    uk_tax_year_for_date,
)


def disposal(
    day: Any,
    proceeds: Any,
    cost: Any,
    *,
    asset: Any = "SYNTH-A",
    wrapper: Any = "gia",
    account: Any = "",
):
    return DisposalRecord(
        **cast(
            Any,
            dict(
                disposal_date=day,
                asset=asset,
                proceeds_gbp=proceeds,
                allowable_costs_gbp=cost,
                wrapper=wrapper,
                account=account,
            ),
        )
    )


def dividend(
    day: Any,
    gross: Any,
    *,
    wht: Any = "0",
    country: Any = "GB",
    wrapper: Any = "gia",
    asset: Any = "SYNTH-A",
    account: Any = "",
):
    return DividendRecord(
        **cast(
            Any,
            dict(
                pay_date=day,
                asset=asset,
                gross_gbp=gross,
                foreign_withholding_tax_gbp=wht,
                country=country,
                wrapper=wrapper,
                account=account,
            ),
        )
    )


def interest(
    day: Any, amount: Any, *, wrapper: Any = "gia", source: Any = "Synthetic Bank"
):
    return InterestRecord(
        **cast(
            Any,
            dict(
                interest_date=day,
                amount_gbp=amount,
                wrapper=wrapper,
                source=source,
            ),
        )
    )


def subscription(day: Any, provider: Any, amount: Any):
    return IsaSubscriptionRecord(
        **cast(
            Any,
            dict(subscription_date=day, provider=provider, amount_gbp=amount),
        )
    )


def sample_pack(tax_band="higher"):
    """A synthetic 2025/26 pack used across several tests."""
    return build_uk_tax_year_pack(
        "2025/26",
        tax_band,
        disposals=[
            disposal("2025-05-01", D("12000.00"), D("8000.00"), asset="SYNTH-A"),
            disposal("2025-09-15", D("3000.00"), D("4500.00"), asset="SYNTH-B"),
            disposal("2026-02-02", D("9000.00"), D("1000.00"), wrapper="isa"),
            disposal("2025-04-05", D("500.00"), D("100.00")),  # 2024/25
            disposal("2026-04-06", D("700.00"), D("100.00")),  # 2026/27
        ],
        dividends=[
            dividend("2025-06-30", D("300.00")),
            dividend("2025-08-01", D("400.00"), wht="60.00", country="US"),
            dividend("2025-11-11", D("200.00"), wht="30.00", country="US"),
            dividend("2026-01-20", D("150.00"), wht="39.38", country="CH"),
            dividend("2025-07-07", D("1000.00"), wrapper="isa", country="US"),
            dividend("2025-03-01", D("50.00")),  # 2024/25
        ],
        interest=[
            interest("2025-05-31", D("420.50")),
            interest("2025-12-31", D("380.25")),
            interest("2026-03-31", D("250.00"), wrapper="isa"),
            interest("2026-04-10", D("99.00")),  # 2026/27
        ],
        isa_subscriptions=[
            subscription("2025-04-06", "Provider One", D("10000.00")),
            subscription("2025-10-01", "Provider Two", D("4500.00")),
            subscription("2026-03-15", "Provider One", D("1500.00")),
            subscription("2025-04-05", "Provider One", D("20000.00")),  # 2024/25
        ],
    )


class TaxYearBoundaryTests(unittest.TestCase):
    def test_boundary_dates(self):
        self.assertEqual(uk_tax_year_for_date(date(2026, 4, 5)), "2025/26")
        self.assertEqual(uk_tax_year_for_date(date(2026, 4, 6)), "2026/27")
        self.assertEqual(uk_tax_year_for_date("2025-04-05"), "2024/25")
        self.assertEqual(uk_tax_year_for_date("2025-04-06"), "2025/26")
        self.assertEqual(uk_tax_year_for_date(datetime(2099, 12, 31, 23)), "2099/00")
        self.assertEqual(uk_tax_year_for_date(date(2000, 1, 1)), "1999/00")

    def test_bounds(self):
        self.assertEqual(
            uk_tax_year_bounds("2025/26"), (date(2025, 4, 6), date(2026, 4, 5))
        )
        self.assertEqual(
            uk_tax_year_bounds("2026/2027"), (date(2026, 4, 6), date(2027, 4, 5))
        )
        self.assertEqual(
            uk_tax_year_bounds("2099/00"), (date(2099, 4, 6), date(2100, 4, 5))
        )

    def test_invalid_labels(self):
        for bad in ["2025/27", "2025-26", "25/26", "2025/", "", "2025/26/1"]:
            with self.subTest(bad=bad), self.assertRaises(TaxPackInputError):
                uk_tax_year_bounds(bad)
        with self.assertRaises(TaxPackInputError):
            uk_tax_year_bounds(cast(Any, 2025))
        with self.assertRaises(TaxPackInputError):
            uk_tax_year_for_date("not a date")

    def test_allowances(self):
        self.assertEqual(annual_exempt_amount("2023/24"), D("6000"))
        self.assertEqual(annual_exempt_amount("2024/25"), D("3000"))
        self.assertEqual(annual_exempt_amount("2026/27"), D("3000"))
        self.assertEqual(dividend_allowance("2023/24"), D("1000"))
        self.assertEqual(dividend_allowance("2025/26"), D("500"))
        with self.assertRaises(TaxPackInputError):
            annual_exempt_amount("2010/11")


class InputValidationTests(unittest.TestCase):
    def test_float_inputs_rejected(self):
        cases = [
            lambda: disposal("2025-05-01", 100.5, D("1")),
            lambda: disposal("2025-05-01", D("1"), 2.5),
            lambda: dividend("2025-05-01", 10.0),
            lambda: dividend("2025-05-01", D("10"), wht=1.5),
            lambda: interest("2025-05-01", 3.25),
            lambda: subscription("2025-05-01", "Provider One", 100.0),
        ]
        for index, case in enumerate(cases):
            with self.subTest(index=index), self.assertRaises(TypeError):
                case()

    def test_invalid_amounts_and_fields(self):
        bad_cases = [
            lambda: disposal("2025-05-01", D("-1"), D("1")),
            lambda: disposal("2025-05-01", D("NaN"), D("1")),
            lambda: disposal("2025-05-01", True, D("1")),
            lambda: disposal("2025-05-01", "abc", D("1")),
            lambda: disposal("2025-05-01", D("1"), D("1"), asset="  "),
            lambda: disposal("2025-05-01", D("1"), D("1"), wrapper="pension"),
            lambda: dividend("2025-05-01", D("10"), wht=D("11")),
            lambda: dividend("2025-05-01", D("10"), country="USA"),
            lambda: interest("not-a-date", D("1")),
            lambda: subscription("2025-05-01", "", D("1")),
        ]
        for index, case in enumerate(bad_cases):
            with self.subTest(index=index), self.assertRaises(ValueError):
                case()

    def test_string_and_int_amounts_become_decimals(self):
        record = disposal("2025-05-01", "100.10", 50)
        self.assertEqual(record.proceeds_gbp, D("100.10"))
        self.assertEqual(record.gain_gbp, D("50.10"))

    def test_builder_rejects_wrong_types_and_band(self):
        with self.assertRaises(TaxPackInputError):
            build_uk_tax_year_pack("2025/26", "top")
        with self.assertRaises(TaxPackInputError):
            build_uk_tax_year_pack("2025/26", disposals=cast(Any, [{"asset": "x"}]))
        with self.assertRaises(TaxPackInputError):
            build_uk_tax_year_pack(
                "2025/26", dividends=cast(Any, [disposal("2025-05-01", D("1"), D("1"))])
            )


class CapitalGainsTests(unittest.TestCase):
    def test_sample_cgt_totals(self):
        cg = sample_pack().capital_gains
        self.assertEqual(cg.disposal_count, 2)
        self.assertEqual(cg.total_proceeds_gbp, D("15000.00"))
        self.assertEqual(cg.total_allowable_costs_gbp, D("12500.00"))
        self.assertEqual(cg.gross_gains_gbp, D("4000.00"))
        self.assertEqual(cg.gross_losses_gbp, D("1500.00"))
        self.assertEqual(cg.net_gain_gbp, D("2500.00"))
        self.assertEqual(cg.annual_exempt_amount_gbp, D("3000"))
        self.assertEqual(cg.taxable_gain_gbp, D("0"))
        self.assertFalse(cg.sa108_reporting_required)
        self.assertEqual(cg.isa_disposal_count, 1)
        self.assertEqual(cg.isa_total_proceeds_gbp, D("9000.00"))
        self.assertEqual(cg.isa_net_gain_gbp, D("8000.00"))

    def test_boundaries_are_inclusive(self):
        pack = build_uk_tax_year_pack(
            "2025/26",
            disposals=[
                disposal("2025-04-06", D("100"), D("50")),
                disposal("2026-04-05", D("100"), D("50")),
                disposal("2025-04-05", D("100"), D("50")),
                disposal("2026-04-06", D("100"), D("50")),
            ],
        )
        self.assertEqual(pack.capital_gains.disposal_count, 2)
        self.assertEqual(pack.excluded_out_of_year.disposals, 2)

    def test_sa108_required_when_net_gain_above_aea(self):
        pack = build_uk_tax_year_pack(
            "2025/26",
            disposals=[disposal("2025-06-01", D("10000"), D("6999.99"))],
        )
        cg = pack.capital_gains
        self.assertEqual(cg.net_gain_gbp, D("3000.01"))
        self.assertEqual(cg.taxable_gain_gbp, D("0.01"))
        self.assertTrue(cg.sa108_reporting_required)
        self.assertIn("annual exempt amount", cg.sa108_reasons[0])

    def test_sa108_not_required_when_net_gain_equals_aea(self):
        pack = build_uk_tax_year_pack(
            "2025/26",
            disposals=[disposal("2025-06-01", D("10000"), D("7000"))],
        )
        self.assertEqual(pack.capital_gains.net_gain_gbp, D("3000"))
        self.assertFalse(pack.capital_gains.sa108_reporting_required)

    def test_sa108_required_when_proceeds_above_50000(self):
        pack = build_uk_tax_year_pack(
            "2025/26",
            disposals=[
                disposal("2025-06-01", D("30000"), D("30000")),
                disposal("2025-07-01", D("20000.01"), D("20000.01")),
            ],
        )
        cg = pack.capital_gains
        self.assertEqual(cg.net_gain_gbp, D("0"))
        self.assertEqual(cg.total_proceeds_gbp, D("50000.01"))
        self.assertTrue(cg.sa108_reporting_required)
        self.assertTrue(any("50000.00" in r for r in cg.sa108_reasons))

        exact = build_uk_tax_year_pack(
            "2025/26",
            disposals=[disposal("2025-06-01", D("50000"), D("50000"))],
        )
        self.assertFalse(exact.capital_gains.sa108_reporting_required)

    def test_isa_proceeds_do_not_trigger_sa108(self):
        pack = build_uk_tax_year_pack(
            "2025/26",
            disposals=[disposal("2025-06-01", D("90000"), D("1000"), wrapper="isa")],
        )
        cg = pack.capital_gains
        self.assertEqual(cg.disposal_count, 0)
        self.assertEqual(cg.total_proceeds_gbp, D("0"))
        self.assertFalse(cg.sa108_reporting_required)
        self.assertEqual(cg.isa_total_proceeds_gbp, D("90000"))

    def test_net_loss_is_noted(self):
        pack = build_uk_tax_year_pack(
            "2025/26",
            disposals=[disposal("2025-06-01", D("1000"), D("2500"))],
        )
        cg = pack.capital_gains
        self.assertEqual(cg.net_gain_gbp, D("-1500"))
        self.assertEqual(cg.gross_losses_gbp, D("1500"))
        self.assertEqual(cg.taxable_gain_gbp, D("0"))
        self.assertFalse(cg.sa108_reporting_required)
        self.assertTrue(any("carried forward" in r for r in cg.sa108_reasons))


class DividendTests(unittest.TestCase):
    def test_sample_dividends(self):
        dv = sample_pack().dividends
        self.assertEqual(dv.uk_count, 1)
        self.assertEqual(dv.uk_gross_gbp, D("300.00"))
        self.assertEqual(dv.foreign_count, 3)
        self.assertEqual(dv.foreign_gross_gbp, D("750.00"))
        self.assertEqual(dv.foreign_withholding_tax_gbp, D("129.38"))
        self.assertEqual(dv.foreign_net_gbp, D("620.62"))
        self.assertEqual(dv.taxable_gross_gbp, D("1050.00"))
        self.assertEqual(dv.dividend_allowance_gbp, D("500"))
        self.assertEqual(dv.allowance_used_gbp, D("500"))
        self.assertEqual(dv.dividends_above_allowance_gbp, D("550.00"))
        self.assertEqual(
            [
                (c.country, c.count, c.gross_gbp, c.net_gbp)
                for c in dv.foreign_by_country
            ],
            [
                ("CH", 1, D("150.00"), D("110.62")),
                ("US", 2, D("600.00"), D("510.00")),
            ],
        )
        self.assertEqual(dv.isa_count, 1)
        self.assertEqual(dv.isa_gross_gbp, D("1000.00"))

    def test_allowance_below_limit(self):
        pack = build_uk_tax_year_pack(
            "2026/27", dividends=[dividend("2026-05-01", D("120.00"))]
        )
        dv = pack.dividends
        self.assertEqual(dv.allowance_used_gbp, D("120.00"))
        self.assertEqual(dv.dividends_above_allowance_gbp, D("0"))

    def test_uk_alias_country(self):
        record = dividend("2026-05-01", D("1"), country="uk")
        self.assertEqual(record.country, "GB")
        self.assertFalse(record.is_foreign)


class InterestTests(unittest.TestCase):
    def test_personal_savings_allowance_by_band(self):
        expected = {
            "basic": (D("1000"), D("0")),
            "higher": (D("500"), D("300.75")),
            "additional": (D("0"), D("800.75")),
        }
        for band, (psa, excess) in expected.items():
            with self.subTest(band=band):
                it = sample_pack(band).interest
                self.assertEqual(it.taxable_interest_gbp, D("800.75"))
                self.assertEqual(it.personal_savings_allowance_gbp, psa)
                self.assertEqual(it.taxable_excess_gbp, excess)
                self.assertEqual(it.isa_interest_gbp, D("250.00"))
                self.assertEqual(it.isa_count, 1)

    def test_basic_rate_excess(self):
        pack = build_uk_tax_year_pack(
            "2025/26",
            "basic",
            interest=[interest("2025-06-01", D("1250.40"))],
        )
        self.assertEqual(pack.interest.taxable_excess_gbp, D("250.40"))


class IsaSubscriptionTests(unittest.TestCase):
    def test_sample_subscriptions(self):
        isa = sample_pack().isa_subscriptions
        self.assertEqual(isa.total_subscriptions_gbp, D("16000.00"))
        self.assertEqual(isa.annual_limit_gbp, D("20000"))
        self.assertEqual(isa.remaining_allowance_gbp, D("4000.00"))
        self.assertFalse(isa.over_subscribed)
        self.assertEqual(
            [(p.provider, p.count, p.amount_gbp) for p in isa.by_provider],
            [
                ("Provider One", 2, D("11500.00")),
                ("Provider Two", 1, D("4500.00")),
            ],
        )

    def test_over_subscription(self):
        pack = build_uk_tax_year_pack(
            "2025/26",
            isa_subscriptions=[
                subscription("2025-05-01", "Provider One", D("15000")),
                subscription("2025-06-01", "Provider Two", D("5000.01")),
            ],
        )
        isa = pack.isa_subscriptions
        self.assertTrue(isa.over_subscribed)
        self.assertEqual(isa.excess_gbp, D("0.01"))
        self.assertEqual(isa.remaining_allowance_gbp, D("0"))

        exact = build_uk_tax_year_pack(
            "2025/26",
            isa_subscriptions=[subscription("2025-05-01", "Provider One", D("20000"))],
        )
        self.assertFalse(exact.isa_subscriptions.over_subscribed)


class PackTests(unittest.TestCase):
    def test_excluded_counts(self):
        ex = sample_pack().excluded_out_of_year
        self.assertEqual(
            (ex.disposals, ex.dividends, ex.interest, ex.isa_subscriptions, ex.total),
            (2, 1, 1, 1, 5),
        )

    def test_pack_metadata_and_label_normalisation(self):
        pack = build_uk_tax_year_pack("2025/2026", "Higher")
        self.assertEqual(pack.tax_year, "2025/26")
        self.assertEqual(pack.tax_band, "higher")
        self.assertEqual(pack.tax_year_start, date(2025, 4, 6))
        self.assertEqual(pack.tax_year_end, date(2026, 4, 5))

    def test_to_dict_is_json_serialisable_with_decimal_strings(self):
        pack = sample_pack()
        payload = pack.to_dict()
        text = json.dumps(payload)
        self.assertIn('"net_gain_gbp": "2500.00"', text)
        cg = cast(dict[str, Any], payload["capital_gains"])
        self.assertIsInstance(cg["total_proceeds_gbp"], str)
        self.assertEqual(payload["tax_year_start"], "2025-04-06")
        first = cast(list[dict[str, Any]], cg["disposals"])[0]
        self.assertEqual(first["gain_gbp"], "4000.00")

    def test_digest_is_deterministic_and_order_independent(self):
        pack = sample_pack()
        digest = pack.reconciliation_digest
        self.assertRegex(digest, r"^[0-9a-f]{64}$")
        self.assertEqual(digest, compute_reconciliation_digest(pack))
        expected = hashlib.sha256(
            canonical_summary_json(pack).encode("utf-8")
        ).hexdigest()
        self.assertEqual(digest, expected)
        self.assertNotIn("reconciliation_digest", canonical_summary_json(pack))

        reordered = build_uk_tax_year_pack(
            "2025/26",
            "higher",
            disposals=[
                disposal("2026-04-06", D("700.00"), D("100.00")),
                disposal("2026-02-02", D("9000.00"), D("1000.00"), wrapper="isa"),
                disposal("2025-09-15", D("3000.00"), D("4500.00"), asset="SYNTH-B"),
                disposal("2025-05-01", D("12000.00"), D("8000.00"), asset="SYNTH-A"),
                disposal("2025-04-05", D("500.00"), D("100.00")),
            ],
            dividends=list(reversed(sample_dividends())),
            interest=[
                interest("2026-04-10", D("99.00")),
                interest("2026-03-31", D("250.00"), wrapper="isa"),
                interest("2025-12-31", D("380.25")),
                interest("2025-05-31", D("420.50")),
            ],
            isa_subscriptions=[
                subscription("2026-03-15", "Provider One", D("1500.00")),
                subscription("2025-04-05", "Provider One", D("20000.00")),
                subscription("2025-10-01", "Provider Two", D("4500.00")),
                subscription("2025-04-06", "Provider One", D("10000.00")),
            ],
        )
        self.assertEqual(reordered.reconciliation_digest, digest)

    def test_digest_changes_with_content(self):
        base = sample_pack()
        other = sample_pack("basic")
        self.assertNotEqual(base.reconciliation_digest, other.reconciliation_digest)
        changed = build_uk_tax_year_pack(
            "2025/26", interest=[interest("2025-06-01", D("1"))]
        )
        self.assertNotEqual(
            changed.reconciliation_digest,
            build_uk_tax_year_pack("2025/26").reconciliation_digest,
        )


def sample_dividends():
    return [
        dividend("2025-06-30", D("300.00")),
        dividend("2025-08-01", D("400.00"), wht="60.00", country="US"),
        dividend("2025-11-11", D("200.00"), wht="30.00", country="US"),
        dividend("2026-01-20", D("150.00"), wht="39.38", country="CH"),
        dividend("2025-07-07", D("1000.00"), wrapper="isa", country="US"),
        dividend("2025-03-01", D("50.00")),
    ]


class ExportTests(unittest.TestCase):
    def test_markdown_contains_sections_and_figures(self):
        pack = sample_pack()
        md = render_tax_pack_markdown(pack)
        for needle in [
            "# UK Tax-Year Summary Pack 2025/26",
            "## Capital gains (SA108)",
            "| Total disposal proceeds | 15000.00 |",
            "| Net gain/(loss) | 2500.00 |",
            "| SA108 reporting indicated | No |",
            "### ISA disposals (tax-exempt, excluded from CGT totals)",
            "## Dividends (SA100 / SA106)",
            "| Foreign dividends | 3 | 750.00 | 129.38 | 620.62 |",
            "| US | 2 | 600.00 | 90.00 | 510.00 |",
            "- Dividends above the dividend allowance: 550.00",
            "| Taxable interest (outside ISA) | 800.75 |",
            "| Taxable excess over allowance | 300.75 |",
            "| Provider One | 2 | 11500.00 |",
            "- Remaining allowance: 4000.00",
            "- Over-subscribed: No",
            "Records outside the tax year excluded: 5",
            pack.reconciliation_digest,
        ]:
            with self.subTest(needle=needle):
                self.assertIn(needle, md)

    def test_markdown_escapes_pipes_in_provider(self):
        pack = build_uk_tax_year_pack(
            "2025/26",
            isa_subscriptions=[subscription("2025-05-01", "A|B", D("1"))],
        )
        self.assertIn("| A\\|B | 1 | 1.00 |", render_tax_pack_markdown(pack))

    def test_disposals_csv(self):
        pack = sample_pack()
        text = render_disposals_csv(pack)
        self.assertIn("\r\n", text)
        rows = list(csv.reader(io.StringIO(text, newline="")))
        self.assertEqual(
            rows[0],
            [
                "disposal_date",
                "tax_year",
                "asset",
                "account",
                "wrapper",
                "tax_status",
                "proceeds_gbp",
                "allowable_costs_gbp",
                "gain_gbp",
            ],
        )
        self.assertEqual(len(rows), 4)
        self.assertEqual(
            rows[1],
            [
                "2025-05-01",
                "2025/26",
                "SYNTH-A",
                "",
                "gia",
                "taxable",
                "12000.00",
                "8000.00",
                "4000.00",
            ],
        )
        self.assertEqual(rows[2][8], "-1500.00")
        self.assertEqual(rows[3][5], "tax_exempt")
        self.assertEqual(rows[3][4], "isa")

    def test_dividends_csv(self):
        rows = list(
            csv.reader(io.StringIO(render_dividends_csv(sample_pack()), newline=""))
        )
        self.assertEqual(
            rows[0][-3:], ["gross_gbp", "foreign_withholding_tax_gbp", "net_gbp"]
        )
        self.assertEqual(len(rows), 6)
        self.assertEqual(
            rows[1],
            [
                "2025-06-30",
                "2025/26",
                "SYNTH-A",
                "",
                "GB",
                "gia",
                "taxable",
                "300.00",
                "0.00",
                "300.00",
            ],
        )
        self.assertEqual(rows[-1][5:7], ["isa", "tax_exempt"])

    def test_csv_formula_injection_is_neutralised(self):
        pack = build_uk_tax_year_pack(
            "2025/26",
            disposals=[
                disposal(
                    "2025-05-01", D("2"), D("1"), asset="=HYPERLINK(1)", account="+A"
                ),
                disposal("2025-05-02", D("2"), D("1"), asset="@SUM(A1)", account="-B"),
                disposal(
                    "2025-05-03", D("2"), D("1"), asset="=cmd", account="ok, quoted"
                ),
            ],
            dividends=[dividend("2025-05-01", D("1"), asset="=1+1")],
        )
        rows = list(csv.reader(io.StringIO(render_disposals_csv(pack), newline="")))
        self.assertEqual(rows[1][2:4], ["'=HYPERLINK(1)", "'+A"])
        self.assertEqual(rows[2][2:4], ["'@SUM(A1)", "'-B"])
        self.assertEqual(rows[3][2:4], ["'=cmd", "ok, quoted"])
        div_rows = list(csv.reader(io.StringIO(render_dividends_csv(pack), newline="")))
        self.assertEqual(div_rows[1][2], "'=1+1")
        # Negative gains stay numeric, not sanitised as text.
        loss = build_uk_tax_year_pack(
            "2025/26", disposals=[disposal("2025-05-01", D("1"), D("3"))]
        )
        loss_rows = list(
            csv.reader(io.StringIO(render_disposals_csv(loss), newline=""))
        )
        self.assertEqual(loss_rows[1][8], "-2.00")

    def test_empty_pack_exports(self):
        pack = build_uk_tax_year_pack("2025/26")
        self.assertEqual(len(render_disposals_csv(pack).splitlines()), 1)
        self.assertEqual(len(render_dividends_csv(pack).splitlines()), 1)
        self.assertIn("Over-subscribed: No", render_tax_pack_markdown(pack))


if __name__ == "__main__":
    unittest.main()
