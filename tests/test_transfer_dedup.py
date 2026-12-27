"""Comprehensive unit and SQLite integration tests for bipartite transfer deduplication."""

import random
import unittest
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from unittest.mock import Mock
from zoneinfo import ZoneInfo

from alpholio.core.models import Batch, Event
from alpholio.custodians.monzo import transaction as monzo_transaction
from alpholio.database import connect
from alpholio.ledger import cash_flows
from alpholio.portfolio.management import sync
from alpholio.transfers import (
    Boundary,
    Confidence,
    LedgerFlow,
    MatchConfig,
    Overrides,
    PairOverride,
    TransferError,
    UK_BANK_HOLIDAYS,
    business_days_between,
    deduplicate,
    detect_transfers,
    external_cash_flows,
    is_pot_movement,
    match_pairs,
    net_external,
    xirr,
)

LONDON = ZoneInfo("Europe/London")


def _at(year, month, day, hour=10, minute=0, tz=LONDON):
    return datetime(year, month, day, hour, minute, tzinfo=tz)


def _monzo(fid, when, amount, *, label="personal", description="", counterparty=None,
           reference=None, scheme="payport_faster_payments", flow_type="transfer",
           kind="bank_transaction", status="posted", category="transfers",
           metadata=None, fee_base=None, excluded=False):
    return LedgerFlow(
        id=fid,
        provider="monzo",
        label=label,
        occurred_at=when,
        amount=Decimal(str(amount)),
        currency="GBP",
        flow_type=flow_type,
        kind=kind,
        status=status,
        description=description,
        counterparty=counterparty,
        reference=reference,
        scheme=scheme,
        category=category,
        metadata=metadata or {},
        fee_base=Decimal(str(fee_base)) if fee_base is not None else None,
        excluded=excluded,
    )


def _broker(fid, provider, when, amount, *, label="isa", currency="GBP",
            amount_base=None, flow_type="deposit", status="posted",
            description="", excluded=False):
    return LedgerFlow(
        id=fid,
        provider=provider,
        label=label,
        occurred_at=when,
        amount=Decimal(str(amount)),
        currency=currency,
        amount_base=Decimal(str(amount_base)) if amount_base is not None else None,
        flow_type=flow_type,
        kind=flow_type,
        status=status,
        description=description,
        excluded=excluded,
    )


class BusinessDayCalendarTests(unittest.TestCase):
    def test_business_days_skip_weekends_and_bank_holidays(self):
        # Friday -> Monday is 1 business day
        self.assertEqual(business_days_between(date(2026, 3, 6), date(2026, 3, 9)), 1)
        # Thursday before Good Friday (2026-04-03) -> Tuesday after Easter Monday (2026-04-06) is 1 business day
        self.assertIn(date(2026, 4, 3), UK_BANK_HOLIDAYS)
        self.assertIn(date(2026, 4, 6), UK_BANK_HOLIDAYS)
        self.assertEqual(business_days_between(date(2026, 4, 2), date(2026, 4, 7)), 1)
        # Signed negative count
        self.assertEqual(business_days_between(date(2026, 4, 7), date(2026, 4, 2)), -1)
        self.assertEqual(business_days_between(date(2026, 4, 2), date(2026, 4, 2)), 0)

    def test_easter_bank_holidays_extend_calendar_window(self):
        # Thu 2 Apr 2026 -> Thu 9 Apr 2026 is 7 calendar days, but only 3 business days (Tue, Wed, Thu)
        out = _monzo("m1", _at(2026, 4, 2, 16), "-1000", counterparty="Trading 212 UK")
        inn = _broker("t1", "trading212", _at(2026, 4, 9, 9), "1000")
        res = deduplicate([out, inn])
        self.assertEqual(len(res.applied_pairs), 1)
        self.assertEqual(res.applied_pairs[0].lag_business_days, 3)
        self.assertEqual(res.applied_pairs[0].tier, Confidence.EXACT)

    def test_london_dates_used_for_late_utc_timestamps(self):
        # During BST (July), 23:30 UTC on Jul 1 is 00:30 BST on Jul 2 in London
        out = _monzo("m1", datetime(2026, 7, 1, 23, 30, tzinfo=UTC), "-500",
                     counterparty="Trading 212")
        inn = _broker("t1", "trading212", _at(2026, 7, 2, 9, 0), "500")
        res = deduplicate([out, inn])
        self.assertEqual(len(res.applied_pairs), 1)
        self.assertEqual(res.applied_pairs[0].lag_business_days, 0)


