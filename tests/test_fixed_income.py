"""Synthetic-data tests for the Decimal fixed-income analytics engine."""

import dataclasses
import json
import unittest
from datetime import date, datetime
from decimal import Decimal as D
from decimal import localcontext
from typing import Any

from alpholio.fixed_income import (
    BondAnalytics,
    FixedIncomeInputError,
    GiltLadderResult,
    GiltSpec,
    LinkerAnalytics,
    build_gilt_ladder,
    linker_real_yield,
    price_and_risk,
)

SETTLE = date(2026, 6, 7)


def gilt(**overrides: Any) -> GiltSpec:
    base = {
        "isin_or_code": "SYN000000001",
        "name": "Synthetic 4% Gilt 2030",
        "coupon_rate_pct": D(4),
        "maturity_date": date(2030, 6, 7),
        "clean_price_per_100": D(100),
    }
    base.update(overrides)
    return GiltSpec(**base)


# Deliberately ill-typed calls go through Any so runtime rejection is tested.
ANY_GILT: Any = GiltSpec
ANY_PRICE: Any = price_and_risk
ANY_LADDER: Any = build_gilt_ladder
ANY_LINKER: Any = linker_real_yield


def pv(amounts, times, y_pct, freq=2):
    with localcontext() as ctx:
        ctx.prec = 50
        base = 1 + (y_pct / 100) / freq
        return sum(
            (cf / base ** (t * freq) for cf, t in zip(amounts, times, strict=True)),
            D(0),
        )


def close(test, a, b, tol="1e-25"):
    test.assertLessEqual(abs(D(a) - D(b)), D(tol), f"{a} != {b}")


class GiltSpecTests(unittest.TestCase):
    def test_defaults_and_frozen(self):
        g = gilt()
        self.assertEqual(g.face_value_gbp, D(100))
        self.assertEqual(g.payments_per_year, 2)
        self.assertTrue(g.is_uk_gilt)
        self.assertFalse(g.is_index_linked)
        self.assertEqual(g.index_ratio, D(1))
        with self.assertRaises(dataclasses.FrozenInstanceError):
            g.name = "changed"  # type: ignore[misc]

    def test_float_inputs_raise_type_error(self):
        for field in (
            "coupon_rate_pct",
            "clean_price_per_100",
            "face_value_gbp",
            "index_ratio",
        ):
            with self.subTest(field=field), self.assertRaises(TypeError):
                ANY_GILT(**{**gilt().to_dict(), field: 1.5})
        with self.assertRaises(TypeError):
            ANY_GILT(**{**gilt().to_dict(), "payments_per_year": 2.0})
        with self.assertRaises(TypeError):
            ANY_GILT(**{**gilt().to_dict(), "payments_per_year": True})

    def test_invalid_values(self):
        bad = [
            {"coupon_rate_pct": D("-0.1")},
            {"clean_price_per_100": D(0)},
            {"face_value_gbp": D(-5)},
            {"index_ratio": D(0)},
            {"payments_per_year": 3},
            {"coupon_rate_pct": D("NaN")},
            {"clean_price_per_100": D("Infinity")},
            {"name": "  "},
            {"isin_or_code": ""},
        ]
        for kw in bad:
            with self.subTest(kw=kw), self.assertRaises(FixedIncomeInputError):
                gilt(**kw)
        self.assertTrue(issubclass(FixedIncomeInputError, ValueError))

    def test_wrong_types(self):
        with self.assertRaises(TypeError):
            ANY_GILT(**{**gilt().to_dict(), "maturity_date": "2030-06-07"})
        with self.assertRaises(TypeError):
            ANY_GILT(**{**gilt().to_dict(), "maturity_date": datetime(2030, 6, 7)})
        with self.assertRaises(TypeError):
            ANY_GILT(**{**gilt().to_dict(), "is_uk_gilt": 1})
        with self.assertRaises(TypeError):
            ANY_GILT(**{**gilt().to_dict(), "coupon_rate_pct": "4"})

    def test_int_inputs_are_promoted(self):
        g = gilt(coupon_rate_pct=4, clean_price_per_100=99)
        self.assertEqual(price_and_risk(g, SETTLE).clean_price_per_100, D(99))
        close(self, price_and_risk(g, SETTLE).ytm_pct, D(4), "0.5")

    def test_to_dict_serialises_strings(self):
        d = gilt(maturity_date=date(2031, 1, 31)).to_dict()
        self.assertEqual(d["maturity_date"], "2031-01-31")
        self.assertEqual(d["coupon_rate_pct"], "4")
        json.dumps(d)


