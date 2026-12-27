"""Synthetic tests for the Decimal-exact UK net-worth balance sheet engine.

All figures, names and identifiers below are invented for testing.
"""

import dataclasses
import json
import unittest
from datetime import date, datetime
from decimal import Decimal as D
from typing import Any, cast

from alpholio.net_worth import (
    AssetItem,
    LiabilityItem,
    NetWorthInputError,
    NetWorthSnapshot,
    compare_net_worth_snapshots,
    compute_net_worth,
    evaluate_milestones,
)

D1 = date(2025, 12, 26)
D2 = date(2026, 12, 26)


def call_bad(*args: Any, **kwargs: Any) -> Any:
    """Call a constructor/function with deliberately mistyped arguments."""
    fn, rest = args[0], args[1:]
    return fn(*rest, **kwargs)


def asset(id_, cls, wrapper, liquidity, value, **kw):
    return AssetItem(
        id=id_,
        name=f"Synthetic {id_}",
        asset_class=cls,
        wrapper=wrapper,
        liquidity=liquidity,
        currency=kw.pop("currency", "GBP"),
        value_native=D(value) if isinstance(value, str) else value,
        **kw,
    )


def liability(id_, cls, balance, **kw):
    return LiabilityItem(
        id=id_,
        name=f"Synthetic {id_}",
        liability_class=cls,
        currency=kw.pop("currency", "GBP"),
        balance_native=D(balance) if isinstance(balance, str) else balance,
        **kw,
    )


def sample(as_of=D2, **kw):
    assets = (
        asset("a-cash", "cash", "bank", "instant", "12000.00"),
        asset("a-notice", "cash", "bank", "notice", "3000"),
        asset("a-isa", "equities", "isa", "t_plus_2", "40000"),
        asset("a-gia", "bonds", "gia", "t_plus_2", "8000"),
        asset(
            "a-usd",
            "equities",
            "gia",
            "t_plus_2",
            "10000",
            currency="USD",
            fx_to_gbp=D("0.80"),
        ),
        asset("a-sipp", "pension", "sipp", "locked_pension", "50000"),
        asset("a-home", "property", "primary_residence", "illiquid", "500000"),
        asset("a-btl", "property", "btl_property", "illiquid", "250000"),
        asset("a-rsu-v", "equity_comp", "unwrapped", "t_plus_2", "5000"),
        asset("a-rsu-u", "equity_comp", "unwrapped", "illiquid", "20000", vested=False),
    )
    liabilities = (
        liability(
            "l-home",
            "mortgage_primary",
            "300000",
            apr_pct=D("4.0"),
            monthly_payment_gbp=D("1500"),
            linked_asset_id="a-home",
        ),
        liability(
            "l-btl",
            "mortgage_btl",
            "150000",
            apr_pct=D("5.0"),
            monthly_payment_gbp=D("700"),
            linked_asset_id="a-btl",
        ),
        liability("l-card", "credit_card", "2000", apr_pct=D("20")),
        liability("l-student", "student_loan", "10000"),
    )
    return NetWorthSnapshot(as_of=as_of, assets=assets, liabilities=liabilities, **kw)


