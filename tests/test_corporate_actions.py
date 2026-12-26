import json
import unittest
from dataclasses import FrozenInstanceError
from datetime import date, datetime
from decimal import Decimal as D

from alpholio.corporate_actions import (
    AdjustedPriceBar,
    CorporateActionError,
    PositionPool,
    PriceBar,
    RightsIssueEvent,
    SpinoffEvent,
    SplitEvent,
    adjust_price_series,
    apply_rights_issue,
    apply_spinoff,
    apply_split,
    replay_corporate_actions,
)

D1 = date(2026, 3, 2)


def pool(qty="100", cost="1000.00", symbol="ACME"):
    return PositionPool(symbol, D(qty), D(cost))


class PoolTests(unittest.TestCase):
    def test_avg_cost(self):
        self.assertEqual(pool("3", "10").avg_cost_per_share_gbp, D(10) / D(3))
        self.assertEqual(pool("0", "0").avg_cost_per_share_gbp, D(0))

    def test_symbol_normalised_and_frozen(self):
        p = pool(symbol=" acme ")
        self.assertEqual(p.symbol, "ACME")
        with self.assertRaises(FrozenInstanceError):
            p.quantity = D(1)  # type: ignore[misc]

    def test_float_rejected(self):
        with self.assertRaises(TypeError):
            PositionPool("ACME", 1.5, D(1))  # type: ignore[arg-type]
        with self.assertRaises(TypeError):
            PositionPool("ACME", D(1), 2.0)  # type: ignore[arg-type]

    def test_invalid_values(self):
        for args in [
            ("", D(1), D(1)),
            ("ACME", D(-1), D(1)),
            ("ACME", D(1), D(-1)),
            ("ACME", D("NaN"), D(1)),
            ("ACME", 1, D(1)),
            ("ACME", True, D(1)),
        ]:
            with self.subTest(args=args), self.assertRaises(CorporateActionError):
                PositionPool(*args)  # type: ignore[arg-type]
        self.assertTrue(issubclass(CorporateActionError, ValueError))

    def test_to_dict(self):
        d = pool("4", "10.00").to_dict()
        self.assertEqual(
            d, {"symbol": "ACME", "quantity": "4", "total_cost_gbp": "10.00"}
        )
        json.dumps(d)


