import unittest
from datetime import date
from decimal import Decimal as D
from alpholio.corporate_actions import PositionPool, apply_split
from alpholio.dca_lump_sum import compare_lump_sum_vs_dca


def day(i):
    return date(2026, 1, i)


class CapitalConservationTests(unittest.TestCase):
    def test_fully_disposed_pool_releases_all_cost(self):
        pool = PositionPool("A", D(1), D("10.004"))
        result = apply_split(pool, D(1), D(2), day(1), D(12), True)
        self.assertEqual(result.remaining_pool.total_cost_gbp, 0)

    def test_dca_does_not_borrow(self):
        result = compare_lump_sum_vs_dca(D(100), [D(0), D(0)], 2, D(-1))
        self.assertGreaterEqual(result.path[-1].dca_cash_gbp, 0)
