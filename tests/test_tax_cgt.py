import unittest
from datetime import UTC, date, datetime
from decimal import Decimal as D
from typing import Any, cast

from alpholio.core.models import Event
from alpholio.tax_cgt import (
    CgtInputError,
    TradeLot,
    annual_exempt_amount,
    compute_cgt,
    tax_year_label,
    trade_lots_from_records,
    uk_date,
)

SEC = "GB00TEST0001"
POUND = D(1)


def buy(day, qty, amount, fees: object = 0, security=SEC, **kw: Any):
    return TradeLot(security, date.fromisoformat(day), "buy", D(str(qty)), D(str(amount)),
                    D(str(fees)), **kw)


def sell(day, qty, amount, fees: object = 0, security=SEC, **kw: Any):
    return TradeLot(security, date.fromisoformat(day), "sell", D(str(qty)), D(str(amount)),
                    D(str(fees)), **kw)


def split(day, ratio, security=SEC, **kw):
    return TradeLot(security, date.fromisoformat(day), "split", split_ratio=D(str(ratio)), **kw)


def rules(result):
    return [(m.rule, m.quantity) for m in result.matches]


class Hs284ExampleTests(unittest.TestCase):
    def test_example_2_bed_and_breakfast(self):
        # HS284 (2026) Example 2: 9,500 held, sell 4,000 on 30 Aug 2025 for
        # £6,000, buy 500 on 11 Sep 2025 for £850.
        result = compute_cgt([
            buy("2010-01-04", 9500, 9500),
            sell("2025-08-30", 4000, 6000),
            buy("2025-09-11", 500, 850),
        ])
        self.assertEqual(rules(result), [
            ("bed_and_breakfast", D(500)), ("section_104", D(3500)),
        ])
        bb, pool = result.matches
        self.assertEqual(bb.proceeds_gbp, D(750))
        self.assertEqual(bb.cost_gbp, D(850))
        self.assertEqual(bb.gain_gbp, D(-100))
        self.assertEqual(pool.cost_gbp, D(3500))
        self.assertEqual(pool.gain_gbp, D(1750))
        # The 500 B&B shares never enter the pool: 9,500 - 3,500 = 6,000.
        self.assertEqual(result.pools[0].quantity, D(6000))

    def test_example_3_section_104_pool(self):
        # HS284 Example 3: Apr 2017 1,000 for £4,000 + £150; Sep 2020 500 for
        # £2,050 + £80; May 2025 sell 700 for £3,360 - £100; Feb 2026 sell 400
        # for £2,080 - £105. Published (nearest pound): cost £2,931, gain £329;
        # cost £1,675, gain £300; pool 400 shares, £1,674.
        result = compute_cgt([
            buy("2017-04-10", 1000, 4000, 150),
            buy("2020-09-10", 500, 2050, 80),
            sell("2025-05-12", 700, 3360, 100),
            sell("2026-02-10", 400, 2080, 105),
        ])
        first, second = result.matches
        self.assertEqual(first.rule, "section_104")
        self.assertEqual(first.pool_quantity_before, D(1500))
        self.assertEqual(first.pool_cost_before, D(6280))
        self.assertEqual(first.cost_gbp.quantize(POUND), D(2931))
        self.assertEqual(first.gain_gbp.quantize(POUND), D(329))
        self.assertEqual(first.cost_gbp, D(6280) * 700 / 1500)
        self.assertEqual(second.pool_quantity_before, D(800))
        self.assertEqual(second.cost_gbp.quantize(POUND), D(1675))
        self.assertEqual(second.gain_gbp.quantize(POUND), D(300))
        self.assertEqual(result.pools[0].quantity, D(400))
        self.assertEqual(result.pools[0].cost_gbp, D(6280) * 400 / 1500)  # £1,674.67; £1,674 with pound rounding

    def test_cg51590_example_1_bb_then_pool(self):
        result = compute_cgt([
            buy("2006-04-15", 1000, 1300),
            buy("2006-08-04", 1000, 1450),
            buy("2007-01-19", 500, 950),
            sell("2010-03-16", 2000, 6850),
            buy("2010-04-07", 2000, 6790),
            sell("2010-12-10", 2200, 7700),
        ])
        first, second = result.matches
        self.assertEqual(first.rule, "bed_and_breakfast")
        self.assertEqual(first.gain_gbp, D(60))
        self.assertEqual(second.rule, "section_104")
        self.assertEqual(second.cost_gbp, D(3256))
        self.assertEqual(second.gain_gbp, D(4444))
        self.assertEqual(result.pools[0], result.pools[0].__class__(SEC, D(300), D(444)))

    def test_same_day_rule_before_pool(self):
        # Hold 100 at £10; buy 50 at £14 and sell 80 at £15 on the same day.
        result = compute_cgt([
            buy("2024-01-10", 100, 1000),
            buy("2025-06-10", 50, 700),
            sell("2025-06-10", 80, 1200),
        ])
        self.assertEqual(rules(result), [("same_day", D(50)), ("section_104", D(30))])
        self.assertEqual(sum(m.gain_gbp for m in result.matches), D(200))
        self.assertEqual(result.pools[0].quantity, D(70))
        self.assertEqual(result.pools[0].cost_gbp, D(700))

    def test_combined_same_day_bb_and_pool(self):
        result = compute_cgt([
            buy("2024-01-10", 1000, 10000),
            sell("2025-03-03", 600, 9000),
            buy("2025-03-03", 100, 1400),
            buy("2025-03-20", 200, 3000),
        ])
        self.assertEqual(rules(result), [
            ("same_day", D(100)), ("bed_and_breakfast", D(200)), ("section_104", D(300)),
        ])
        same, bb, pool = result.matches
        self.assertEqual(same.proceeds_gbp, D(1500))
        self.assertEqual(same.gain_gbp, D(100))
        self.assertEqual(bb.proceeds_gbp, D(3000))
        self.assertEqual(bb.gain_gbp, D(0))
        self.assertEqual(pool.cost_gbp, D(3000))
        self.assertEqual(pool.gain_gbp, D(1500))
        self.assertEqual(result.pools[0].quantity, D(700))