class SplitTests(unittest.TestCase):
    def test_forward_split(self):
        r = apply_split(pool(), D(3), D(1), D1)
        self.assertEqual(r.remaining_pool.quantity, D(300))
        self.assertEqual(r.remaining_pool.total_cost_gbp, D("1000.00"))
        self.assertEqual(r.realised_gain_loss_gbp, D(0))
        self.assertEqual(r.fractional_shares_disposed, D(0))

    def test_reverse_split_keeps_fraction_by_default(self):
        r = apply_split(pool("105"), D(1), D(10), D1)
        self.assertEqual(r.remaining_pool.quantity, D("10.5"))
        self.assertEqual(r.remaining_pool.total_cost_gbp, D("1000.00"))

    def test_reverse_split_round_down_cash_in_lieu(self):
        original = pool("105", "1000.00")
        r = apply_split(original, D(1), D(10), D1, D("6.00"), True)
        self.assertEqual(r.theoretical_quantity, D("10.5"))
        self.assertEqual(r.remaining_pool.quantity, D(10))
        self.assertEqual(r.fractional_shares_disposed, D("0.5"))
        # 0.5 / 10.5 * 1000 = 47.619... -> 47.62
        self.assertEqual(r.fractional_cost_disposed_gbp, D("47.62"))
        self.assertEqual(r.remaining_pool.total_cost_gbp, D("952.38"))
        self.assertEqual(
            r.remaining_pool.total_cost_gbp + r.fractional_cost_disposed_gbp,
            original.total_cost_gbp,
        )
        self.assertEqual(r.realised_gain_loss_gbp, D("6.00") - D("47.62"))

    def test_conservation_many_cases(self):
        for qty in ["1", "7", "13", "99.5", "1000", "3.333"]:
            for cost in ["0.01", "1", "123.45", "9999.99"]:
                for n, d in [("1", "3"), ("1", "7"), ("2", "5"), ("3", "1")]:
                    original = pool(qty, cost)
                    r = apply_split(original, D(n), D(d), D1, D(0), True)
                    with self.subTest(qty=qty, cost=cost, n=n, d=d):
                        self.assertEqual(
                            r.remaining_pool.total_cost_gbp
                            + r.fractional_cost_disposed_gbp,
                            original.total_cost_gbp,
                        )
                        self.assertEqual(
                            r.remaining_pool.quantity + r.fractional_shares_disposed,
                            r.theoretical_quantity,
                        )
                        self.assertEqual(
                            r.remaining_pool.quantity,
                            r.remaining_pool.quantity.to_integral_value(),
                        )

    def test_reverse_split_below_one_share(self):
        r = apply_split(pool("4", "40.00"), D(1), D(10), D1, D("1.50"), True)
        self.assertEqual(r.remaining_pool.quantity, D(0))
        self.assertEqual(r.remaining_pool.total_cost_gbp, D("0.00"))
        self.assertEqual(r.fractional_cost_disposed_gbp, D("40.00"))
        self.assertEqual(r.realised_gain_loss_gbp, D("-38.50"))

    def test_no_fraction_means_no_disposal(self):
        r = apply_split(pool("100"), D(1), D(10), D1, D(0), True)
        self.assertEqual(r.fractional_cost_disposed_gbp, D(0))
        self.assertEqual(r.remaining_pool.total_cost_gbp, D("1000.00"))

    def test_errors(self):
        with self.assertRaises(TypeError):
            apply_split(pool(), 2.0, D(1), D1)  # type: ignore[arg-type]
        for n, d in [(D(0), D(1)), (D(1), D(-2)), (D("Infinity"), D(1))]:
            with self.subTest(n=n, d=d), self.assertRaises(CorporateActionError):
                apply_split(pool(), n, d, D1)
        with self.assertRaises(CorporateActionError):
            apply_split(pool(), D(2), D(1), D1, D("1.00"), False)
        with self.assertRaises(CorporateActionError):
            apply_split(pool("100"), D(1), D(10), D1, D("1.00"), True)
        with self.assertRaises(CorporateActionError):
            apply_split(pool(), D(2), D(1), datetime(2026, 3, 2))  # type: ignore[arg-type]
        with self.assertRaises(CorporateActionError):
            apply_split("ACME", D(2), D(1), D1)  # type: ignore[arg-type]

    def test_to_dict(self):
        d = apply_split(pool(), D(2), D(1), D1).to_dict()
        self.assertEqual(d["effective_date"], "2026-03-02")
        self.assertEqual(
            d["remaining_pool"],
            {"symbol": "ACME", "quantity": "200", "total_cost_gbp": "1000.00"},
        )
        json.dumps(d)