class PricingTests(unittest.TestCase):
    def test_par_bond_on_coupon_date_yields_coupon(self):
        a = price_and_risk(gilt(), SETTLE)
        close(self, a.ytm_pct, D(4))
        self.assertEqual(a.accrued_interest_per_100, 0)
        self.assertEqual(a.dirty_price_per_100, D(100))
        self.assertEqual(a.remaining_coupons, 8)
        self.assertEqual(a.previous_coupon_date, SETTLE)
        self.assertEqual(a.next_coupon_date, date(2026, 12, 7))
        # Coupon paid on settlement belongs to the seller.
        self.assertEqual(a.cashflows[0].payment_date, date(2026, 12, 7))

    def test_par_bond_after_tax(self):
        a = price_and_risk(gilt(), SETTLE)
        # Coupons taxed at 45%, redemption equals cost: 4% x 0.55 = 2.2%.
        close(self, a.after_tax_ytm_pct, D("2.2"))
        close(self, a.gross_equivalent_savings_rate_pct, D(4))
        self.assertEqual(a.total_coupon_gbp, D(16))
        self.assertEqual(a.total_tax_on_coupons_gbp, D("7.20"))
        self.assertEqual(a.pull_to_par_gain_gbp, 0)

    def test_discount_bond_matches_closed_form(self):
        # 1% coupon, 2 years, settled on a coupon date, clean 96.
        b = gilt(
            coupon_rate_pct=D(1),
            maturity_date=date(2028, 6, 7),
            clean_price_per_100=D(96),
        )
        a = price_and_risk(b, SETTLE)
        amounts = [D("0.5")] * 4
        amounts[-1] += 100
        times = [D(k) / 2 for k in range(1, 5)]
        close(self, pv(amounts, times, a.ytm_pct), D(96), "1e-30")
        self.assertGreater(a.ytm_pct, D(1))

    def test_zero_coupon_closed_form(self):
        b = gilt(
            coupon_rate_pct=D(0),
            maturity_date=date(2029, 6, 7),
            clean_price_per_100=D(90),
        )
        a = price_and_risk(b, SETTLE)
        with localcontext() as ctx:
            ctx.prec = 50
            expected = 2 * ((D(100) / D(90)) ** (D(1) / 6) - 1) * 100
        close(self, a.ytm_pct, expected, "1e-30")
        close(self, a.macaulay_duration_years, D(3), "1e-30")

    def test_accrued_interest_act_act(self):
        b = gilt(maturity_date=date(2029, 1, 31), coupon_rate_pct=D(1))
        settlement = date(2026, 12, 28)
        a = price_and_risk(b, settlement)
        self.assertEqual(a.previous_coupon_date, date(2026, 7, 31))
        self.assertEqual(a.next_coupon_date, date(2027, 1, 31))
        period = (date(2027, 1, 31) - date(2026, 7, 31)).days
        elapsed = (settlement - date(2026, 7, 31)).days
        close(self, a.accrued_interest_per_100, D("0.5") * elapsed / period)
        close(
            self,
            a.dirty_price_per_100,
            a.clean_price_per_100 + a.accrued_interest_per_100,
        )
        # Fractional first period: repricing at the solved yield recovers dirty.
        w = D(period - elapsed) / period
        amounts = [D("0.5")] * a.remaining_coupons
        amounts[-1] += 100
        times = [(w + k) / 2 for k in range(a.remaining_coupons)]
        close(self, pv(amounts, times, a.ytm_pct), a.dirty_price_per_100, "1e-24")

    def test_month_end_schedule_keeps_anchor_day(self):
        b = gilt(maturity_date=date(2028, 8, 31))
        a = price_and_risk(b, date(2027, 3, 1))
        dates = [c.payment_date for c in a.cashflows]
        self.assertEqual(
            dates,
            [date(2027, 8, 31), date(2028, 2, 29), date(2028, 8, 31)],
        )
        self.assertEqual(a.previous_coupon_date, date(2027, 2, 28))

    def test_duration_convexity_dv01(self):
        a = price_and_risk(gilt(), SETTLE)
        self.assertLess(a.modified_duration_years, a.macaulay_duration_years)
        self.assertLess(a.macaulay_duration_years, D(4))
        close(
            self,
            a.modified_duration_years,
            a.macaulay_duration_years / (1 + a.ytm_pct / 200),
        )
        close(
            self,
            a.dv01_per_100,
            a.modified_duration_years * a.dirty_price_per_100 / 10000,
        )
        # Numerical check of modified duration with a 1bp bump.
        amounts = [D(2)] * 8
        amounts[-1] += 100
        times = [D(k) / 2 for k in range(1, 9)]
        up = pv(amounts, times, a.ytm_pct + D("0.01"))
        down = pv(amounts, times, a.ytm_pct - D("0.01"))
        numeric = (down - up) / (2 * a.dirty_price_per_100 * D("0.0001"))
        close(self, a.modified_duration_years, numeric, "1e-6")
        self.assertGreater(a.convexity, 0)

    def test_face_value_scales_cash(self):
        a = price_and_risk(
            gilt(face_value_gbp=D(25000), clean_price_per_100=D(98)), SETTLE
        )
        self.assertEqual(a.total_cost_gbp, D(24500))
        self.assertEqual(a.redemption_gbp, D(25000))
        self.assertEqual(a.total_coupon_gbp, D(4000))
        self.assertEqual(a.pull_to_par_gain_gbp, D(500))

    def test_index_linked_scales_by_index_ratio(self):
        plain = price_and_risk(gilt(clean_price_per_100=D(97)), date(2026, 9, 7))
        linker = price_and_risk(
            gilt(
                clean_price_per_100=D(97),
                is_index_linked=True,
                index_ratio=D("1.25"),
            ),
            date(2026, 9, 7),
        )
        close(self, linker.dirty_price_per_100, plain.dirty_price_per_100 * D("1.25"))
        close(
            self,
            linker.accrued_interest_per_100,
            plain.accrued_interest_per_100 * D("1.25"),
        )
        self.assertEqual(linker.redemption_gbp, D(125))
        close(self, linker.ytm_pct, plain.ytm_pct)

    def test_annual_frequency(self):
        b = gilt(payments_per_year=1, coupon_rate_pct=D(3), clean_price_per_100=D(100))
        a = price_and_risk(b, SETTLE)
        self.assertEqual(a.remaining_coupons, 4)
        close(self, a.ytm_pct, D(3))