class MatchingRuleTests(unittest.TestCase):
    def test_multiple_same_day_trades_are_combined(self):
        result = compute_cgt([
            buy("2025-05-01", 100, 1000),
            buy("2025-05-01", 100, 1400),
            sell("2025-05-01", 50, 800),
            sell("2025-05-01", 50, 900),
        ])
        # Average same-day cost £12, average proceeds £17.
        self.assertEqual(len(result.disposals), 2)
        for disposal in result.disposals:
            self.assertEqual(len(disposal.matches), 1)
            match = disposal.matches[0]
            self.assertEqual(match.rule, "same_day")
            self.assertEqual(match.cost_gbp, D(600))
        self.assertEqual(sum(m.gain_gbp for m in result.matches), D(500))
        self.assertEqual(result.pools[0].quantity, D(100))
        self.assertEqual(result.pools[0].cost_gbp, D(1200))

    def test_thirty_day_boundary(self):
        day30 = compute_cgt([
            buy("2020-01-01", 100, 1000),
            sell("2025-07-01", 100, 2000),
            buy("2025-07-31", 100, 1500),
        ])
        self.assertEqual(rules(day30), [("bed_and_breakfast", D(100))])
        day31 = compute_cgt([
            buy("2020-01-01", 100, 1000),
            sell("2025-07-01", 100, 2000),
            buy("2025-08-01", 100, 1500),
        ])
        self.assertEqual(rules(day31), [("section_104", D(100))])
        self.assertEqual(day31.matches[0].gain_gbp, D(1000))

    def test_bed_and_breakfast_is_fifo_and_earlier_disposal_has_priority(self):
        result = compute_cgt([
            sell("2025-01-01", 100, 1000),
            sell("2025-01-10", 100, 1100),
            buy("2025-01-15", 100, 900),
            buy("2025-01-20", 100, 950),
        ])
        by_disposal = {d.disposal_date: d for d in result.disposals}
        first = by_disposal[date(2025, 1, 1)].matches[0]
        second = by_disposal[date(2025, 1, 10)].matches[0]
        self.assertEqual(first.acquisition_dates, (date(2025, 1, 15),))
        self.assertEqual(second.acquisition_dates, (date(2025, 1, 20),))
        self.assertEqual(result.warnings, ())

    def test_same_day_rule_beats_earlier_disposals_bed_and_breakfast(self):
        result = compute_cgt([
            buy("2020-01-01", 100, 1000),
            sell("2025-01-01", 100, 2000),
            buy("2025-01-10", 100, 1500),
            sell("2025-01-10", 100, 1600),
        ])
        jan10 = [m for m in result.matches if m.disposal_date == date(2025, 1, 10)]
        jan01 = [m for m in result.matches if m.disposal_date == date(2025, 1, 1)]
        self.assertEqual([m.rule for m in jan10], ["same_day"])
        self.assertEqual([m.rule for m in jan01], ["section_104"])

    def test_bed_and_breakfast_uses_same_day_average_cost(self):
        # Two buys on one day are one acquisition: average cost £15.
        result = compute_cgt([
            buy("2020-01-01", 100, 1000),
            sell("2025-01-01", 100, 2000),
            buy("2025-01-10", 100, 1000),
            buy("2025-01-10", 100, 2000),
        ])
        bb = result.matches[0]
        self.assertEqual(bb.rule, "bed_and_breakfast")
        self.assertEqual(bb.cost_gbp, D(1500))
        self.assertEqual(result.pools[0].quantity, D(200))
        self.assertEqual(result.pools[0].cost_gbp, D(2500))

    def test_partial_disposal_leaves_pool_average(self):
        result = compute_cgt([buy("2024-01-01", 300, 3000), sell("2025-01-01", 100, 1500)])
        self.assertEqual(result.matches[0].cost_gbp, D(1000))
        self.assertEqual(result.pools[0].quantity, D(200))
        self.assertEqual(result.pools[0].cost_gbp, D(2000))

    def test_full_pool_exhaustion_takes_all_remaining_cost(self):
        result = compute_cgt([
            buy("2024-01-01", 3, 10),
            sell("2025-01-01", 1, 5),
            sell("2025-02-01", 2, 9),
        ])
        self.assertEqual(result.pools[0].quantity, D(0))
        self.assertEqual(result.pools[0].cost_gbp, D(0))
        self.assertEqual(sum(m.cost_gbp for m in result.matches), D(10))