class SpinoffTests(unittest.TestCase):
    def test_apportionment(self):
        # Parent 100 x 8 = 800; spinoff 25 x 8 = 200; parent gets 80%.
        r = apply_spinoff(pool(), "SPIN", D("0.25"), D(8), D(8), D1)
        self.assertEqual(r.parent_pool.quantity, D(100))
        self.assertEqual(r.spinoff_pool.quantity, D("25.00"))
        self.assertEqual(r.spinoff_pool.symbol, "SPIN")
        self.assertEqual(r.parent_pool.total_cost_gbp, D("800.00"))
        self.assertEqual(r.spinoff_pool.total_cost_gbp, D("200.00"))
        self.assertEqual(r.parent_cost_fraction, D("0.8"))

    def test_penny_conservation(self):
        for cost in ["0.01", "0.02", "100.00", "333.33", "1234.57"]:
            for pp, sp, ratio in [
                ("10", "3", "0.3"),
                ("7", "11", "1"),
                ("1", "1", "0.333"),
            ]:
                original = pool("37", cost)
                r = apply_spinoff(original, "SPIN", D(ratio), D(pp), D(sp), D1)
                with self.subTest(cost=cost, pp=pp):
                    self.assertEqual(
                        r.parent_pool.total_cost_gbp + r.spinoff_pool.total_cost_gbp,
                        original.total_cost_gbp,
                    )
                    self.assertEqual(
                        r.parent_pool.total_cost_gbp,
                        r.parent_pool.total_cost_gbp.quantize(D("0.01")),
                    )

    def test_errors(self):
        with self.assertRaises(CorporateActionError):
            apply_spinoff(pool(), "ACME", D(1), D(1), D(1), D1)
        with self.assertRaises(CorporateActionError):
            apply_spinoff(pool(), "SPIN", D(1), D(0), D(1), D1)
        with self.assertRaises(TypeError):
            apply_spinoff(pool(), "SPIN", D(1), 1.0, D(1), D1)  # type: ignore[arg-type]

    def test_to_dict(self):
        d = apply_spinoff(pool(), "SPIN", D("0.25"), D(8), D(8), D1).to_dict()
        self.assertEqual(d["spinoff_pool"]["total_cost_gbp"], "200.00")  # type: ignore[index]
        json.dumps(d)


class RightsIssueTests(unittest.TestCase):
    def test_take_up(self):
        r = apply_rights_issue(
            pool(), D("0.25"), D("4.00"), "take_up", effective_date=D1
        )
        self.assertEqual(r.remaining_pool.quantity, D("125.00"))
        self.assertEqual(r.remaining_pool.total_cost_gbp, D("1100.00"))
        self.assertEqual(r.subscription_cost_gbp, D("100.00"))
        self.assertEqual(r.realised_gain_loss_gbp, D(0))
        self.assertEqual(r.effective_date, D1)

    def test_sell_rights_part_disposal(self):
        # A = 50, B = 100 x 9.50 = 950; cost disposed = 1000 * 50 / 1000 = 50.
        r = apply_rights_issue(
            pool(), D("0.25"), D(4), "sell_rights", D("50.00"), D("9.50")
        )
        self.assertEqual(r.cost_disposed_gbp, D("50.00"))
        self.assertEqual(r.remaining_pool.total_cost_gbp, D("950.00"))
        self.assertEqual(r.remaining_pool.quantity, D(100))
        self.assertEqual(r.realised_gain_loss_gbp, D("0.00"))
        self.assertIsNone(r.effective_date)

    def test_sell_rights_conservation(self):
        for proceeds in ["0.01", "12.34", "500", "5000"]:
            original = pool("37", "777.77")
            r = apply_rights_issue(
                original, D("0.5"), D(1), "sell_rights", D(proceeds), D(3)
            )
            with self.subTest(proceeds=proceeds):
                self.assertEqual(
                    r.remaining_pool.total_cost_gbp + r.cost_disposed_gbp,
                    original.total_cost_gbp,
                )

    def test_small_disposal_flag(self):
        # Holding value 100 x 10 = 1000; 5% = 50.
        small = apply_rights_issue(pool(), D("0.1"), D(1), "sell_rights", D(50), D(10))
        self.assertTrue(small.small_disposal_eligible)
        self.assertEqual(small.small_disposal_cost_reduction_gbp, D(50))
        big = apply_rights_issue(
            pool("100", "1000"), D("0.1"), D(1), "sell_rights", D("3000.01"), D(10)
        )
        # 3000.01 > 3000 and > 5% of 1000 -> not small.
        self.assertFalse(big.small_disposal_eligible)
        # Large holding: 5% exceeded but proceeds <= 3000 -> small.
        under = apply_rights_issue(
            pool("1000", "1000"), D("0.1"), D(1), "sell_rights", D(2500), D(10)
        )
        self.assertTrue(under.small_disposal_eligible)
        # Proceeds > 3000 but <= 5% of holding value (100000) -> small.
        pct = apply_rights_issue(
            pool("10000", "1000"), D("0.1"), D(1), "sell_rights", D(4000), D(10)
        )
        self.assertTrue(pct.small_disposal_eligible)

    def test_lapse(self):
        r = apply_rights_issue(pool(), D("0.25"), D(4), "lapse")
        self.assertEqual(r.remaining_pool, pool())
        self.assertEqual(r.lapsed_rights, D("25.00"))
        self.assertEqual(r.realised_gain_loss_gbp, D(0))

    def test_errors(self):
        with self.assertRaises(CorporateActionError):
            apply_rights_issue(pool(), D("0.25"), D(4), "sell_rights", D(10))
        with self.assertRaises(CorporateActionError):
            apply_rights_issue(pool(), D("0.25"), D(4), "exercise")  # type: ignore[arg-type]
        with self.assertRaises(CorporateActionError):
            apply_rights_issue(pool(), D(0), D(4), "lapse")
        with self.assertRaises(CorporateActionError):
            apply_rights_issue(pool(), D("0.25"), D(4), "lapse", D(1))
        with self.assertRaises(TypeError):
            apply_rights_issue(pool(), D("0.25"), 4.0, "lapse")  # type: ignore[arg-type]

    def test_to_dict(self):
        d = apply_rights_issue(pool(), D("0.25"), D(4), "lapse").to_dict()
        self.assertIsNone(d["effective_date"])
        self.assertEqual(d["lapsed_rights"], "25.00")
        json.dumps(d)