class CounterpartyAndSettlementTests(unittest.TestCase):
    def test_exact_faster_payments_monzo_to_trading212_and_ibkr(self):
        t212_res = deduplicate([
            _monzo("m1", _at(2026, 3, 2, 9), "-500", counterparty="Trading 212 UK Ltd"),
            _broker("t1", "trading212", _at(2026, 3, 2, 10), "500"),
        ])
        self.assertEqual(len(t212_res.applied_pairs), 1)
        self.assertEqual(t212_res.applied_pairs[0].tier, Confidence.EXACT)
        self.assertIn("counterparty_trading212", t212_res.applied_pairs[0].reasons)

        ibkr_citi = deduplicate([
            _monzo("m2", _at(2026, 3, 2, 9), "-1200", counterparty="Citibank N.A. London"),
            _broker("i1", "ibkr", _at(2026, 3, 4, 14), "1200", label="default"),
        ])
        self.assertEqual(len(ibkr_citi.applied_pairs), 1)
        self.assertEqual(ibkr_citi.applied_pairs[0].tier, Confidence.EXACT)
        self.assertEqual(ibkr_citi.applied_pairs[0].lag_business_days, 2)
        self.assertIn("ibkr_client_money_bank", ibkr_citi.applied_pairs[0].reasons)

        ibkr_jpm = deduplicate([
            _monzo("m3", _at(2026, 3, 2, 9), "-800", description="J.P. Morgan Chase Client"),
            _broker("i2", "ibkr", _at(2026, 3, 3, 11), "800", label="default"),
        ])
        self.assertEqual(len(ibkr_jpm.applied_pairs), 1)
        self.assertEqual(ibkr_jpm.applied_pairs[0].tier, Confidence.EXACT)

    def test_truelayer_and_missing_counterparty_are_probable_not_exact(self):
        truelayer = deduplicate([
            _monzo("m1", _at(2026, 3, 2, 9), "-300", description="TrueLayer Open Banking"),
            _broker("t1", "trading212", _at(2026, 3, 2, 10), "300"),
        ])
        self.assertEqual(len(truelayer.applied_pairs), 0)
        self.assertEqual(len(truelayer.review_pairs), 1)
        self.assertEqual(truelayer.review_pairs[0].tier, Confidence.PROBABLE)
        self.assertIn("open_banking_truelayer", truelayer.review_pairs[0].reasons)

        no_evidence = deduplicate([
            _monzo("m2", _at(2026, 3, 2, 9), "-300", description="Bank transfer"),
            _broker("t2", "trading212", _at(2026, 3, 2, 10), "300"),
        ])
        self.assertEqual(len(no_evidence.applied_pairs), 0)
        self.assertEqual(len(no_evidence.review_pairs), 1)
        self.assertEqual(no_evidence.review_pairs[0].tier, Confidence.PROBABLE)

    def test_counterparty_naming_other_broker_blocks_match(self):
        res = deduplicate([
            _monzo("m1", _at(2026, 3, 2, 9), "-500", counterparty="Interactive Brokers"),
            _broker("t1", "trading212", _at(2026, 3, 2, 10), "500"),
        ])
        self.assertEqual(res.matches, ())
        self.assertTrue(any("counterparty_names_other_broker" in u.reason for u in res.unmatched))

    def test_withdrawal_from_broker_back_to_monzo(self):
        res = deduplicate([
            _broker("t1", "trading212", _at(2026, 3, 2, 9), "-750", flow_type="withdrawal"),
            _monzo("m1", _at(2026, 3, 4, 15), "750", counterparty="T212 UK"),
        ])
        self.assertEqual(len(res.applied_pairs), 1)
        m = res.applied_pairs[0]
        self.assertEqual(m.outflow_id, "t1")
        self.assertEqual(m.inflow_id, "m1")
        self.assertEqual(m.lag_business_days, 2)

    def test_lag_beyond_three_business_days_does_not_match(self):
        res = deduplicate([
            _monzo("m1", _at(2026, 3, 2, 9), "-500", counterparty="Trading 212"),
            _broker("t1", "trading212", _at(2026, 3, 6, 9), "500"),  # 4 business days
        ])
        self.assertEqual(res.matches, ())

    def test_card_topup_posting_skew_inflow_first_is_probable(self):
        res = deduplicate([
            _monzo("m1", _at(2026, 3, 3, 9), "-250", counterparty="Trading 212",
                   scheme="mastercard", flow_type="spending"),
            _broker("t1", "trading212", _at(2026, 3, 2, 18), "250"),
        ])
        self.assertEqual(len(res.applied_pairs), 0)
        self.assertEqual(len(res.review_pairs), 1)
        self.assertEqual(res.review_pairs[0].lag_business_days, -1)
        self.assertIn("posting_skew_inflow_first", res.review_pairs[0].reasons)

    def test_unrelated_broker_to_broker_rows_are_not_paired(self):
        res = deduplicate([
            _broker("t1", "trading212", _at(2026, 3, 2, 9), "-500", flow_type="withdrawal"),
            _broker("i1", "ibkr", _at(2026, 3, 2, 10), "500", label="default"),
        ])
        self.assertEqual(res.matches, ())