class TaxTests(unittest.TestCase):
    def discount(self, **kw: Any) -> GiltSpec:
        return gilt(
            coupon_rate_pct=D("0.5"),
            maturity_date=date(2029, 6, 7),
            clean_price_per_100=D(92),
            face_value_gbp=D(10000),
            **kw,
        )

    def test_uk_gilt_pull_to_par_is_cgt_free(self):
        a = price_and_risk(self.discount(), SETTLE)
        self.assertEqual(a.pull_to_par_gain_gbp, D(800))
        self.assertEqual(a.cgt_on_pull_to_par_gbp, 0)
        self.assertGreater(a.after_tax_ytm_pct, D(0))
        assert a.tax_saved_vs_savings_gbp is not None
        self.assertGreater(a.tax_saved_vs_savings_gbp, 0)

    def test_non_gilt_pays_cgt_on_gain(self):
        g = price_and_risk(self.discount(), SETTLE)
        c = price_and_risk(self.discount(is_uk_gilt=False), SETTLE)
        self.assertEqual(c.cgt_on_pull_to_par_gbp, D("192.00"))
        self.assertEqual(
            c.cashflows[-1].tax_gbp, c.cashflows[-1].coupon_gbp * D("0.45") + D(192)
        )
        self.assertLess(c.after_tax_ytm_pct, g.after_tax_ytm_pct)

    def test_capital_loss_has_no_credit(self):
        b = gilt(clean_price_per_100=D(105), is_uk_gilt=False)
        a = price_and_risk(b, SETTLE)
        self.assertEqual(a.pull_to_par_gain_gbp, D(-5))
        self.assertEqual(a.cgt_on_pull_to_par_gbp, 0)

    def test_after_tax_ytm_reprices_after_tax_flows(self):
        a = price_and_risk(self.discount(is_uk_gilt=False), date(2026, 8, 20))
        amounts = [c.after_tax_amount_gbp for c in a.cashflows]
        times = [c.years_from_settlement for c in a.cashflows]
        close(self, pv(amounts, times, a.after_tax_ytm_pct), a.total_cost_gbp, "1e-28")
        close(
            self,
            a.gross_equivalent_savings_rate_pct,
            a.after_tax_ytm_pct / D("0.55"),
        )

    def test_psa_is_applied_per_tax_year(self):
        # Coupons of 250 on 10,000 nominal at 5%: two per UK tax year.
        b = gilt(coupon_rate_pct=D(5), face_value_gbp=D(10000))
        none = price_and_risk(b, SETTLE)
        psa = price_and_risk(b, SETTLE, psa_remaining_gbp=D(300))
        # UK tax years touched: 2026/27 (Dec 2026), 2027/28, 2028/29, 2029/30
        # (Jun + Dec each) and 2030/31 (Jun 2030): 250+300+300+300+250 = 1400
        # sheltered at 45%.
        self.assertEqual(
            none.total_tax_on_coupons_gbp - psa.total_tax_on_coupons_gbp, D("630.00")
        )
        big = price_and_risk(b, SETTLE, psa_remaining_gbp=D(100000))
        self.assertEqual(big.total_tax_on_coupons_gbp, 0)
        close(self, big.after_tax_ytm_pct, big.ytm_pct)

    def test_psa_shared_within_tax_year_in_date_order(self):
        # Maturity 5 Apr: coupons 5 Oct 2026 and 5 Apr 2027 are both in 2026/27.
        b = gilt(
            coupon_rate_pct=D(5),
            face_value_gbp=D(10000),
            maturity_date=date(2028, 4, 5),
        )
        a = price_and_risk(b, SETTLE, psa_remaining_gbp=D(300))
        self.assertEqual(
            [c.payment_date for c in a.cashflows][:2],
            [date(2026, 10, 5), date(2027, 4, 5)],
        )
        self.assertEqual(a.cashflows[0].tax_gbp, 0)
        self.assertEqual(a.cashflows[1].tax_gbp, D(200) * D("0.45"))
        # 5 Oct 2027 starts a new tax year with a fresh allowance.
        self.assertEqual(a.cashflows[2].tax_gbp, 0)

    def test_zero_tax_rate(self):
        a = price_and_risk(gilt(), SETTLE, marginal_income_tax_pct=D(0))
        close(self, a.after_tax_ytm_pct, a.ytm_pct)
        close(self, a.gross_equivalent_savings_rate_pct, a.ytm_pct)

    def test_hundred_percent_tax_has_no_gross_equivalent(self):
        a = price_and_risk(gilt(), SETTLE, marginal_income_tax_pct=D(100))
        self.assertIsNone(a.gross_equivalent_savings_rate_pct)
        self.assertIsNone(a.tax_saved_vs_savings_gbp)
        self.assertIsNone(a.to_dict()["tax_saved_vs_savings_gbp"])

    def test_invalid_arguments(self):
        with self.assertRaises(TypeError):
            ANY_PRICE(gilt(), SETTLE, marginal_income_tax_pct=45.0)
        with self.assertRaises(TypeError):
            ANY_PRICE(gilt(), SETTLE, psa_remaining_gbp=1.0)
        with self.assertRaises(TypeError):
            ANY_PRICE(gilt(), "2026-06-07")
        with self.assertRaises(TypeError):
            ANY_PRICE("not a bond", SETTLE)
        for kw in (
            {"marginal_income_tax_pct": D(-1)},
            {"marginal_income_tax_pct": D(101)},
            {"cgt_rate_pct": D(150)},
            {"psa_remaining_gbp": D(-1)},
        ):
            with self.subTest(kw=kw), self.assertRaises(FixedIncomeInputError):
                price_and_risk(gilt(), SETTLE, **kw)
        with self.assertRaises(FixedIncomeInputError):
            price_and_risk(gilt(), date(2030, 6, 7))
        with self.assertRaises(FixedIncomeInputError):
            price_and_risk(gilt(), date(2031, 1, 1))

    def test_results_are_frozen_and_serialisable(self):
        a = price_and_risk(gilt(), SETTLE)
        self.assertIsInstance(a, BondAnalytics)
        with self.assertRaises(dataclasses.FrozenInstanceError):
            a.ytm_pct = D(0)  # type: ignore[misc]
        d = a.to_dict()
        self.assertEqual(d["settlement_date"], "2026-06-07")
        self.assertIsInstance(d["ytm_pct"], str)
        flows = d["cashflows"]
        assert isinstance(flows, list)
        self.assertEqual(flows[0]["payment_date"], "2026-12-07")
        json.dumps(d)