class PriceSeriesTests(unittest.TestCase):
    def test_backward_adjustment(self):
        bars = [
            PriceBar(date(2026, 1, 5), D(300), D(100)),
            PriceBar(date(2026, 2, 5), D(320), D(110)),
            PriceBar(date(2026, 3, 2), D(160), D(200)),
            PriceBar(date(2026, 4, 2), D(16), D(2000)),
        ]
        splits = [
            SplitEvent(date(2026, 3, 2), D(2), D(1)),
            SplitEvent(date(2026, 4, 1), D(1), D(10)),
        ]
        out = adjust_price_series(bars, splits)
        self.assertIsInstance(out, tuple)
        self.assertTrue(all(isinstance(b, AdjustedPriceBar) for b in out))
        # Before both splits: factor 2 * 0.1 = 0.2
        self.assertEqual(out[0].cumulative_split_factor, D("0.2"))
        self.assertEqual(out[0].adjusted_close, D(1500))
        self.assertEqual(out[0].adjusted_volume, D("20.0"))
        self.assertEqual(out[1].adjusted_close, D(1600))
        # On the 2:1 effective date only the reverse split applies.
        self.assertEqual(out[2].cumulative_split_factor, D("0.1"))
        self.assertEqual(out[2].adjusted_close, D(1600))
        self.assertEqual(out[2].adjusted_volume, D("20.0"))
        # After all splits: unchanged.
        self.assertEqual(out[3].cumulative_split_factor, D(1))
        self.assertEqual(out[3].adjusted_close, D(16))
        self.assertEqual(out[3].adjusted_volume, D(2000))
        for b in out:
            self.assertIsInstance(b.adjusted_close, D)

    def test_symbol_matching(self):
        bars = [
            PriceBar(date(2026, 1, 5), D(100), D(10), "ACME"),
            PriceBar(date(2026, 1, 5), D(100), D(10), "OTHR"),
        ]
        out = adjust_price_series(bars, [SplitEvent(D1, D(2), D(1), "ACME")])
        self.assertEqual(out[0].adjusted_close, D(50))
        self.assertEqual(out[1].adjusted_close, D(100))

    def test_empty(self):
        self.assertEqual(adjust_price_series([], []), ())

    def test_errors(self):
        with self.assertRaises(TypeError):
            PriceBar(D1, 1.0)  # type: ignore[arg-type]
        with self.assertRaises(CorporateActionError):
            adjust_price_series([object()], [])  # type: ignore[list-item]
        with self.assertRaises(CorporateActionError):
            adjust_price_series([], [object()])  # type: ignore[list-item]


