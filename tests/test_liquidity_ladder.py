"""Synthetic tests for the UK liquidity ladder engine. No real account data."""

import dataclasses
import unittest
from datetime import date, datetime
from decimal import Decimal

from alpholio.liquidity_ladder import (
    JOINT_FSCS_LIMIT_GBP,
    CashObligation,
    LiquidityInstrument,
    LiquidityLadderInputError,
    audit_fscs_protection,
    build_liquidity_ladder,
    compute_net_yield_pct,
    match_obligations,
)

D = Decimal
AS_OF = date(2026, 6, 1)


def inst(
    name: str = "Instant saver",
    *,
    institution: str = "Bank A",
    kind: str = "instant_cash",
    balance: str = "10000",
    gross: str = "4.00",
    days: int = 0,
    maturity: date | None = None,
    wrapper: str = "gia",
    fscs: bool = True,
    coupon: str | None = None,
) -> LiquidityInstrument:
    return LiquidityInstrument(
        name=name,
        institution=institution,
        instrument_type=kind,  # type: ignore[arg-type]
        balance_gbp=D(balance),
        gross_yield_pct=D(gross),
        settlement_days=days,
        maturity_date=maturity,
        tax_wrapper=wrapper,  # type: ignore[arg-type]
        fscs_protected=fscs,
        coupon_pct=None if coupon is None else D(coupon),
    )


def obligation(
    label: str,
    due: date,
    amount: str,
    priority: str = "essential",
) -> CashObligation:
    return CashObligation(
        label=label,
        due_date=due,
        amount_gbp=D(amount),
        priority=priority,  # type: ignore[arg-type]
    )


class InstrumentValidationTests(unittest.TestCase):
    def test_frozen(self) -> None:
        item = inst()
        with self.assertRaises(dataclasses.FrozenInstanceError):
            item.balance_gbp = D("1")  # type: ignore[misc]

    def test_defaults(self) -> None:
        item = inst()
        self.assertTrue(item.fscs_protected)
        self.assertIsNone(item.coupon_pct)

    def test_int_widened_to_decimal(self) -> None:
        item = LiquidityInstrument(
            name="Saver",
            institution="Bank A",
            instrument_type="instant_cash",
            balance_gbp=100,  # type: ignore[arg-type]
            gross_yield_pct=4,  # type: ignore[arg-type]
            settlement_days=0,
            maturity_date=None,
            tax_wrapper="isa",
        )
        self.assertEqual(item.balance_gbp, D(100))
        self.assertIsInstance(item.gross_yield_pct, D)

    def test_float_rejected(self) -> None:
        with self.assertRaises(TypeError):
            LiquidityInstrument(
                name="Saver",
                institution="Bank A",
                instrument_type="instant_cash",
                balance_gbp=1.5,  # type: ignore[arg-type]
                gross_yield_pct=D("4"),
                settlement_days=0,
                maturity_date=None,
                tax_wrapper="gia",
            )

    def test_negative_balance_rejected(self) -> None:
        with self.assertRaises(LiquidityLadderInputError):
            inst(balance="-1")

    def test_bad_type_rejected(self) -> None:
        with self.assertRaises(LiquidityLadderInputError):
            inst(kind="crypto")

    def test_bad_wrapper_rejected(self) -> None:
        with self.assertRaises(LiquidityLadderInputError):
            inst(wrapper="lisa")

    def test_negative_settlement_rejected(self) -> None:
        with self.assertRaises(LiquidityLadderInputError):
            inst(days=-1)

    def test_bool_settlement_rejected(self) -> None:
        with self.assertRaises(TypeError):
            inst(days=True)

    def test_datetime_maturity_rejected(self) -> None:
        with self.assertRaises(TypeError):
            inst(maturity=datetime(2026, 7, 1))  # type: ignore[arg-type]

    def test_empty_name_rejected(self) -> None:
        with self.assertRaises(LiquidityLadderInputError):
            inst("  ")

    def test_obligation_priority_rejected(self) -> None:
        with self.assertRaises(LiquidityLadderInputError):
            obligation("x", AS_OF, "1", "urgent")