class BipartiteAssignmentTests(unittest.TestCase):
    def test_duplicate_same_day_identical_amounts_pair_one_to_one(self):
        flows = [
            _monzo("m1", _at(2026, 3, 2, 9, 0), "-500", counterparty="Trading 212"),
            _monzo("m2", _at(2026, 3, 2, 9, 5), "-500", counterparty="Trading 212"),
            _broker("t1", "trading212", _at(2026, 3, 2, 10, 0), "500"),
            _broker("t2", "trading212", _at(2026, 3, 2, 10, 5), "500"),
        ]
        res = deduplicate(flows)
        self.assertEqual(len(res.applied_pairs), 2)
        self.assertEqual({m.outflow_id for m in res.applied_pairs}, {"m1", "m2"})
        self.assertEqual({m.inflow_id for m in res.applied_pairs}, {"t1", "t2"})
        self.assertEqual(res.unmatched, ())

    def test_three_outflows_two_inflows_leave_one_unmatched(self):
        flows = [
            _monzo("m1", _at(2026, 3, 2, 9), "-500", counterparty="Trading 212"),
            _monzo("m2", _at(2026, 3, 2, 10), "-500", counterparty="Trading 212"),
            _monzo("m3", _at(2026, 3, 2, 11), "-500", counterparty="Trading 212"),
            _broker("t1", "trading212", _at(2026, 3, 2, 12), "500"),
            _broker("t2", "trading212", _at(2026, 3, 2, 13), "500"),
        ]
        res = deduplicate(flows)
        self.assertEqual(len(res.applied_pairs), 2)
        self.assertEqual(len(res.unmatched), 1)
        self.assertEqual(res.unmatched[0].reason, "candidate_taken_by_better_global_assignment")

    def test_global_assignment_beats_greedy_stranding_trap(self):
        # Greedy trap:
        # m_early (Mon 2 Mar) can match t_mid (Thu 5 Mar, lag 3) OR t_early (Tue 3 Mar, lag 1).
        # m_late  (Thu 5 Mar) can ONLY match t_mid (Thu 5 Mar, lag 0); it CANNOT match t_early (lag -2).
        # A greedy algorithm matching m_early -> t_early works, whereas if m_early is on Wed 4 Mar
        # and m_late is on Mon 2 Mar:
        #   m_a (Mon 2 Mar) -> t_x (Tue 3 Mar, lag 1) OR t_y (Thu 5 Mar, lag 3)
        #   m_b (Tue 3 Mar) -> t_x (Tue 3 Mar, lag 0) ONLY if t_y is Fri 6 Mar? No:
        #   m_a (Mon 2 Mar): eligible for t_1 (Mon 2 Mar, lag 0) and t_2 (Thu 5 Mar, lag 3)
        #   m_b (Thu 5 Mar): eligible ONLY for t_2 (Thu 5 Mar, lag 0) — t_1 is lag -3 (ineligible)
        # Better classic greedy trap:
        #   m1 (Mon 2 Mar): eligible for t1 (Tue 3 Mar, lag 1) and t2 (Thu 5 Mar, lag 3)
        #   m2 (Wed 4 Mar): eligible for t1 (Tue 3 Mar, lag -1) and t2 (Thu 5 Mar, lag 1)
        # Even sharper (cardinality trap where greedy strands 1 pair!):
        #   m1 (Mon 2 Mar): eligible for t1 (Tue 3 Mar, lag 1) [score 97] and t2 (Thu 5 Mar, lag 3) [score 89]
        #   m2 (Fri 6 Mar): NOT eligible for t1 (lag -3), eligible ONLY for t2 (Thu 5 Mar, lag -1)!
        #   A greedy matcher picking highest score for m1 chooses m1->t2? No, m1->t1 leaves m2->t2.
        #   Flip it:
        #   m1 (Mon 2 Mar): t1 (Mon 2 Mar, lag 0, score 100) and t2 (Thu 5 Mar, lag 3, score 89)
        #   m2 (Thu 5 Mar): t1 (Mon 2 Mar, lag -3, INELIGIBLE) and t2 (Thu 5 Mar, lag 0, score 100)
        #   Now flip so m1's greedy nearest IS the only match for m2:
        #   m1 (Mon 2 Mar): t_shared (Thu 5 Mar, lag 3) is farther than t_only_m1 (Tue 3 Mar, lag 1)...
        #   We want m1's NEAREST to be t_only_m2:
        #   m1 (Tue 3 Mar): t_only_m2 (Tue 3 Mar, lag 0, score 100) and t_late (Fri 6 Mar, lag 3, score 89)
        #   m2 (Mon 2 Mar): t_only_m2 (Tue 3 Mar, lag 1, score 97) ONLY! (t_late is Fri 6 Mar = lag 4, INELIGIBLE!)
        #   If processed by highest score or if m1 takes t_only_m2 (lag 0), m2 is STRANDED!
        #   Global bipartite assignment MUST assign m2 -> t_only_m2 and m1 -> t_late (cardinality 2)!
        flows = [
            _monzo("m_mon", _at(2026, 3, 2, 9), "-500", counterparty="Trading 212"),
            _monzo("m_tue", _at(2026, 3, 3, 9), "-500", counterparty="Trading 212"),
            _broker("t_tue", "trading212", _at(2026, 3, 3, 10), "500"),
            _broker("t_fri", "trading212", _at(2026, 3, 6, 10), "500"),
        ]
        res = deduplicate(flows)
        self.assertEqual(len(res.applied_pairs), 2)
        paired = {(m.outflow_id, m.inflow_id) for m in res.applied_pairs}
        self.assertEqual(paired, {("m_mon", "t_tue"), ("m_tue", "t_fri")})

        # Also verify via legacy dict match_pairs()
        dict_rows = [
            dict(id=1, provider="monzo", label="default", external_id="m_tue",
                 occurred_at=_at(2026, 3, 3, 9).isoformat(), amount_base="-500",
                 flow_type="transfer", counterparty="Trading 212"),
            dict(id=2, provider="monzo", label="default", external_id="m_mon",
                 occurred_at=_at(2026, 3, 2, 9).isoformat(), amount_base="-500",
                 flow_type="transfer", counterparty="Trading 212"),
            dict(id=3, provider="trading212", label="isa", external_id="t_tue",
                 occurred_at=_at(2026, 3, 3, 10).isoformat(), amount_base="500",
                 flow_type="deposit"),
            dict(id=4, provider="trading212", label="isa", external_id="t_fri",
                 occurred_at=_at(2026, 3, 6, 10).isoformat(), amount_base="500",
                 flow_type="deposit"),
        ]
        pairs = match_pairs(dict_rows, window_days=3)
        self.assertEqual(len(pairs), 2)
        self.assertEqual(
            {(p["outflow"]["external_id"], p["inflow"]["external_id"]) for p in pairs},
            {("m_mon", "t_tue"), ("m_tue", "t_fri")},
        )

    def test_result_is_independent_of_input_order_and_rejects_duplicate_ids(self):
        flows = [
            _monzo("m1", _at(2026, 3, 2, 9), "-500", counterparty="Trading 212"),
            _monzo("m2", _at(2026, 3, 3, 9), "-500", counterparty="Trading 212"),
            _broker("t1", "trading212", _at(2026, 3, 3, 10), "500"),
            _broker("t2", "trading212", _at(2026, 3, 6, 10), "500"),
        ]
        baseline = deduplicate(flows).matches
        rng = random.Random(42)
        for _ in range(10):
            shuffled = list(flows)
            rng.shuffle(shuffled)
            self.assertEqual(deduplicate(shuffled).matches, baseline)

        with self.assertRaises(ValueError):
            deduplicate([flows[0], flows[0]])