class ReplayTests(unittest.TestCase):
    def test_chronological_replay(self):
        events = [
            RightsIssueEvent("SPIN", D(1), D(2), "take_up", date(2026, 6, 1)),
            SpinoffEvent("ACME", "SPIN", D("0.5"), D(9), D(2), date(2026, 4, 1)),
            SplitEvent(date(2026, 2, 1), D(2), D(1), "ACME"),
            SplitEvent(date(2026, 5, 1), D(1), D(4), "ACME"),
        ]
        r = replay_corporate_actions(pool("100", "1000.00"), events)
        self.assertEqual(
            [s.kind for s in r.audit_trail],
            ["split", "spinoff", "split", "rights_issue"],
        )
        self.assertEqual([s.index for s in r.audit_trail], [0, 1, 2, 3])
        # 100 -> 200 shares; spinoff 100 SPIN.
        # Parent value 200 x 9 = 1800; spinoff 100 x 2 = 200; parent 90% = 900.
        # Reverse 1:4 on 200 -> 50; no fraction.
        self.assertEqual(r.pools["ACME"], PositionPool("ACME", D(50), D("900.00")))
        # SPIN rights 1:1 at 2 -> +100 shares, +200 cost.
        self.assertEqual(r.pools["SPIN"], PositionPool("SPIN", D(200), D("300.00")))
        self.assertEqual(r.cumulative_realised_gain_loss_gbp, D(0))
        total = sum((p.total_cost_gbp for p in r.pools.values()), D(0))
        self.assertEqual(total, D("1200.00"))

    def test_realised_accumulates(self):
        events = [
            SplitEvent(date(2026, 2, 1), D(1), D(8), "ACME", D("5.00"), True),
            RightsIssueEvent(
                "ACME",
                D("0.5"),
                D(1),
                "sell_rights",
                date(2026, 3, 1),
                D("20.00"),
                D(10),
            ),
        ]
        original = pool("105", "1050.00")
        r = replay_corporate_actions(original, events)
        split_gain = r.audit_trail[0].realised_gain_loss_gbp
        rights_gain = r.audit_trail[1].realised_gain_loss_gbp
        self.assertEqual(r.cumulative_realised_gain_loss_gbp, split_gain + rights_gain)
        # 105 / 8 = 13.125 -> 13 whole, fraction 0.125; cost 1050 * 0.125/13.125 = 10.
        self.assertEqual(split_gain, D("5.00") - D("10.00"))
        self.assertEqual(r.pools["ACME"].quantity, D(13))

    def test_lapse_and_empty_events(self):
        r = replay_corporate_actions(pool(), [])
        self.assertEqual(r.pools, {"ACME": pool()})
        self.assertEqual(r.audit_trail, ())
        r2 = replay_corporate_actions(
            pool(), [RightsIssueEvent("ACME", D("0.25"), D(4), "lapse", D1)]
        )
        self.assertEqual(r2.pools["ACME"], pool())
        self.assertEqual(r2.audit_trail[0].detail.to_dict()["lapsed_rights"], "25.00")

    def test_errors(self):
        with self.assertRaises(CorporateActionError):
            replay_corporate_actions(pool(), [SplitEvent(D1, D(2), D(1), "NOPE")])
        with self.assertRaises(CorporateActionError):
            replay_corporate_actions(pool(), [object()])  # type: ignore[list-item]
        with self.assertRaises(CorporateActionError):
            replay_corporate_actions(None, [])  # type: ignore[arg-type]

    def test_to_dict(self):
        r = replay_corporate_actions(pool(), [SplitEvent(D1, D(2), D(1))])
        d = r.to_dict()
        self.assertEqual(
            d["pools"],
            {
                "ACME": {
                    "symbol": "ACME",
                    "quantity": "200",
                    "total_cost_gbp": "1000.00",
                }
            },
        )
        self.assertEqual(d["audit_trail"][0]["effective_date"], "2026-03-02")  # type: ignore[index]
        json.dumps(d)


if __name__ == "__main__":
    unittest.main()