class CorporateActionAndFxTests(unittest.TestCase):
    def test_split_adjusts_quantity_not_cost(self):
        result = compute_cgt([
            buy("2020-01-01", 100, 1000),
            split("2020-06-01", 2),
            sell("2021-01-01", 100, 900),
        ])
        match = result.matches[0]
        self.assertEqual(match.quantity, D(100))
        self.assertEqual(match.cost_gbp, D(500))
        self.assertEqual(match.gain_gbp, D(400))
        self.assertEqual(result.pools[0].quantity, D(100))
        self.assertEqual(result.pools[0].cost_gbp, D(500))

    def test_reverse_split(self):
        result = compute_cgt([
            buy("2020-01-01", 1000, 1000),
            split("2020-06-01", "0.1"),
            sell("2021-01-01", 50, 800),
        ])
        self.assertEqual(result.matches[0].cost_gbp, D(500))
        self.assertEqual(result.pools[0].quantity, D(50))

    def test_bed_and_breakfast_across_split_compares_like_units(self):
        result = compute_cgt([
            buy("2020-01-01", 100, 1000),
            sell("2025-01-01", 100, 2000),
            split("2025-01-05", 2),
            buy("2025-01-10", 200, 1800),
        ])
        self.assertEqual(rules(result), [("bed_and_breakfast", D(100))])
        self.assertEqual(result.matches[0].cost_gbp, D(1800))
        self.assertEqual(result.pools[0].quantity, D(200))

    def test_usd_fx_movement_creates_gbp_gain(self):
        # Same USD price, but GBP weakens from 0.75 to 0.80 per USD.
        result = compute_cgt([
            buy("2024-01-01", 10, 1000, currency="USD", fx_to_gbp=D("0.75")),
            sell("2025-06-01", 10, 1000, currency="USD", fx_to_gbp=D("0.80")),
        ])
        self.assertEqual(result.matches[0].cost_gbp, D("750.00"))
        self.assertEqual(result.matches[0].proceeds_gbp, D("800.00"))
        self.assertEqual(result.matches[0].gain_gbp, D("50.00"))

    def test_fees_and_stamp_duty_are_allowable(self):
        result = compute_cgt([
            buy("2024-01-01", 100, 1000, fees="5.95"),
            sell("2025-06-01", 100, 1500, fees="5.95"),
        ])
        match = result.matches[0]
        self.assertEqual(match.cost_gbp, D("1005.95"))
        self.assertEqual(match.allowable_costs_gbp, D("1011.90"))
        self.assertEqual(match.gain_gbp, D("488.10"))

    def test_stamp_duty_on_purchase(self):
        result = compute_cgt([buy("2024-01-01", 100, 1000, fees=5), sell("2025-06-01", 100, 1005)])
        self.assertEqual(result.matches[0].gain_gbp, D(0))

    def test_foreign_trade_without_fx_is_rejected(self):
        with self.assertRaises(CgtInputError):
            buy("2024-01-01", 1, 10, currency="USD")

    def test_float_inputs_are_rejected(self):
        with self.assertRaises(CgtInputError):
            TradeLot(SEC, date(2024, 1, 1), "buy", cast("D", 1.5), D(10))