class FeeFxStatusAndPotTests(unittest.TestCase):
    def test_card_fee_and_explicit_fee_are_probable_not_exact(self):
        # 0.7% card fee on £1000 = £7.00 shortfall (within 3% fee tolerance)
        res = deduplicate([
            _monzo("m1", _at(2026, 3, 2, 9), "-1000", counterparty="Trading 212",
                   scheme="mastercard", flow_type="spending"),
            _broker("t1", "trading212", _at(2026, 3, 2, 9, 5), "993"),
        ])
        self.assertEqual(len(res.applied_pairs), 0)
        self.assertEqual(len(res.review_pairs), 1)
        self.assertEqual(res.review_pairs[0].tier, Confidence.PROBABLE)

        # Explicit fee_base recognised
        res_explicit = deduplicate([
            _monzo("m2", _at(2026, 3, 2, 9), "-1000", counterparty="Trading 212",
                   fee_base="7.00"),
            _broker("t2", "trading212", _at(2026, 3, 2, 9, 5), "993"),
        ])
        self.assertEqual(len(res_explicit.review_pairs), 1)
        self.assertIn("amount_fee_explained_7.00", res_explicit.review_pairs[0].reasons)

        # Shortfall beyond fee tolerance rejected
        too_short = deduplicate([
            _monzo("m3", _at(2026, 3, 2, 9), "-1000", counterparty="Trading 212"),
            _broker("t3", "trading212", _at(2026, 3, 2, 9, 5), "900"),
        ])
        self.assertEqual(too_short.matches, ())

        # Broker credit larger than bank debit rejected
        over = deduplicate([
            _monzo("m4", _at(2026, 3, 2, 9), "-1000", counterparty="Trading 212"),
            _broker("t4", "trading212", _at(2026, 3, 2, 9, 5), "1001"),
        ])
        self.assertEqual(over.matches, ())

    def test_fx_tolerance_for_usd_ibkr_deposit(self):
        within = deduplicate([
            _monzo("m1", _at(2026, 3, 2, 9), "-1000", counterparty="Interactive Brokers"),
            _broker("i1", "ibkr", _at(2026, 3, 3, 10), "1260", label="default",
                    currency="USD", amount_base="992.00"),
        ])
        self.assertEqual(len(within.applied_pairs), 0)
        self.assertEqual(len(within.review_pairs), 1)
        self.assertEqual(within.review_pairs[0].tier, Confidence.PROBABLE)

        outside = deduplicate([
            _monzo("m2", _at(2026, 3, 2, 9), "-1000", counterparty="Interactive Brokers"),
            _broker("i2", "ibkr", _at(2026, 3, 3, 10), "1260", label="default",
                    currency="USD", amount_base="950.00"),
        ])
        self.assertEqual(outside.matches, ())

        no_gbp = deduplicate([
            _monzo("m3", _at(2026, 3, 2, 9), "-1000", counterparty="Interactive Brokers"),
            _broker("i3", "ibkr", _at(2026, 3, 3, 10), "1260", label="default",
                    currency="USD", amount_base=None),
        ])
        self.assertEqual(no_gbp.matches, ())

    def test_reversed_declined_pending_and_pot_transfers_never_match(self):
        for bad_status in ("reversed", "declined", "pending"):
            res = deduplicate([
                _monzo("m1", _at(2026, 3, 2, 9), "-500", counterparty="Trading 212",
                       status=bad_status),
                _broker("t1", "trading212", _at(2026, 3, 2, 10), "500"),
            ])
            self.assertEqual(res.matches, ())

        pot_kind = _monzo("p1", _at(2026, 3, 2, 9), "-500", counterparty="Trading 212",
                          kind="pot_transfer", scheme="uk_pot")
        pot_meta = _monzo("p2", _at(2026, 3, 2, 9), "-500", counterparty="Trading 212",
                          metadata={"pot_id": "pot_123"})
        self.assertTrue(is_pot_movement(pot_kind))
        self.assertTrue(is_pot_movement(pot_meta))
        res_pot = deduplicate([
            pot_kind,
            pot_meta,
            _broker("t1", "trading212", _at(2026, 3, 2, 10), "500"),
        ])
        self.assertEqual(res_pot.matches, ())
        self.assertTrue(any(u.reason == "monzo_pot_internal" for u in res_pot.unmatched))

    def test_manual_overrides_force_forbid_and_lock(self):
        m = _monzo("m1", _at(2026, 3, 2, 9), "-500", description="Bank transfer")
        t = _broker("t1", "trading212", _at(2026, 3, 2, 10), "500")
        # Without override, only probable
        self.assertEqual(len(deduplicate([m, t]).applied_pairs), 0)
        # Forced -> manual_match and applied
        forced = deduplicate([m, t], overrides=Overrides(forced=(PairOverride("m1", "t1", "confirmed"),)))
        self.assertEqual(len(forced.applied_pairs), 1)
        self.assertEqual(forced.applied_pairs[0].tier, Confidence.MANUAL)

        # Forbid prevents exact match
        m_exact = _monzo("m2", _at(2026, 3, 2, 9), "-500", counterparty="Trading 212")
        forbidden = deduplicate([m_exact, t], overrides=Overrides(forbidden=(PairOverride("m2", "t1"),)))
        self.assertEqual(forbidden.matches, ())

        # Lock external keeps row out of matching
        locked = deduplicate([m_exact, t], overrides=Overrides(locked_external=frozenset({"m2"})))
        self.assertEqual(locked.matches, ())