class NetYieldTests(unittest.TestCase):
    def test_gia_cash_taxed_at_45(self) -> None:
        self.assertEqual(compute_net_yield_pct(inst(gross="4.00")), D("2.20"))

    def test_isa_and_sipp_tax_free(self) -> None:
        self.assertEqual(compute_net_yield_pct(inst(wrapper="isa")), D("4.00"))
        self.assertEqual(
            compute_net_yield_pct(inst(kind="money_market", wrapper="sipp")),
            D("4.00"),
        )

    def test_custom_tax_rate(self) -> None:
        self.assertEqual(
            compute_net_yield_pct(inst(gross="4"), income_tax_rate_pct=D("20")),
            D("3.20"),
        )

    def test_psa_shelters_part_of_interest(self) -> None:
        # 10,000 at 4% = 400 interest; PSA 500 shelters all of it.
        self.assertEqual(
            compute_net_yield_pct(
                inst(balance="10000", gross="4"),
                personal_savings_allowance_gbp=D("500"),
            ),
            D("4"),
        )
        # PSA 200 shelters half: tax = 200 * 45% = 90; net income 310 -> 3.10%.
        self.assertEqual(
            compute_net_yield_pct(
                inst(balance="10000", gross="4"),
                personal_savings_allowance_gbp=D("200"),
            ),
            D("3.10"),
        )

    def test_gilt_coupon_taxed_pull_to_par_exempt(self) -> None:
        # YTM 4.50, coupon 1.00: tax 0.45 on the coupon part only.
        gilt = inst(kind="short_gilt", gross="4.50", coupon="1.00")
        self.assertEqual(compute_net_yield_pct(gilt), D("4.05"))

    def test_gilt_above_par_taxable_capped_at_yield(self) -> None:
        gilt = inst(kind="short_gilt", gross="3.00", coupon="5.00")
        self.assertEqual(compute_net_yield_pct(gilt), D("1.65"))

    def test_gilt_without_coupon_treated_as_taxable(self) -> None:
        gilt = inst(kind="short_gilt", gross="4.00")
        self.assertEqual(compute_net_yield_pct(gilt), D("2.20"))

    def test_gilt_in_isa_tax_free(self) -> None:
        gilt = inst(kind="short_gilt", gross="4.00", coupon="1.00", wrapper="isa")
        self.assertEqual(compute_net_yield_pct(gilt), D("4.00"))

    def test_t_bill_discount_exempt(self) -> None:
        self.assertEqual(
            compute_net_yield_pct(inst(kind="t_bill", gross="4.20")), D("4.20")
        )

    def test_equity_taxed_without_psa(self) -> None:
        equity = inst(kind="liquid_equity", gross="2.00", days=2)
        self.assertEqual(
            compute_net_yield_pct(equity, personal_savings_allowance_gbp=D("500")),
            D("1.10"),
        )

    def test_negative_yield_untaxed(self) -> None:
        self.assertEqual(compute_net_yield_pct(inst(gross="-1")), D("-1"))

    def test_zero_balance(self) -> None:
        self.assertEqual(compute_net_yield_pct(inst(balance="0")), D("4.00"))

    def test_invalid_tax_rate(self) -> None:
        with self.assertRaises(LiquidityLadderInputError):
            compute_net_yield_pct(inst(), income_tax_rate_pct=D("101"))
        with self.assertRaises(TypeError):
            compute_net_yield_pct(inst(), income_tax_rate_pct=45.0)  # type: ignore[arg-type]