class WrapperAndAdapterTests(unittest.TestCase):
    def test_isa_and_sipp_excluded_gia_included(self):
        result = compute_cgt([
            buy("2024-01-01", 100, 1000),
            buy("2024-01-02", 100, 5000, account_wrapper="ISA"),
            sell("2025-06-01", 100, 100, account_wrapper="Stocks and Shares ISA"),
            sell("2025-06-02", 100, 100, account_wrapper="SIPP"),
            buy("2025-06-03", 10, 10, account_wrapper="LISA"),
            sell("2025-07-01", 100, 1500, account_wrapper="Invest"),
        ])
        self.assertEqual(result.excluded_wrapped, 4)
        self.assertEqual(len(result.disposals), 1)
        self.assertEqual(result.matches[0].cost_gbp, D(1000))
        self.assertEqual(result.matches[0].gain_gbp, D(500))

    def test_adapter_reads_alpholio_events(self):
        events = [
            Event(external_id="e1", kind="buy", occurred_at=datetime(2024, 1, 2, 10, tzinfo=UTC),
                  amount=D(-1000), currency="GBP", instrument=SEC, quantity=D(100)),
            Event(external_id="e2", kind="sell", occurred_at=datetime(2025, 6, 2, 10, tzinfo=UTC),
                  amount=D(1500), currency="GBP", instrument=SEC, quantity=D(-100)),
            Event(external_id="e3", kind="dividend", occurred_at=datetime(2025, 6, 3, 10, tzinfo=UTC),
                  amount=D(5), currency="GBP", instrument=SEC),
        ]
        lots = trade_lots_from_records(events, account_wrapper="gia")
        self.assertEqual([lot.action for lot in lots], ["buy", "sell"])
        result = compute_cgt(lots)
        self.assertEqual(result.matches[0].gain_gbp, D(500))
        self.assertEqual(result.matches[0].disposal_id, "e2")

    def test_adapter_reads_ledger_dicts_with_fx(self):
        rows = [
            {"external_id": "a", "kind": "buy", "occurred_at": "2024-01-02T10:00:00Z",
             "amount": "-1000", "currency": "USD", "instrument": SEC, "quantity": "10",
             "fx_to_base": "0.75", "fx_target": "GBP"},
            {"external_id": "b", "kind": "sell", "occurred_at": "2025-06-02T10:00:00Z",
             "amount": "1000", "currency": "USD", "instrument": SEC, "quantity": "-10",
             "fx_to_base": "0.80", "fx_target": "GBP"},
        ]
        result = compute_cgt(trade_lots_from_records(rows, account_wrapper="gia"))
        self.assertEqual(result.matches[0].gain_gbp, D("50.00"))

    def test_adapter_wrapper_argument_excludes_isa(self):
        rows = [{"kind": "sell", "occurred_at": "2025-06-02", "amount": "10", "currency": "GBP",
                 "instrument": SEC, "quantity": "-1"}]
        lots = trade_lots_from_records(rows, account_wrapper="ISA")
        self.assertEqual(compute_cgt(lots).disposals, ())

    def test_uk_calendar_date_uses_london_time(self):
        # 23:30 UTC on 5 April is 00:30 BST on 6 April.
        self.assertEqual(uk_date(datetime(2025, 4, 5, 23, 30, tzinfo=UTC)), date(2025, 4, 6))
        self.assertEqual(uk_date("2025-04-05T23:30:00Z"), date(2025, 4, 6))


