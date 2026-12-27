"""Synthetic tests for the UK dividend income and tax engine."""

import json
import unittest
from datetime import date
from decimal import Decimal as D
from typing import Any, cast

from alpholio.dividends import (
    DividendEvent,
    DividendInputError,
    DividendTaxSchedule,
    default_dividend_allowance,
    summarize_income,
    summarize_tax_year,
    summarize_tax_years,
    tax_year_label,
)

_COUNTER = iter(range(1, 100000))


def div(
    day,
    gross,
    *,
    wht="0",
    wrapper="gia",
    country="GB",
    currency="GBP",
    fx=None,
    symbol="TESTA",
    account="ACCT-1",
    reinvested=False,
    event_id=None,
):
    return DividendEvent(
        **cast(
            Any,
            dict(
                event_id=event_id or f"DIV-{next(_COUNTER):05d}",
                pay_date=date.fromisoformat(day),
                account_id=account,
                wrapper=wrapper,
                symbol=symbol,
                source_country=country,
                currency=currency,
                gross_amount=D(gross) if not isinstance(gross, float) else gross,
                withholding_tax=D(wht) if not isinstance(wht, float) else wht,
                fx_to_gbp=None
                if fx is None
                else (D(fx) if not isinstance(fx, float) else fx),
                is_reinvested=reinvested,
            ),
        )
    )


def base(**kw: Any) -> DividendEvent:
    args = dict(
        event_id="DIV-BASE",
        pay_date=date(2025, 6, 1),
        account_id="ACCT-1",
        wrapper="gia",
        symbol="TESTA",
        source_country="GB",
        currency="GBP",
        gross_amount=D("100"),
    )
    args.update(kw)
    return DividendEvent(**cast(Any, args))


class EventTests(unittest.TestCase):
    def test_float_rejected_everywhere(self):
        with self.assertRaises(DividendInputError):
            base(gross_amount=100.0)
        with self.assertRaises(DividendInputError):
            base(withholding_tax=1.5)
        with self.assertRaises(DividendInputError):
            base(currency="USD", fx_to_gbp=0.8)
        with self.assertRaises(DividendInputError):
            summarize_tax_year([], "2025/26", other_taxable_income_gbp=cast(Any, 10.0))
        with self.assertRaises(DividendInputError):
            summarize_income([], date(2026, 1, 1), positions={"TESTA": (1.0, D(1))})
        with self.assertRaises(DividendInputError):
            DividendTaxSchedule(dividend_allowance=cast(Any, 500.0))

    def test_gbp_defaults_fx_to_one(self):
        e = base()
        self.assertEqual(e.fx_to_gbp, D(1))
        self.assertEqual(e.gross_gbp, D("100"))

    def test_fx_conversion(self):
        e = base(
            currency="USD",
            source_country="US",
            gross_amount=D("100"),
            withholding_tax=D("15"),
            fx_to_gbp=D("0.8"),
        )
        self.assertEqual(e.gross_gbp, D("80.0"))
        self.assertEqual(e.withholding_gbp, D("12.0"))
        self.assertEqual(e.net_gbp, D("68.00"))
        self.assertEqual(e.effective_withholding_rate, D("0.15"))

    def test_non_gbp_requires_positive_fx(self):
        with self.assertRaises(DividendInputError):
            base(currency="EUR", source_country="IE")
        with self.assertRaises(DividendInputError):
            base(currency="EUR", source_country="IE", fx_to_gbp=D("0"))

    def test_validation(self):
        for bad in (
            dict(wrapper="pension"),
            dict(source_country="USA"),
            dict(gross_amount=D("-1")),
            dict(withholding_tax=D("-1")),
            dict(withholding_tax=D("101")),
            dict(symbol=""),
        ):
            with self.subTest(bad=bad), self.assertRaises(DividendInputError):
                base(**bad)

    def test_zero_gross_rate_is_zero(self):
        self.assertEqual(base(gross_amount=D("0")).effective_withholding_rate, D(0))

    def test_missing_w8ben_warning(self):
        for wrapper in ("gia", "isa"):
            e = base(
                wrapper=wrapper,
                source_country="US",
                currency="USD",
                gross_amount=D("100"),
                withholding_tax=D("30"),
                fx_to_gbp=D("0.75"),
            )
            codes = [w.code for w in e.treaty_warnings()]
            self.assertEqual(codes, ["us_wht_above_treaty_rate"])
            self.assertIn("W-8BEN", e.treaty_warnings()[0].message)
        ok = base(
            wrapper="isa",
            source_country="US",
            currency="USD",
            gross_amount=D("100"),
            withholding_tax=D("15"),
            fx_to_gbp=D("0.75"),
        )
        self.assertEqual(ok.treaty_warnings(), ())

    def test_sipp_us_treaty_zero(self):
        e = base(
            wrapper="sipp",
            source_country="US",
            currency="USD",
            gross_amount=D("100"),
            withholding_tax=D("15"),
            fx_to_gbp=D("0.75"),
        )
        self.assertEqual(
            [w.code for w in e.treaty_warnings()], ["sipp_us_wht_above_treaty_rate"]
        )
        clean = base(
            wrapper="sipp",
            source_country="US",
            currency="USD",
            gross_amount=D("100"),
            fx_to_gbp=D("0.75"),
        )
        self.assertEqual(clean.treaty_warnings(), ())

    def test_event_to_dict_json(self):
        e = base(
            currency="USD",
            source_country="US",
            withholding_tax=D("30"),
            fx_to_gbp=D("0.8"),
            ex_date=date(2025, 5, 20),
        )
        payload = json.loads(json.dumps(e.to_dict()))
        self.assertEqual(payload["gross_gbp"], "80.0")
        self.assertEqual(payload["ex_date"], "2025-05-20")
        self.assertEqual(payload["warnings"][0]["code"], "us_wht_above_treaty_rate")