class FscsTests(unittest.TestCase):
    def test_groups_by_institution_and_flags_excess(self) -> None:
        items = [
            inst("A1", institution="Bank A", balance="60000"),
            inst("A2", institution="Bank A", kind="notice_cash", balance="40000"),
            inst("B1", institution="Bank B", balance="10000"),
        ]
        exposures = audit_fscs_protection(items, fscs_limit_gbp=D("85000"))
        self.assertEqual([e.institution for e in exposures], ["Bank A", "Bank B"])
        a, b = exposures
        self.assertEqual(a.total_cash_gbp, D("100000"))
        self.assertEqual(a.protected_gbp, D("85000"))
        self.assertEqual(a.unprotected_gbp, D("15000"))
        self.assertEqual(a.limit_gbp, D("85000"))
        self.assertEqual(b.unprotected_gbp, D("0"))

    def test_joint_limit(self) -> None:
        exposures = audit_fscs_protection(
            [inst(balance="160000")], fscs_limit_gbp=JOINT_FSCS_LIMIT_GBP
        )
        self.assertEqual(exposures[0].protected_gbp, D("160000"))
        self.assertEqual(exposures[0].limit_gbp, D("240000"))

    def test_temporary_high_balance_limit(self) -> None:
        exposures = audit_fscs_protection(
            [inst(balance="900000")],
            temporary_high_balance_limit_gbp=D("1000000"),
        )
        self.assertEqual(exposures[0].limit_gbp, D("1000000"))
        self.assertEqual(exposures[0].unprotected_gbp, D("0"))

    def test_investments_excluded(self) -> None:
        items = [
            inst("MMF", kind="money_market", balance="200000"),
            inst("Gilt", kind="short_gilt", balance="200000"),
            inst("Bill", kind="t_bill", balance="200000"),
            inst("Fund", kind="liquid_equity", balance="200000"),
        ]
        self.assertEqual(audit_fscs_protection(items), ())

    def test_unprotected_flag_counts_as_unprotected(self) -> None:
        exposures = audit_fscs_protection(
            [
                inst("Protected", balance="10000"),
                inst("Offshore", balance="5000", fscs=False),
            ]
        )
        self.assertEqual(exposures[0].total_cash_gbp, D("15000"))
        self.assertEqual(exposures[0].protected_gbp, D("10000"))
        self.assertEqual(exposures[0].unprotected_gbp, D("5000"))


class ObligationTests(unittest.TestCase):
    def test_chronological_and_no_double_counting(self) -> None:
        items = [inst("Cash", balance="1000")]
        needs = [
            obligation("Later", date(2026, 8, 1), "600"),
            obligation("Sooner", date(2026, 7, 1), "700"),
        ]
        first, second = match_obligations(items, needs, as_of_date=AS_OF)
        self.assertEqual(first.label, "Sooner")
        self.assertEqual(first.covered_gbp, D("700"))
        self.assertTrue(first.is_fully_covered)
        self.assertEqual(second.label, "Later")
        self.assertEqual(second.covered_gbp, D("300"))
        self.assertEqual(second.shortfall_gbp, D("300"))
        self.assertFalse(second.is_fully_covered)

    def test_settlement_must_arrive_by_due_date(self) -> None:
        notice = inst("Notice", kind="notice_cash", days=30, balance="1000")
        early, late = match_obligations(
            [notice],
            [
                obligation("Day 10", date(2026, 6, 11), "500"),
                obligation("Day 30", date(2026, 7, 1), "500"),
            ],
            as_of_date=AS_OF,
        )
        self.assertEqual(early.covered_gbp, D("0"))
        self.assertEqual(early.funding_sources, ())
        self.assertEqual(late.covered_gbp, D("500"))
        self.assertEqual(late.funding_sources, ("Notice",))

    def test_maturity_after_due_date_cannot_fund(self) -> None:
        gilt = inst("Gilt", kind="short_gilt", maturity=date(2026, 9, 1))
        (coverage,) = match_obligations(
            [gilt], [obligation("August", date(2026, 8, 1), "100")], as_of_date=AS_OF
        )
        self.assertEqual(coverage.shortfall_gbp, D("100"))

    def test_past_due_obligation_unfunded(self) -> None:
        (coverage,) = match_obligations(
            [inst()], [obligation("Overdue", date(2026, 5, 1), "100")], as_of_date=AS_OF
        )
        self.assertEqual(coverage.covered_gbp, D("0"))

    def test_priority_breaks_same_day_ties(self) -> None:
        items = [inst("Cash", balance="100")]
        results = match_obligations(
            items,
            [
                obligation("Treat", date(2026, 7, 1), "100", "discretionary"),
                obligation("Rent", date(2026, 7, 1), "100", "essential"),
            ],
            as_of_date=AS_OF,
        )
        self.assertEqual(results[0].label, "Rent")
        self.assertTrue(results[0].is_fully_covered)
        self.assertEqual(results[1].shortfall_gbp, D("100"))

    def test_prefers_slower_money_and_lists_sources(self) -> None:
        items = [
            inst("Instant", balance="1000", days=0),
            inst("Notice", kind="notice_cash", balance="400", days=30),
        ]
        (coverage,) = match_obligations(
            items,
            [obligation("Bill", date(2026, 9, 1), "600")],
            as_of_date=AS_OF,
        )
        self.assertEqual(coverage.funding_sources, ("Notice", "Instant"))
        self.assertEqual(coverage.covered_gbp, D("600"))

    def test_zero_obligation_is_covered(self) -> None:
        (coverage,) = match_obligations(
            [], [obligation("Nothing", date(2026, 7, 1), "0")], as_of_date=AS_OF
        )
        self.assertTrue(coverage.is_fully_covered)
        self.assertEqual(coverage.funding_sources, ())