class LadderTests(unittest.TestCase):
    def candidates(self):
        return [
            gilt(
                isin_or_code="SYNC",
                name="Synthetic C",
                maturity_date=date(2031, 3, 7),
                clean_price_per_100=D(101),
            ),
            gilt(
                isin_or_code="SYNA",
                name="Synthetic A",
                maturity_date=date(2028, 1, 31),
                coupon_rate_pct=D(1),
                clean_price_per_100=D(96),
            ),
            gilt(
                isin_or_code="SYNB",
                name="Synthetic B",
                maturity_date=date(2029, 9, 7),
                coupon_rate_pct=D(2),
                clean_price_per_100=D("97.5"),
            ),
        ]

    def test_equal_cost(self):
        r = build_gilt_ladder(self.candidates(), date(2026, 12, 28), D(30000))
        self.assertIsInstance(r, GiltLadderResult)
        self.assertEqual([x.isin_or_code for x in r.rungs], ["SYNA", "SYNB", "SYNC"])
        for rung in r.rungs:
            close(self, rung.total_cost_gbp, D(10000))
            close(
                self,
                rung.face_value_gbp * rung.dirty_price_per_100 / 100,
                rung.total_cost_gbp,
            )
        close(self, r.total_cost_gbp, D(30000))
        total = sum(x.ytm_pct * x.total_cost_gbp for x in r.rungs) / r.total_cost_gbp
        close(self, r.weighted_average_ytm_pct, total)
        close(
            self,
            r.gross_equivalent_savings_rate_pct,
            r.weighted_after_tax_ytm_pct / D("0.55"),
        )

    def test_equal_maturity_proceeds(self):
        r = build_gilt_ladder(
            self.candidates(),
            date(2026, 12, 28),
            D(30000),
            allocation_mode="equal_maturity_proceeds",
        )
        payouts = [x.maturity_payout_gbp for x in r.rungs]
        close(self, payouts[0], payouts[1])
        close(self, payouts[1], payouts[2])
        close(self, sum(x.total_cost_gbp for x in r.rungs), D(30000))
        close(self, sum(x.allocation_pct for x in r.rungs), D(100))

    def test_single_rung_matches_price_and_risk(self):
        b = gilt(face_value_gbp=D(1))
        r = build_gilt_ladder([b], SETTLE, D(5000))
        a = price_and_risk(b, SETTLE)
        self.assertEqual(len(r.rungs), 1)
        close(self, r.rungs[0].after_tax_ytm_pct, a.after_tax_ytm_pct)
        close(self, r.weighted_modified_duration_years, a.modified_duration_years)
        json.dumps(r.to_dict())

    def test_invalid_ladder_inputs(self):
        with self.assertRaises(FixedIncomeInputError):
            build_gilt_ladder([], SETTLE, D(100))
        with self.assertRaises(FixedIncomeInputError):
            build_gilt_ladder(self.candidates(), SETTLE, D(0))
        with self.assertRaises(FixedIncomeInputError):
            ANY_LADDER(self.candidates(), SETTLE, D(100), allocation_mode="equal_face")
        with self.assertRaises(TypeError):
            ANY_LADDER(self.candidates(), SETTLE, 100.0)
        with self.assertRaises(TypeError):
            ANY_LADDER(["x"], SETTLE, D(100))
        with self.assertRaises(FixedIncomeInputError):
            build_gilt_ladder(self.candidates(), date(2035, 1, 1), D(100))