class ShortAndMissingHistoryTests(unittest.TestCase):
    def test_unmatched_disposal_warns_without_inventing_cost(self):
        result = compute_cgt([sell("2025-06-01", 10, 1000)])
        self.assertEqual(result.matches, ())
        self.assertEqual(len(result.warnings), 1)
        warning = result.warnings[0]
        self.assertEqual(warning.code, "unmatched_disposal")
        self.assertEqual(warning.quantity, D(10))
        self.assertEqual(result.disposals[0].unmatched_quantity, D(10))
        summary = result.tax_year_summary("2025/26")
        self.assertEqual(summary.total_proceeds, D(0))
        self.assertEqual(summary.gross_gains, D(0))
        self.assertEqual(summary.unmatched_disposals, 1)

    def test_partially_matched_disposal_warns_for_excess_only(self):
        result = compute_cgt([buy("2024-01-01", 5, 50), sell("2025-06-01", 10, 1000)])
        self.assertEqual(len(result.matches), 1)
        self.assertEqual(result.matches[0].quantity, D(5))
        self.assertEqual(result.matches[0].proceeds_gbp, D(500))
        self.assertEqual(result.warnings[0].quantity, D(5))
        self.assertEqual(result.warnings[0].proceeds_gbp, D(500))

    def test_short_sale_covered_later_matches_later_acquisition(self):
        result = compute_cgt([sell("2025-01-01", 10, 1000), buy("2025-03-01", 10, 800)])
        self.assertEqual(rules(result), [("later_acquisition", D(10))])
        self.assertEqual(result.matches[0].gain_gbp, D(200))
        self.assertEqual(result.warnings, ())
        self.assertEqual(result.pools[0].quantity, D(0))