class LadderReportTests(unittest.TestCase):
    def portfolio(self) -> list[LiquidityInstrument]:
        return [
            inst("Instant", balance="10000", gross="3.00", days=0),
            inst(
                "Notice",
                institution="Bank B",
                kind="notice_cash",
                balance="20000",
                gross="4.50",
                days=60,
            ),
            inst(
                "MMF",
                institution="Fund Co",
                kind="money_market",
                balance="10000",
                gross="4.40",
                days=1,
                wrapper="isa",
            ),
            inst(
                "Gilt",
                institution="DMO",
                kind="short_gilt",
                balance="10000",
                gross="4.00",
                days=1,
                maturity=date(2027, 1, 31),
                coupon="0.50",
            ),
        ]

    def test_totals_and_income(self) -> None:
        report = build_liquidity_ladder(self.portfolio(), as_of_date=AS_OF)
        self.assertEqual(report.total_liquid_gbp, D("50000"))
        # gross income: 300 + 900 + 440 + 400 = 2040 -> 4.08%
        self.assertEqual(report.annual_gross_income_gbp, D("2040"))
        self.assertEqual(report.weighted_gross_yield_pct, D("4.08"))
        # net: instant 3% * 55% = 1.65% -> 165; notice 4.5% * 55% = 2.475% -> 495
        # MMF ISA 440; gilt coupon 0.5 taxed 45% -> 4.00 - 0.225 = 3.775% -> 377.5
        self.assertEqual(report.annual_net_income_gbp, D("1477.5"))
        self.assertEqual(report.weighted_net_yield_pct, D("2.955"))

    def test_cash_drag(self) -> None:
        report = build_liquidity_ladder(
            self.portfolio(), as_of_date=AS_OF, benchmark_rate_pct=D("4.50")
        )
        # (1.5% * 10000) + 0 + (0.1% * 10000) + (0.5% * 10000) = 150 + 10 + 50
        self.assertEqual(report.cash_drag_vs_benchmark_gbp, D("210"))

    def test_buckets(self) -> None:
        report = build_liquidity_ladder(self.portfolio(), as_of_date=AS_OF)
        labels = [b.tier_label for b in report.buckets]
        self.assertEqual(
            labels,
            ["T+0 instant", "1-7 days", "8-31 days", "32-95 days", "96+ days"],
        )
        instant, short, mid, notice, long = report.buckets
        self.assertEqual(instant.balance_gbp, D("10000"))
        self.assertEqual(instant.share_pct, D("20"))
        self.assertEqual(instant.instruments, ("Instant",))
        self.assertEqual(short.instruments, ("MMF", "Gilt"))
        self.assertEqual(short.balance_gbp, D("20000"))
        self.assertEqual(short.max_settlement_days, 7)
        self.assertEqual(mid.balance_gbp, D("0"))
        self.assertEqual(mid.instruments, ())
        self.assertEqual(notice.instruments, ("Notice",))
        self.assertEqual(notice.weighted_gross_yield_pct, D("4.50"))
        self.assertEqual(long.balance_gbp, D("0"))
        self.assertEqual(sum(b.share_pct for b in report.buckets), D("100"))

    def test_long_tier_max_days(self) -> None:
        report = build_liquidity_ladder(
            [inst("Long", kind="notice_cash", days=120)], as_of_date=AS_OF
        )
        self.assertEqual(report.buckets[-1].max_settlement_days, 120)
        self.assertEqual(report.buckets[-1].instruments, ("Long",))

    def test_delayed_cash_cannot_cover_first_bill(self):
        for days, months in [(28, 12), (29, 0), (365, 0)]:
            r = build_liquidity_ladder(
                [inst(balance="12000", days=days)],
                as_of_date=date(2026, 1, 31),
                monthly_essential_spend_gbp=D(1000),
            )
            self.assertEqual(r.emergency_months_covered, months)
            self.assertEqual(r.balance_months, 12)

    def test_fscs_effective_date(self):
        items = [inst(balance="130000")]
        for day, excess in [(date(2025, 11, 30), 45000), (date(2025, 12, 1), 10000)]:
            r = build_liquidity_ladder(items, as_of_date=day)
            self.assertEqual(r.total_unprotected_cash_gbp, excess)

    def test_emergency_months(self) -> None:
        report = build_liquidity_ladder(
            self.portfolio(),
            as_of_date=AS_OF,
            monthly_essential_spend_gbp=D("2500"),
        )
        self.assertEqual(report.emergency_months_covered, D("20"))
        none = build_liquidity_ladder(self.portfolio(), as_of_date=AS_OF)
        self.assertIsNone(none.emergency_months_covered)
        with self.assertRaises(LiquidityLadderInputError):
            build_liquidity_ladder(
                self.portfolio(),
                as_of_date=AS_OF,
                monthly_essential_spend_gbp=D("0"),
            )

    def test_fscs_and_obligations_in_report(self) -> None:
        items = [
            inst("A1", institution="Bank A", balance="90000"),
            inst("A2", institution="Bank A", balance="10000"),
        ]
        report = build_liquidity_ladder(
            items,
            as_of_date=AS_OF,
            obligations=[
                obligation("Deposit", date(2026, 7, 1), "120000"),
                obligation("Fees", date(2026, 6, 15), "5000"),
            ],
        )
        self.assertEqual(report.total_unprotected_cash_gbp, D("0"))
        self.assertEqual(report.fscs_exposures[0].unprotected_gbp, D("0"))
        self.assertEqual(
            [c.label for c in report.obligation_coverages], ["Fees", "Deposit"]
        )
        self.assertEqual(report.unfunded_obligations_gbp, D("25000"))

    def test_shared_psa_not_double_counted(self) -> None:
        items = [
            inst("A", balance="10000", gross="4"),
            inst("B", institution="Bank B", balance="10000", gross="4"),
        ]
        report = build_liquidity_ladder(
            items, as_of_date=AS_OF, personal_savings_allowance_gbp=D("500")
        )
        # interest 800, PSA 500, taxable 300 at 45% = 135; net 665
        self.assertEqual(report.annual_net_income_gbp, D("665"))

    def test_empty_portfolio(self) -> None:
        report = build_liquidity_ladder([], as_of_date=AS_OF)
        self.assertEqual(report.total_liquid_gbp, D("0"))
        self.assertEqual(report.weighted_gross_yield_pct, D("0"))
        self.assertEqual(len(report.buckets), 5)
        self.assertEqual(report.fscs_exposures, ())
        self.assertEqual(report.unfunded_obligations_gbp, D("0"))

    def test_bad_inputs(self) -> None:
        with self.assertRaises(TypeError):
            build_liquidity_ladder("cash", as_of_date=AS_OF)  # type: ignore[arg-type]
        with self.assertRaises(TypeError):
            build_liquidity_ladder([], as_of_date=datetime(2026, 6, 1))  # type: ignore[arg-type]
        with self.assertRaises(TypeError):
            build_liquidity_ladder([object()], as_of_date=AS_OF)  # type: ignore[list-item]


if __name__ == "__main__":
    unittest.main()