class BoundaryAndXirrInvarianceTests(unittest.TestCase):
    def test_xirr_and_net_external_invariant_when_monzo_inside_portfolio(self):
        # Salary +£10,000 arrives in Monzo on 2026-01-05.
        # Portfolio grows to £11,000 by 2027-01-05 -> 10% annual return.
        salary = _monzo("sal", _at(2026, 1, 5, 9), "10000", description="Salary",
                        category="income", flow_type="deposit")
        base_flows = [salary]
        base_res = deduplicate(base_flows)
        base_ext = external_cash_flows(base_flows, base_res, boundary=Boundary.CONSOLIDATED)
        self.assertEqual(net_external(base_ext), Decimal("10000"))
        base_xirr = xirr([*((e.day, -e.amount_gbp) for e in base_ext), (date(2027, 1, 5), Decimal("11000"))])
        self.assertIsNotNone(base_xirr)

        # Now add internal transfers: Monzo -> Trading 212 (£4,000), Monzo -> IBKR (£2,000),
        # Trading 212 -> Monzo withdrawal (£500), and a Monzo pot transfer (£1,000).
        with_internal = [
            salary,
            _monzo("m_t212", _at(2026, 2, 2, 9), "-4000", counterparty="Trading 212"),
            _broker("t212_in", "trading212", _at(2026, 2, 2, 10), "4000"),
            _monzo("m_ibkr", _at(2026, 3, 2, 9), "-2000", counterparty="Citibank"),
            _broker("ibkr_in", "ibkr", _at(2026, 3, 4, 14), "2000", label="default"),
            _broker("t212_out", "trading212", _at(2026, 6, 1, 9), "-500", flow_type="withdrawal"),
            _monzo("m_back", _at(2026, 6, 3, 12), "500", counterparty="Trading 212"),
            _monzo("m_pot", _at(2026, 4, 1, 9), "-1000", kind="pot_transfer", scheme="uk_pot"),
        ]
        res = deduplicate(with_internal)
        self.assertEqual(len(res.applied_pairs), 3)
        ext = external_cash_flows(with_internal, res, boundary=Boundary.CONSOLIDATED)
        self.assertEqual(net_external(ext), Decimal("10000"))
        internal_xirr = xirr([*((e.day, -e.amount_gbp) for e in ext), (date(2027, 1, 5), Decimal("11000"))])
        self.assertAlmostEqual(internal_xirr, base_xirr, places=10)

        # Under BROKERS_ONLY, only broker legs count as external (+4000 + 2000 - 500 = +5500)
        broker_ext = external_cash_flows(with_internal, res, boundary=Boundary.BROKERS_ONLY)
        self.assertEqual(net_external(broker_ext), Decimal("5500"))