class ModelTests(unittest.TestCase):
    def test_defaults_and_frozen(self):
        a = asset("x", "cash", "bank", "instant", "1")
        self.assertEqual(a.fx_to_gbp, D(1))
        self.assertTrue(a.vested)
        self.assertIsNone(a.cost_basis_gbp)
        with self.assertRaises(dataclasses.FrozenInstanceError):
            setattr(a, "name", "changed")
        snap = call_bad(NetWorthSnapshot, D1, [a])
        self.assertIsInstance(snap.assets, tuple)
        self.assertEqual(snap.liabilities, ())
        self.assertFalse(snap.include_unvested)

    def test_int_values_normalised_to_decimal(self):
        a = asset("x", "cash", "bank", "instant", 5)
        self.assertEqual(a.value_native, D(5))
        self.assertIsInstance(a.value_native, D)

    def test_float_inputs_raise_type_error(self):
        with self.assertRaises(TypeError):
            asset("x", "cash", "bank", "instant", 1.5)
        with self.assertRaises(TypeError):
            asset(
                "x", "equities", "gia", "t_plus_2", "1", currency="USD", fx_to_gbp=1.2
            )
        with self.assertRaises(TypeError):
            liability("y", "credit_card", 2.0)
        with self.assertRaises(TypeError):
            liability("y", "credit_card", "2", apr_pct=19.9)
        with self.assertRaises(TypeError):
            sample(monthly_core_expenses_gbp=1000.0)
        stmt = compute_net_worth(sample())
        with self.assertRaises(TypeError):
            call_bad(evaluate_milestones, stmt, 100000.0)
        with self.assertRaises(TypeError):
            call_bad(compare_net_worth_snapshots, sample(D1), sample(D2), 10.0)

    def test_invalid_asset_values_rejected(self):
        bad_cases = [
            dict(value="-1"),
            dict(value=D("NaN")),
            dict(value=D("Infinity")),
            dict(value=True),
            dict(value=None),
        ]
        for case in bad_cases:
            with self.subTest(case=case), self.assertRaises(NetWorthInputError):
                asset("x", "cash", "bank", "instant", case["value"])
        with self.assertRaises(ValueError):
            asset("x", "cash", "bank", "instant", "-1")
        with self.assertRaises(NetWorthInputError):
            call_bad(
                AssetItem, "x", "Synthetic x", "cash", "bank", "instant", "GBP", "12"
            )

    def test_invalid_categories_and_currency_rejected(self):
        for kwargs in (
            dict(cls="crypto"),
            dict(wrapper="offshore"),
            dict(liquidity="weekly"),
        ):
            args = dict(cls="cash", wrapper="bank", liquidity="instant")
            args.update(kwargs)
            with self.subTest(kwargs=kwargs), self.assertRaises(NetWorthInputError):
                asset("x", args["cls"], args["wrapper"], args["liquidity"], "1")
        for ccy in ("gbp", "GB", "POUND", 1):
            with self.subTest(ccy=ccy), self.assertRaises(NetWorthInputError):
                asset("x", "cash", "bank", "instant", "1", currency=ccy)
        with self.assertRaises(NetWorthInputError):
            asset("x", "cash", "bank", "instant", "1", fx_to_gbp=D("1.1"))
        with self.assertRaises(NetWorthInputError):
            asset(
                "x", "equities", "gia", "t_plus_2", "1", currency="USD", fx_to_gbp=D(0)
            )
        with self.assertRaises(NetWorthInputError):
            asset("x", "cash", "bank", "instant", "1", vested="yes")
        with self.assertRaises(NetWorthInputError):
            asset("", "cash", "bank", "instant", "1")

    def test_invalid_liabilities_rejected(self):
        with self.assertRaises(NetWorthInputError):
            liability("y", "payday", "1")
        with self.assertRaises(NetWorthInputError):
            liability("y", "credit_card", "-1")
        with self.assertRaises(NetWorthInputError):
            liability("y", "credit_card", "1", apr_pct=D(-1))
        with self.assertRaises(NetWorthInputError):
            liability("y", "credit_card", "1", linked_asset_id="")

    def test_snapshot_validation(self):
        a = asset("x", "cash", "bank", "instant", "1")
        with self.assertRaises(NetWorthInputError):
            NetWorthSnapshot(datetime(2026, 1, 1), (a,))
        with self.assertRaises(NetWorthInputError):
            call_bad(NetWorthSnapshot, "2026-01-01", (a,))
        with self.assertRaises(NetWorthInputError):
            NetWorthSnapshot(D1, (a, a))
        with self.assertRaises(NetWorthInputError):
            NetWorthSnapshot(D1, (a,), (liability("y", "other", "1"),) * 2)
        with self.assertRaises(NetWorthInputError):
            NetWorthSnapshot(
                D1, (a,), (liability("y", "other", "1", linked_asset_id="missing"),)
            )
        with self.assertRaises(NetWorthInputError):
            call_bad(NetWorthSnapshot, D1, ("not an asset",))
        with self.assertRaises(NetWorthInputError):
            NetWorthSnapshot(D1, (a,), monthly_core_expenses_gbp=D(0))
        with self.assertRaises(NetWorthInputError):
            call_bad(NetWorthSnapshot, D1, (a,), include_unvested=1)
        linked = NetWorthSnapshot(
            D1, (a,), (liability("y", "other", "1", linked_asset_id="x"),)
        )
        self.assertEqual(linked.liabilities[0].linked_asset_id, "x")