class TaxYearTests(unittest.TestCase):
    def test_boundary_5_april_vs_6_april(self):
        self.assertEqual(tax_year_label(date(2026, 4, 5)), "2025/26")
        self.assertEqual(tax_year_label(date(2026, 4, 6)), "2026/27")
        events = [div("2026-04-05", "100"), div("2026-04-06", "200")]
        self.assertEqual(
            summarize_tax_year(events, "2025/26").taxable_gross_gbp, D("100")
        )
        self.assertEqual(
            summarize_tax_year(events, "2026/27").taxable_gross_gbp, D("200")
        )
        s = summarize_tax_year(events, "2025/26")
        self.assertEqual((s.start, s.end), (date(2025, 4, 6), date(2026, 4, 5)))

    def test_bad_tax_year_label(self):
        for label in ("2025", "2025/27", "25/26"):
            with self.subTest(label=label), self.assertRaises(DividendInputError):
                summarize_tax_year([], label)

    def test_sheltered_wrappers_excluded_but_drag_reported(self):
        events = [
            div("2025-07-01", "1000", wrapper="gia"),
            div(
                "2025-07-01",
                "200",
                wht="30",
                wrapper="isa",
                country="US",
                currency="USD",
                fx="0.80",
            ),
            div(
                "2025-08-01",
                "100",
                wrapper="sipp",
                country="US",
                currency="USD",
                fx="0.80",
            ),
            div("2025-08-01", "50", wrapper="lisa"),
            div("2025-08-01", "25", wrapper="jisa"),
        ]
        s = summarize_tax_year(events, "2025/26", band="basic")
        self.assertEqual(s.taxable_gross_gbp, D("1000"))
        self.assertEqual(set(s.sheltered), {"isa", "sipp", "lisa", "jisa"})
        isa = s.sheltered["isa"]
        self.assertEqual(isa.gross_gbp, D("160.00"))
        self.assertEqual(isa.withholding_gbp, D("24.00"))
        self.assertEqual(isa.net_gbp, D("136.00"))
        self.assertEqual(s.sheltered["sipp"].withholding_gbp, D("0"))
        self.assertEqual(s.sheltered_gross_gbp, D("315.00"))
        self.assertEqual(s.sheltered_withholding_gbp, D("24.00"))
        self.assertEqual(len(s.lines), 1)
        # (1000 - 500) * 8.75%
        self.assertEqual(s.uk_tax_due_gbp, D("43.75000"))

    def test_allowances_by_year(self):
        self.assertEqual(default_dividend_allowance(2022), D(2000))
        self.assertEqual(default_dividend_allowance(2023), D(1000))
        self.assertEqual(default_dividend_allowance(2024), D(500))
        self.assertEqual(default_dividend_allowance(2026), D(500))
        cases = {
            "2022/23": (D(2000), D("87.50000")),
            "2023/24": (D(1000), D("175.00000")),
            "2024/25": (D(500), D("218.75000")),
            "2025/26": (D(500), D("218.75000")),
        }
        for year, (allowance, tax) in cases.items():
            start = int(year[:4])
            events = [div(f"{start}-06-01", "3000")]
            s = summarize_tax_year(events, year, band="basic")
            with self.subTest(year=year):
                self.assertEqual(s.schedule.dividend_allowance, allowance)
                self.assertEqual(s.dividend_allowance_used_gbp, allowance)
                self.assertEqual(s.uk_tax_due_gbp, tax)

    def test_2026_27_rates(self):
        s = summarize_tax_year([div("2026-06-01", "1500")], "2026/27", band="basic")
        self.assertEqual(s.uk_tax_due_gbp, D("107.50000"))
        h = summarize_tax_year([div("2026-06-01", "1500")], "2026/27", band="higher")
        self.assertEqual(h.uk_tax_due_gbp, D("357.50000"))

    def test_schedule_override(self):
        sched = DividendTaxSchedule(dividend_allowance=D("0"), basic_rate=D("0.10"))
        s = summarize_tax_year(
            [div("2025-06-01", "1000")], "2025/26", band="basic", schedule=sched
        )
        self.assertEqual(s.uk_tax_due_gbp, D("100.00"))

    def test_explicit_bands(self):
        events = [div("2025-06-01", "10500")]
        expected = {
            "basic": D("875.000000"),
            "higher": D("3375.000000"),
            "additional": D("3935.000000"),
        }
        for band, tax in expected.items():
            s = summarize_tax_year(events, "2025/26", band=cast(Any, band))
            with self.subTest(band=band):
                self.assertEqual(s.uk_tax_due_gbp, tax)
                self.assertEqual(s.band_basis, f"band:{band}")

    def test_band_slicing_across_basic_and_higher(self):
        # 200 of basic band left; allowance 500 straddles the boundary.
        s = summarize_tax_year(
            [div("2025-06-01", "1500")], "2025/26", other_taxable_income_gbp=D("37500")
        )
        self.assertEqual(s.band_totals_gbp["dividend_allowance"], D("500"))
        self.assertEqual(s.band_totals_gbp.get("basic", D(0)), D(0))
        self.assertEqual(s.band_totals_gbp["higher"], D("1000"))
        self.assertEqual(s.uk_tax_due_gbp, D("337.50000"))

    def test_band_slicing_within_basic(self):
        s = summarize_tax_year(
            [div("2025-06-01", "1500")], "2025/26", other_taxable_income_gbp=D("30000")
        )
        self.assertEqual(s.band_totals_gbp["basic"], D("1000"))
        self.assertEqual(s.uk_tax_due_gbp, D("87.50000"))

    def test_band_slicing_into_additional(self):
        # Other income 112,070: 500 of higher band left, all used by allowance.
        s = summarize_tax_year(
            [div("2025-06-01", "2500")], "2025/26", other_taxable_income_gbp=D("112070")
        )
        self.assertEqual(s.band_totals_gbp["dividend_allowance"], D("500"))
        self.assertEqual(s.band_totals_gbp["additional"], D("2000"))
        self.assertEqual(s.uk_tax_due_gbp, D("787.000000"))

    def test_unused_personal_allowance(self):
        s = summarize_tax_year(
            [div("2025-06-01", "1000")],
            "2025/26",
            unused_personal_allowance_gbp=D("300"),
        )
        self.assertEqual(s.personal_allowance_used_gbp, D("300"))
        self.assertEqual(s.dividend_allowance_used_gbp, D("500"))
        self.assertEqual(s.uk_tax_due_gbp, D("17.50000"))

    def test_band_and_income_conflict(self):
        with self.assertRaises(DividendInputError):
            summarize_tax_year(
                [], "2025/26", band="basic", other_taxable_income_gbp=D(5)
            )

    def test_sa100_vs_sa106_split(self):
        events = [
            div("2025-06-01", "600", country="GB"),
            div("2025-07-01", "400", wht="60", country="US", currency="USD", fx="1"),
        ]
        s = summarize_tax_year(events, "2025/26", band="basic")
        self.assertEqual(s.uk_source_gross_gbp, D("600"))
        self.assertEqual(s.foreign_source_gross_gbp, D("400"))
        self.assertEqual(s.foreign_source_withholding_gbp, D("60"))
        self.assertEqual([line.form for line in s.lines], ["SA100", "SA106"])

    def test_ftcr_when_wht_exceeds_uk_tax(self):
        # Basic-rate taxpayer: allowance absorbs the UK dividend, so the US
        # dividend of 400 is partly within the allowance.
        events = [
            div("2025-06-01", "300", country="GB"),
            div("2025-07-01", "400", wht="60", country="US", currency="USD", fx="1"),
        ]
        s = summarize_tax_year(events, "2025/26", band="basic")
        foreign = s.lines[1]
        # 200 of the US dividend is within the allowance, 200 taxed at 8.75%.
        self.assertEqual(foreign.uk_tax_gbp, D("17.50000"))
        # WHT 60 capped at treaty 15% = 60, but UK tax is only 17.50.
        self.assertEqual(foreign.creditable_foreign_tax_gbp, D("60"))
        self.assertEqual(foreign.foreign_tax_credit_gbp, D("17.50000"))
        self.assertEqual(s.uk_tax_due_gbp, D("0"))

    def test_ftcr_when_wht_below_uk_tax(self):
        events = [
            div("2025-06-01", "500", country="GB"),
            div("2025-07-01", "1000", wht="150", country="US", currency="USD", fx="1"),
        ]
        s = summarize_tax_year(events, "2025/26", band="higher")
        foreign = s.lines[1]
        self.assertEqual(foreign.uk_tax_gbp, D("337.50000"))
        self.assertEqual(foreign.foreign_tax_credit_gbp, D("150"))
        self.assertEqual(foreign.uk_tax_after_credit_gbp, D("187.50000"))
        self.assertEqual(s.uk_tax_due_gbp, D("187.50000"))

    def test_ftcr_treaty_cap_on_excess_withholding(self):
        events = [
            div("2025-06-01", "500", country="GB"),
            div("2025-07-01", "1000", wht="300", country="US", currency="USD", fx="1"),
        ]
        s = summarize_tax_year(events, "2025/26", band="higher")
        foreign = s.lines[1]
        self.assertEqual(foreign.creditable_foreign_tax_gbp, D("150.00"))
        self.assertEqual(foreign.foreign_tax_credit_gbp, D("150.00"))
        self.assertEqual([w.code for w in s.warnings], ["us_wht_above_treaty_rate"])

    def test_duplicate_event_ids_rejected(self):
        with self.assertRaises(DividendInputError):
            summarize_tax_year(
                [
                    div("2025-06-01", "1", event_id="X"),
                    div("2025-06-02", "1", event_id="X"),
                ],
                "2025/26",
            )

    def test_mapping_input_and_all_years(self):
        record = dict(
            event_id="R1",
            pay_date="2024-05-01",
            account_id="ACCT-2",
            wrapper="gia",
            symbol="testb",
            source_country="gb",
            currency="gbp",
            gross_amount="700",
        )
        years = summarize_tax_years([record, div("2025-06-01", "100")], band="basic")
        self.assertEqual(list(years), ["2024/25", "2025/26"])
        self.assertEqual(years["2024/25"].uk_tax_due_gbp, D("17.50000"))

    def test_summary_to_dict_json(self):
        s = summarize_tax_year(
            [
                div("2025-06-01", "900"),
                div(
                    "2025-06-02",
                    "100",
                    wht="15",
                    wrapper="isa",
                    country="US",
                    currency="USD",
                    fx="0.8",
                ),
            ],
            "2025/26",
        )
        payload = json.loads(json.dumps(s.to_dict()))
        self.assertEqual(payload["tax_year"], "2025/26")
        self.assertEqual(payload["sheltered"]["isa"]["withholding_gbp"], "12.0")
        self.assertIsInstance(payload["uk_tax_due_gbp"], str)