class LinkerTests(unittest.TestCase):
    def test_par_linker_real_yield_equals_coupon(self):
        a = linker_real_yield(D(100), D("0.125"), D(5))
        self.assertIsInstance(a, LinkerAnalytics)
        close(self, a.real_ytm_pct, D("0.125"))
        self.assertEqual(a.remaining_coupons, 10)
        self.assertEqual(a.real_accrued_interest_per_100, 0)
        self.assertIsNone(a.breakeven_inflation_pct)

    def test_breakeven_fisher(self):
        a = linker_real_yield(D(100), D("0.125"), D(5), nominal_ytm_pct=D(4))
        with localcontext() as ctx:
            ctx.prec = 40
            expected = ((1 + D("0.04")) / (1 + a.real_ytm_pct / 100) - 1) * 100
        close(self, a.breakeven_inflation_pct, expected)
        assert a.breakeven_inflation_pct is not None
        self.assertGreater(a.breakeven_inflation_pct, D("3.8"))
        self.assertLess(a.breakeven_inflation_pct, D("3.9"))

    def test_index_ratio_scales_cash_values(self):
        a = linker_real_yield(D(98), D("0.5"), D("4.25"), index_ratio=D("1.3"))
        close(
            self,
            a.inflation_adjusted_dirty_price_per_100,
            a.real_dirty_price_per_100 * D("1.3"),
        )
        self.assertEqual(a.inflation_adjusted_redemption_per_100, D("130.0"))
        # 8.5 periods: 9 coupons, next in half a period, half a coupon accrued.
        self.assertEqual(a.remaining_coupons, 9)
        self.assertEqual(a.real_accrued_interest_per_100, D("0.125"))

    def test_discount_linker_real_yield_above_coupon(self):
        a = linker_real_yield(D(95), D("0.125"), D(5))
        self.assertGreater(a.real_ytm_pct, D("0.125"))
        amounts = [D("0.0625")] * 10
        amounts[-1] += 100
        times = [D(k) / 2 for k in range(1, 11)]
        close(self, pv(amounts, times, a.real_ytm_pct), D(95), "1e-30")
        json.dumps(a.to_dict())

    def test_consistent_with_dated_engine(self):
        b = gilt(
            coupon_rate_pct=D("0.125"),
            clean_price_per_100=D(96),
            maturity_date=date(2031, 6, 7),
            is_index_linked=True,
            index_ratio=D("1.2"),
        )
        dated = price_and_risk(b, SETTLE)
        a = linker_real_yield(D(96), D("0.125"), D(5), index_ratio=D("1.2"))
        close(self, a.real_ytm_pct, dated.ytm_pct)
        close(self, a.inflation_adjusted_dirty_price_per_100, dated.dirty_price_per_100)

    def test_invalid_linker_inputs(self):
        with self.assertRaises(TypeError):
            ANY_LINKER(100.0, D("0.125"), D(5))
        with self.assertRaises(TypeError):
            ANY_LINKER(D(100), D("0.125"), 5.0)
        for args in (
            (D(0), D("0.125"), D(5)),
            (D(100), D(-1), D(5)),
            (D(100), D("0.125"), D(0)),
        ):
            with self.subTest(args=args), self.assertRaises(FixedIncomeInputError):
                linker_real_yield(*args)
        with self.assertRaises(FixedIncomeInputError):
            linker_real_yield(D(100), D("0.125"), D(5), index_ratio=D(0))
        with self.assertRaises(FixedIncomeInputError):
            linker_real_yield(D(100), D("0.125"), D(5), payments_per_year=5)
        with self.assertRaises(FixedIncomeInputError):
            linker_real_yield(D(100), D("0.125"), D(5), nominal_ytm_pct=D(-100))


if __name__ == "__main__":
    unittest.main()