class SqliteAndMonzoIntegrationTests(unittest.TestCase):
    def test_monzo_transaction_extracts_scheme_counterparty_and_reference(self):
        tx = dict(
            id="tx1",
            account_id="acc_1",
            created="2026-04-02T14:00:00.000Z",
            currency="GBP",
            amount=-100000,
            description="TRADING 212 UK LTD",
            category="transfers",
            settled="2026-04-02T14:00:05.000Z",
            scheme="payport_faster_payments",
            counterparty={"name": "Trading 212 UK Ltd"},
            notes="ISA top up",
        )
        ev = monzo_transaction(tx, "acc_1")
        self.assertEqual(ev.scheme, "payport_faster_payments")
        self.assertEqual(ev.counterparty, "Trading 212 UK Ltd")
        self.assertEqual(ev.reference, "ISA top up")

        # Merchant fallback when counterparty dict is empty
        tx_card = dict(
            id="tx2",
            account_id="acc_1",
            created="2026-04-02T15:00:00.000Z",
            currency="GBP",
            amount=-50000,
            description="TRADING212",
            category="general",
            settled="2026-04-02T15:00:05.000Z",
            scheme="mastercard",
            counterparty={},
            merchant={"name": "Trading 212"},
            metadata={"reference": "CARD-TOPUP"},
        )
        ev_card = monzo_transaction(tx_card, "acc_1")
        self.assertEqual(ev_card.scheme, "mastercard")
        self.assertEqual(ev_card.counterparty, "Trading 212")
        self.assertEqual(ev_card.reference, "CARD-TOPUP")

    def test_detect_transfers_brokers_only_vs_consolidated_and_review_pairs(self):
        # Easter 2026 T+3 settlement (Thu 2 Apr -> Thu 9 Apr = 3 business days) + probable pair
        for boundary, expected_excluded in (
            (Boundary.BROKERS_ONLY, {"m-dep": True, "t-dep": False, "t-wd": False, "m-wd": True}),
            (Boundary.CONSOLIDATED, {"m-dep": True, "t-dep": True, "t-wd": True, "m-wd": True}),
        ):
            with self.subTest(boundary=boundary.value):
                db = connect(":memory:")
                self.addCleanup(db.close)
                monzo = Mock(provider="monzo", label="personal")
                monzo.sync.return_value = Batch(account="m1", raw={"data": "{}"}, events=(
                    Event(external_id="m-dep", kind="bank_transaction",
                          occurred_at=_at(2026, 4, 2, 16), amount="-1000", currency="GBP",
                          description="Payment", category="transfers",
                          scheme="payport_faster_payments", counterparty="Trading 212 UK"),
                    Event(external_id="m-wd", kind="bank_transaction",
                          occurred_at=_at(2026, 4, 15, 11), amount="400", currency="GBP",
                          description="Payout", category="transfers",
                          scheme="payport_faster_payments", counterparty="Trading 212 UK"),
                    Event(external_id="m-prob", kind="bank_transaction",
                          occurred_at=_at(2026, 4, 20, 9), amount="-250", currency="GBP",
                          description="Bank transfer", category="transfers"),
                ))
                broker = Mock(provider="trading212", label="isa")
                broker.sync.return_value = Batch(account="t1", raw={"data": "{}"}, events=(
                    Event(external_id="t-dep", kind="deposit",
                          occurred_at=_at(2026, 4, 9, 9), amount="1000", currency="GBP"),
                    Event(external_id="t-wd", kind="withdrawal",
                          occurred_at=_at(2026, 4, 14, 10), amount="-400", currency="GBP"),
                    Event(external_id="t-prob", kind="deposit",
                          occurred_at=_at(2026, 4, 20, 10), amount="250", currency="GBP"),
                ))
                sync(db, monzo)
                sync(db, broker)

                result = detect_transfers(db, boundary=boundary)
                self.assertTrue(result["ok"])
                self.assertEqual(result["pairs"], 2)
                self.assertEqual(result["review_pairs"], 1)
                self.assertEqual(result["boundary"], boundary.value)

                rows = {r["external_id"]: r for r in cash_flows(db, annotate=False)}
                self.assertEqual(rows["m-dep"]["scheme"], "payport_faster_payments")
                self.assertEqual(rows["m-dep"]["counterparty"], "Trading 212 UK")
                for ext_id, want_excl in expected_excluded.items():
                    self.assertTrue(rows[ext_id]["internal_transfer"], ext_id)
                    self.assertIsNotNone(rows[ext_id]["transfer_pair_id"], ext_id)
                    self.assertEqual(rows[ext_id]["excluded"], want_excl, ext_id)

                # Probable pair is NOT auto-applied
                self.assertFalse(rows["m-prob"]["internal_transfer"])
                self.assertIsNone(rows["m-prob"]["transfer_pair_id"])
                self.assertFalse(rows["t-prob"]["internal_transfer"])

                # Second call is idempotent
                again = detect_transfers(db, boundary=boundary)
                self.assertEqual(again["pairs"], 0)
                self.assertEqual(again["updated"], 0)

    def test_detect_transfers_rejects_unknown_boundary(self):
        db = connect(":memory:")
        self.addCleanup(db.close)
        with self.assertRaises(TransferError):
            detect_transfers(db, boundary="invalid_scope")


if __name__ == "__main__":
    unittest.main()