class IncomeTests(unittest.TestCase):
    def setUp(self):
        self.events = [
            div("2025-01-15", "100", symbol="TESTA"),  # outside TTM
            div("2025-06-30", "50", symbol="TESTA"),
            div(
                "2025-09-30",
                "40",
                wht="6",
                symbol="TESTB",
                country="US",
                currency="USD",
                fx="0.5",
            ),
            div("2025-12-31", "70", symbol="TESTA", reinvested=True),
            div("2026-01-10", "30", symbol="TESTC"),
            div("2026-02-01", "999", symbol="TESTA"),  # after as_of
        ]
        self.as_of = date(2026, 1, 15)

    def test_ttm(self):
        s = summarize_income(self.events, self.as_of)
        self.assertEqual(s.ttm_start, date(2025, 1, 16))
        self.assertEqual(s.ttm_gross_gbp, D("170.0"))
        self.assertEqual(s.ttm_withholding_gbp, D("3.0"))
        self.assertEqual(s.ttm_net_gbp, D("167.0"))
        self.assertEqual(s.total_gross_gbp, D("270.0"))

    def test_ttm_includes_exact_anniversary_window(self):
        events = [div("2025-01-15", "10"), div("2025-01-16", "20")]
        s = summarize_income(events, date(2026, 1, 15))
        self.assertEqual(s.ttm_gross_gbp, D("20"))

    def test_calendar_buckets(self):
        s = summarize_income(self.events, self.as_of)
        self.assertEqual(
            [b.key for b in s.monthly],
            ["2025-01", "2025-06", "2025-09", "2025-12", "2026-01"],
        )
        self.assertEqual(
            [b.key for b in s.quarterly],
            ["2025-Q1", "2025-Q2", "2025-Q3", "2025-Q4", "2026-Q1"],
        )
        symbols = {b.key: b.gross_gbp for b in s.by_symbol}
        self.assertEqual(
            symbols, {"TESTA": D("220"), "TESTB": D("20.0"), "TESTC": D("30")}
        )

    def test_yields(self):
        s = summarize_income(
            self.events,
            self.as_of,
            positions={
                "TESTA": (D("4000"), D("2000")),
                "testb": (D("1000"), D("800")),
                "TESTD": (D("500"), D("0")),
            },
        )
        by = {y.symbol: y for y in s.yields}
        self.assertEqual(by["TESTA"].ttm_gross_gbp, D("120"))
        self.assertEqual(by["TESTA"].yield_on_cost, D("0.06"))
        self.assertEqual(by["TESTA"].current_yield, D("0.03"))
        self.assertEqual(by["TESTB"].ttm_net_gbp, D("17.0"))
        self.assertEqual(by["TESTB"].yield_on_cost, D("0.025"))
        self.assertEqual(by["TESTB"].net_yield_on_cost, D("0.02125"))
        self.assertEqual(by["TESTB"].current_yield, D("0.02"))
        self.assertIsNone(by["TESTD"].yield_on_cost)
        self.assertEqual(by["TESTD"].current_yield, D("0"))
        self.assertIsNone(by["TESTC"].yield_on_cost)
        # Portfolio: gross TTM of held symbols 120 + 20 + 0 = 140; cost 2800; value 5500.
        self.assertEqual(s.portfolio_yield_on_cost, D("140") / D("2800"))
        self.assertEqual(s.portfolio_current_yield, D("140") / D("5500"))

    def test_income_to_dict_json(self):
        s = summarize_income(
            self.events, "2026-01-15", positions={"TESTA": ("4000", "2000")}
        )
        payload = json.loads(json.dumps(s.to_dict()))
        self.assertEqual(payload["as_of"], "2026-01-15")
        self.assertEqual(payload["yields"][0]["yield_on_cost"], "0.06")


if __name__ == "__main__":
    unittest.main()