class TaxYearSummaryTests(unittest.TestCase):
    def test_tax_year_boundary_5_and_6_april(self):
        self.assertEqual(tax_year_label(date(2026, 4, 5)), "2025/26")
        self.assertEqual(tax_year_label(date(2026, 4, 6)), "2026/27")
        result = compute_cgt([
            buy("2020-01-01", 200, 2000),
            sell("2026-04-05", 100, 6000),
            sell("2026-04-06", 100, 7000),
        ])
        self.assertEqual(result.tax_year_summary("2025/26").gross_gains, D(5000))
        self.assertEqual(result.tax_year_summary("2026/27").gross_gains, D(6000))

    def test_annual_exempt_amounts(self):
        self.assertEqual(annual_exempt_amount("2022/23"), D(12300))
        self.assertEqual(annual_exempt_amount("2023/24"), D(6000))
        self.assertEqual(annual_exempt_amount("2024/25"), D(3000))
        self.assertEqual(annual_exempt_amount("2026/27"), D(3000))

    def test_summary_totals_losses_and_brought_forward(self):
        result = compute_cgt([
            buy("2020-01-01", 300, 30000, security="A"),
            sell("2025-06-01", 100, 20000, security="A"),
            sell("2025-07-01", 100, 8000, fees=50, security="A"),
        ])
        summary = result.tax_year_summary("2025/26", tax_band="higher")
        self.assertEqual(summary.disposals_count, 2)
        self.assertEqual(summary.total_proceeds, D(28000))
        self.assertEqual(summary.total_allowable_costs, D(20050))
        self.assertEqual(summary.gross_gains, D(10000))
        self.assertEqual(summary.gross_losses, D(2050))
        self.assertEqual(summary.net_gain, D(7950))
        self.assertEqual(summary.taxable_gain, D(4950))
        self.assertEqual(summary.estimated_cgt, D(4950) * D("0.24"))
        basic = result.tax_year_summary("2025/26", tax_band="basic")
        self.assertEqual(basic.estimated_cgt, D(4950) * D("0.18"))

        # Brought-forward losses only reduce gains down to the AEA.
        bf = result.tax_year_summary("2025/26", brought_forward_losses=10000)
        self.assertEqual(bf.brought_forward_losses_used, D(4950))
        self.assertEqual(bf.taxable_gain, D(0))
        self.assertEqual(bf.losses_carried_forward, D(5050))

    def test_current_year_net_loss_carried_forward(self):
        result = compute_cgt([buy("2020-01-01", 100, 10000), sell("2025-06-01", 100, 4000)])
        summary = result.tax_year_summary("2025/26", brought_forward_losses=500)
        self.assertEqual(summary.net_gain, D(-6000))
        self.assertEqual(summary.taxable_gain, D(0))
        self.assertEqual(summary.brought_forward_losses_used, D(0))
        self.assertEqual(summary.losses_carried_forward, D(6500))

    def test_2024_25_rates_before_and_after_30_october(self):
        result = compute_cgt([
            buy("2020-01-01", 200, 2000),
            sell("2024-10-29", 100, 6000),
            sell("2024-10-30", 100, 6000),
        ])
        higher = result.tax_year_summary("2024/25", tax_band="higher")
        # AEA £3,000 set against the post-change gain first.
        slices = {s.period: s for s in higher.rate_slices}
        self.assertEqual(slices["2024-04-06 to 2024-10-29"].taxable_gain, D(5000))
        self.assertEqual(slices["2024-04-06 to 2024-10-29"].rate, D("0.20"))
        self.assertEqual(slices["2024-10-30 to 2025-04-05"].taxable_gain, D(2000))
        self.assertEqual(slices["2024-10-30 to 2025-04-05"].rate, D("0.24"))
        self.assertEqual(higher.estimated_cgt, D(1000) + D(480))
        basic = result.tax_year_summary("2024/25", tax_band="basic")
        self.assertEqual(basic.estimated_cgt, D(5000) * D("0.10") + D(2000) * D("0.18"))

    def test_2023_24_rates_are_pre_budget(self):
        result = compute_cgt([buy("2020-01-01", 100, 1000), sell("2023-06-01", 100, 11000)])
        summary = result.tax_year_summary("2023/24", tax_band="higher")
        self.assertEqual(summary.taxable_gain, D(4000))
        self.assertEqual(summary.estimated_cgt, D(800))


if __name__ == "__main__":
    unittest.main()