class ComputeTests(unittest.TestCase):
    def setUp(self):
        self.stmt = compute_net_worth(sample(monthly_core_expenses_gbp=D("2000")))

    def test_totals_exclude_unvested_by_default(self):
        s = self.stmt
        # 12000 + 3000 + 40000 + 8000 + 8000 + 50000 + 500000 + 250000 + 5000
        self.assertEqual(s.total_assets_gbp, D("876000.00"))
        self.assertEqual(s.total_liabilities_gbp, D("462000"))
        self.assertEqual(s.net_worth_gbp, D("414000.00"))
        self.assertEqual(s.unvested_equity_gbp, D("20000"))

    def test_include_unvested(self):
        s = compute_net_worth(sample(include_unvested=True))
        self.assertEqual(s.total_assets_gbp, D("896000.00"))
        self.assertEqual(s.net_worth_gbp, D("434000.00"))
        self.assertEqual(s.unvested_equity_gbp, D("20000"))
        # Investable net worth never counts unvested equity.
        self.assertEqual(s.investable_net_worth_gbp, self.stmt.investable_net_worth_gbp)

    def test_liquidity_and_investable(self):
        s = self.stmt
        # instant cash 12000 + t_plus_2 (40000 + 8000 + 8000 + 5000)
        self.assertEqual(s.liquid_assets_gbp, D("73000.00"))
        # minus credit card 2000 (student loan and mortgages are long-term)
        self.assertEqual(s.liquid_net_worth_gbp, D("71000.00"))
        # vested non-primary assets 376000 - non-primary-mortgage debt 162000
        self.assertEqual(s.investable_net_worth_gbp, D("214000.00"))

    def test_property(self):
        s = self.stmt
        self.assertEqual(s.property_gross_gbp, D("750000"))
        self.assertEqual(s.property_debt_gbp, D("450000"))
        self.assertEqual(s.property_equity_gbp, D("300000"))
        self.assertEqual(s.property_ltv_pct, D("60"))

    def test_breakdowns_sum_to_total(self):
        s = self.stmt
        for breakdown in (
            s.by_asset_class,
            s.by_wrapper,
            s.by_tax_bucket,
            s.by_liquidity,
            s.by_currency,
        ):
            amounts = sum((e.amount_gbp for e in breakdown.values()), D(0))
            self.assertEqual(amounts, s.total_assets_gbp)
            shares = sum((e.share_pct for e in breakdown.values()), D(0))
            self.assertEqual(shares, D(100))
        self.assertEqual(s.by_asset_class["cash"].amount_gbp, D("15000.00"))
        self.assertEqual(s.by_asset_class["equities"].amount_gbp, D("48000.00"))
        self.assertEqual(s.by_currency["USD"].amount_gbp, D("8000.00"))
        self.assertEqual(s.by_currency["GBP"].amount_gbp, D("868000.00"))
        self.assertEqual(s.by_tax_bucket["tax_free"].amount_gbp, D("540000"))
        self.assertEqual(s.by_tax_bucket["tax_deferred"].amount_gbp, D("50000"))
        self.assertEqual(s.by_tax_bucket["taxable"].amount_gbp, D("286000.00"))
        self.assertEqual(s.by_liquidity["instant"].amount_gbp, D("12000.00"))
        self.assertNotIn("equity_comp", [k for k in s.by_wrapper])

    def test_ratios(self):
        s = self.stmt
        assert s.debt_to_asset_pct is not None
        self.assertLess(
            abs(s.debt_to_asset_pct - D("462000") * 100 / D("876000.00")),
            D("1e-25"),
        )
        self.assertEqual(s.emergency_runway_months, D("6"))
        self.assertEqual(s.monthly_debt_service_gbp, D("2200"))
        expected = (D("300000") * 4 + D("150000") * 5 + D("2000") * 20) / D("452000")
        assert s.weighted_avg_debt_apr_pct is not None
        self.assertLess(abs(s.weighted_avg_debt_apr_pct - expected), D("1e-25"))

    def test_runway_none_without_expenses(self):
        self.assertIsNone(compute_net_worth(sample()).emergency_runway_months)

    def test_empty_snapshot(self):
        s = compute_net_worth(NetWorthSnapshot(D1, ()))
        self.assertEqual(s.net_worth_gbp, D(0))
        self.assertIsNone(s.property_ltv_pct)
        self.assertIsNone(s.debt_to_asset_pct)
        self.assertIsNone(s.weighted_avg_debt_apr_pct)
        self.assertEqual(dict(s.by_asset_class), {})

    def test_negative_net_worth(self):
        snap = NetWorthSnapshot(
            D1,
            (asset("c", "cash", "bank", "instant", "100"),),
            (liability("d", "personal_loan", "350"),),
        )
        s = compute_net_worth(snap)
        self.assertEqual(s.net_worth_gbp, D("-250"))
        self.assertEqual(s.liquid_net_worth_gbp, D("-250"))

    def test_rejects_non_snapshot(self):
        with self.assertRaises(NetWorthInputError):
            call_bad(compute_net_worth, {})

    def test_results_are_decimal(self):
        s = self.stmt
        for name in (
            "total_assets_gbp",
            "net_worth_gbp",
            "liquid_net_worth_gbp",
            "investable_net_worth_gbp",
            "property_ltv_pct",
            "debt_to_asset_pct",
        ):
            self.assertIsInstance(getattr(s, name), D, name)


