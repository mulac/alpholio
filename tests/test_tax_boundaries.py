import unittest
from datetime import date
from decimal import Decimal as D
from types import SimpleNamespace
from alpholio import tax_cgt, tax_pack
from alpholio.core.models import Batch, Event
from alpholio.database import connect
from alpholio.tax_export import tax_summary
from alpholio.ledger import cash_flows
from alpholio.portfolio.management import sync


def day(i):
    return date(2026, 1, i)


def event(i, amount, kind, description=None):
    return Event(
        external_id=str(i),
        occurred_at=f"{day(i)}T12:00:00Z",
        amount=amount,
        currency="GBP",
        kind=kind,
        description=description,
    )


class TaxLedgerTests(unittest.TestCase):
    def setUp(self):
        self.db = connect(":memory:")
        self.addCleanup(self.db.close)

    def test_isa_stays_sheltered(self):
        buy = event(1, -100, "buy").model_copy(
            update={"instrument": "A", "quantity": D(1)}
        )
        sell = event(2, 200, "sell").model_copy(
            update={"instrument": "A", "quantity": D(-1)}
        )
        batch = Batch(account="isa", raw={"test": "{}"}, events=[buy, sell])
        sync(
            self.db,
            SimpleNamespace(provider="trading212", label="isa", sync=lambda _: batch),
        )
        rows = cash_flows(self.db)
        result = tax_cgt.compute_cgt(tax_cgt.trade_lots_from_records(rows))
        self.assertEqual(len(result.disposals), 0)

    def test_wrapper_is_required_for_bare_trades(self):
        trade = event(1, -100, "buy").model_copy(
            update={"instrument": "A", "quantity": D(1)}
        )
        with self.assertRaisesRegex(tax_cgt.CgtInputError, "wrapper"):
            tax_cgt.trade_lots_from_records([trade])

    def test_split_sale_and_pack_preserve_cost_and_wrapper(self):
        buy = event(1, -100, "buy").model_copy(
            update={"instrument": "A", "quantity": D(10)}
        )
        sell = event(3, 90, "sell").model_copy(
            update={"instrument": "A", "quantity": D(-6)}
        )
        for label in ("isa", "invest"):
            batch = Batch(account=label, raw={"test": "{}"}, events=[buy, sell])
            sync(
                self.db,
                SimpleNamespace(
                    provider="trading212", label=label, sync=lambda _: batch
                ),
            )
        rows = cash_flows(self.db)
        lots = tax_cgt.trade_lots_from_records(rows)
        split = tax_cgt.TradeLot("A", day(2), "split", split_ratio=D(2))
        result = tax_cgt.compute_cgt([*lots, split])
        (sale,) = result.disposals
        self.assertEqual(result.excluded_wrapped, 2)
        self.assertEqual(result.pools[0].cost_gbp + sale.matches[0].cost_gbp, D(100))
        pack = tax_pack.build_uk_tax_year_pack(
            "2025/26", disposals=tax_pack.disposals_from_cgt(result)
        )
        self.assertEqual(pack.capital_gains.net_gain_gbp, D(60))
        self.assertEqual(
            pack.capital_gains.total_proceeds_gbp,
            D(tax_summary(self.db, as_of=day(3))["years"][0]["gia"]["disposals"]),
        )
        with self.assertRaisesRegex(tax_cgt.CgtInputError, "wrapper"):
            tax_cgt.trade_lots_from_records(
                rows, wrappers={("trading212", "invest"): "gia"}
            )

    def test_incomplete_disposal_cannot_be_exported_as_zero_basis(self):
        sale = tax_cgt.TradeLot("A", day(3), "sell", quantity=D(1), amount=D(50))
        with self.assertRaises(tax_pack.TaxPackInputError):
            tax_pack.disposals_from_cgt(tax_cgt.compute_cgt([sale]))

    def test_unclassified_alias_requires_a_mapping(self):
        buy = event(1, -100, "buy").model_copy(
            update={"instrument": "A", "quantity": D(1)}
        )
        batch = Batch(account="a", raw={"test": "{}"}, events=[buy])
        sync(
            self.db,
            SimpleNamespace(provider="ibkr", label="family", sync=lambda _: batch),
        )
        rows = cash_flows(self.db)
        with self.assertRaises(tax_cgt.CgtInputError):
            tax_cgt.trade_lots_from_records(rows)
        (lot,) = tax_cgt.trade_lots_from_records(
            rows, wrappers={("ibkr", "family"): "sipp"}
        )
        self.assertFalse(lot.taxable)
        self.assertFalse(tax_summary(self.db, as_of=day(2))["complete"])

    def test_description_cannot_turn_an_invest_deposit_into_an_isa_subscription(self):
        from alpholio.planning import isa_allowance

        deposit = event(1, 100, "deposit", "ISA savings goal")
        batch = Batch(account="a", raw={"test": "{}"}, events=[deposit])
        sync(
            self.db,
            SimpleNamespace(
                provider="trading212", label="invest", sync=lambda _: batch
            ),
        )
        self.assertEqual(isa_allowance(self.db, as_of=day(2))["contributed"], "0")

    def test_unconverted_subscription_withholds_headroom(self):
        from alpholio.planning import isa_allowance

        deposit = event(1, 100, "deposit").model_copy(update={"currency": "USD"})
        batch = Batch(account="a", raw={"test": "{}"}, events=[deposit])
        sync(
            self.db, SimpleNamespace(provider="ibkr", label="isa", sync=lambda _: batch)
        )
        with self.assertRaisesRegex(ValueError, "headroom"):
            isa_allowance(self.db, as_of=day(2))
        self.assertFalse(tax_summary(self.db, as_of=day(2))["complete"])

    def test_shared_adult_allowance_and_uncertain_inflows(self):
        from alpholio.planning import isa_allowance, planning_snapshot

        for label, kind, currency, expected in (
            ("lisa", "deposit", "GBP", "19000"),
            ("jisa", "deposit", "GBP", "20000"),
            ("family", "deposit", "GBP", None),
            ("isa", "deposit", "USD", None),
            ("isa", "transfer", "GBP", None),
        ):
            with self.subTest(label=label, kind=kind, currency=currency):
                db = connect(":memory:")
                self.addCleanup(db.close)
                row = event(1, 1000, kind).model_copy(update={"currency": currency})
                batch = Batch(account="a", raw={"test": "{}"}, events=[row])
                sync(db, SimpleNamespace(provider="ibkr", label=label, sync=lambda _: batch))
                summary = tax_summary(db, as_of=day(2))
                isa = summary["years"][0]["isa"]
                plan = planning_snapshot(db, as_of=day(2))
                self.assertEqual(plan["isa"]["remaining"], expected)
                self.assertEqual(isa["headroom"], expected)
                self.assertEqual(isa["remaining"], expected)
                if expected is None:
                    self.assertFalse(summary["complete"])
                    self.assertIsNone(isa["oversubscribed"])
                    with self.assertRaisesRegex(ValueError, "headroom"):
                        isa_allowance(db, as_of=day(2))
                else:
                    self.assertEqual(isa_allowance(db, as_of=day(2))["remaining"], expected)