class SerialisationTests(unittest.TestCase):
    def test_statement_to_dict_is_json_ready(self):
        s = compute_net_worth(sample())
        data = s.to_dict()
        text = json.dumps(data)
        self.assertIn('"as_of": "2026-12-26"', text)
        self.assertEqual(data["as_of"], "2026-12-26")
        self.assertEqual(data["total_assets_gbp"], "876000.00")
        self.assertIsInstance(data["by_wrapper"], dict)
        self.assertEqual(cast(Any, data["by_wrapper"])["isa"]["amount_gbp"], "40000")

    def test_inputs_to_dict(self):
        snap = sample()
        data = snap.to_dict()
        json.dumps(data)
        self.assertEqual(cast(Any, data["assets"])[0]["value_native"], "12000.00")
        self.assertEqual(cast(Any, data["liabilities"])[0]["apr_pct"], "4.0")
        self.assertIsNone(data["monthly_core_expenses_gbp"])


class CompareTests(unittest.TestCase):
    def test_deltas_and_annualised_growth(self):
        earlier = NetWorthSnapshot(
            D1, (asset("c", "equities", "isa", "t_plus_2", "100000"),)
        )
        later = NetWorthSnapshot(
            date(2026, 12, 26),
            (asset("c", "equities", "isa", "t_plus_2", "110000"),),
        )
        d = compare_net_worth_snapshots(earlier, later, D("4000"))
        self.assertEqual(d.elapsed_days, 365)
        self.assertEqual(d.net_worth_delta_gbp, D("10000"))
        self.assertEqual(d.net_worth_delta_pct, D("10"))
        self.assertEqual(d.total_assets_delta_gbp, D("10000"))
        self.assertEqual(d.liquid_net_worth_delta_gbp, D("10000"))
        self.assertEqual(d.savings_contribution_gbp, D("4000"))
        self.assertEqual(d.market_and_revaluation_gbp, D("6000"))
        self.assertEqual(d.savings_share_pct, D("40"))
        expected = ((D("1.1") ** (D("365.25") / D(365))) - 1) * 100
        assert d.annualised_growth_pct is not None
        self.assertLess(abs(d.annualised_growth_pct - expected), D("1e-25"))
        self.assertIsInstance(d.annualised_growth_pct, D)

    def test_one_year_exact_day_count(self):
        earlier = NetWorthSnapshot(
            date(2024, 1, 1), (asset("c", "cash", "bank", "instant", "200"),)
        )
        # 2024 is a leap year: 366 days. Use a span of exactly 365.25? Not integral.
        later = NetWorthSnapshot(
            date(2025, 1, 1), (asset("c", "cash", "bank", "instant", "220"),)
        )
        d = compare_net_worth_snapshots(earlier, later)
        self.assertEqual(d.elapsed_days, 366)
        self.assertIsNone(d.savings_contribution_gbp)
        self.assertIsNone(d.market_and_revaluation_gbp)
        self.assertIsNone(d.savings_share_pct)
        assert d.annualised_growth_pct is not None
        self.assertGreater(d.annualised_growth_pct, D("9.9"))
        self.assertLess(d.annualised_growth_pct, D("10"))

    def test_liability_and_property_deltas(self):
        earlier = sample(D1)
        later_assets = tuple(
            dataclasses.replace(a, value_native=D("550000")) if a.id == "a-home" else a
            for a in earlier.assets
        )
        later_liab = tuple(
            dataclasses.replace(item, balance_native=D("290000"))
            if item.id == "l-home"
            else item
            for item in earlier.liabilities
        )
        later = NetWorthSnapshot(D2, later_assets, later_liab)
        d = compare_net_worth_snapshots(earlier, later)
        self.assertEqual(d.property_equity_delta_gbp, D("60000"))
        self.assertEqual(d.property_equity_delta_pct, D("20"))
        self.assertEqual(d.total_liabilities_delta_gbp, D("-10000"))
        self.assertEqual(d.net_worth_delta_gbp, D("60000"))

    def test_zero_base_gives_none_pct(self):
        earlier = NetWorthSnapshot(D1, ())
        later = NetWorthSnapshot(D2, (asset("c", "cash", "bank", "instant", "5"),))
        d = compare_net_worth_snapshots(earlier, later, D("5"))
        self.assertIsNone(d.net_worth_delta_pct)
        self.assertIsNone(d.annualised_growth_pct)
        self.assertEqual(d.savings_share_pct, D("100"))

    def test_ordering_and_types(self):
        with self.assertRaises(NetWorthInputError):
            compare_net_worth_snapshots(sample(D2), sample(D1))
        with self.assertRaises(NetWorthInputError):
            compare_net_worth_snapshots(sample(D1), sample(D1))
        with self.assertRaises(NetWorthInputError):
            call_bad(compare_net_worth_snapshots, None, sample(D2))

    def test_delta_to_dict(self):
        d = compare_net_worth_snapshots(sample(D1), sample(D2))
        data = d.to_dict()
        json.dumps(data)
        self.assertEqual(data["earlier_as_of"], "2025-12-26")
        self.assertEqual(data["net_worth_delta_gbp"], "0.00")


class MilestoneTests(unittest.TestCase):
    def test_progress_and_gap(self):
        stmt = compute_net_worth(sample())
        m = evaluate_milestones(stmt, D("500000"), D("100000"))
        self.assertEqual(m.net_worth_gap_gbp, D("86000.00"))
        self.assertEqual(m.net_worth_progress_pct, D("82.8"))
        self.assertFalse(m.net_worth_reached)
        self.assertEqual(m.liquid_gap_gbp, D("29000.00"))
        self.assertEqual(m.liquid_progress_pct, D("71"))
        self.assertFalse(m.liquid_reached)

    def test_reached_and_optional_liquid(self):
        stmt = compute_net_worth(sample())
        m = evaluate_milestones(stmt, D("414000"))
        self.assertEqual(m.net_worth_gap_gbp, D("0.00"))
        self.assertTrue(m.net_worth_reached)
        self.assertIsNone(m.target_liquid_gbp)
        self.assertIsNone(m.liquid_gap_gbp)
        self.assertIsNone(m.liquid_progress_pct)
        self.assertIsNone(m.liquid_reached)
        json.dumps(m.to_dict())

    def test_invalid_targets(self):
        stmt = compute_net_worth(sample())
        for bad in (D(0), D(-1), "100"):
            with self.subTest(bad=bad), self.assertRaises(NetWorthInputError):
                call_bad(evaluate_milestones, stmt, bad)
        with self.assertRaises(NetWorthInputError):
            evaluate_milestones(stmt, D(1), D(0))
        with self.assertRaises(NetWorthInputError):
            call_bad(evaluate_milestones, None, D(1))


if __name__ == "__main__":
    unittest.main()
