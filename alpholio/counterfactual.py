"""Cash-flow-matched total return comparisons, using dated account-currency prices."""

from bisect import bisect_left
from dataclasses import dataclass
from datetime import date
from decimal import Decimal, localcontext


@dataclass(frozen=True)
class Comparison:
    contributed_net: Decimal
    actual: Decimal
    alternative: Decimal

    @property
    def difference(self):
        return self.alternative - self.actual


def compare(flows, closes, as_of: date, actual: Decimal, replaced=None, cost_bps=0):
    """Each flow trades at the first supplied close on/after its London date.

    Positive flows buy fractional units. Negative flows require sufficient units.
    When replacing one holding, retain everything else at its actual terminal value.
    """
    if not 0 <= cost_bps < 10000 or not actual.is_finite():
        raise ValueError("Invalid costs or actual value")
    if replaced is not None and (not replaced.is_finite() or replaced < 0):
        raise ValueError("Invalid sleeve value")
    dates = sorted(d for d in closes if d <= as_of)
    if not dates or (as_of - dates[-1]).days > 5:
        raise ValueError("No recent closing price")
    if any(not closes[d].is_finite() or closes[d] <= 0 for d in dates):
        raise ValueError("Invalid price")
    if not flows or not any(v > 0 for v in flows.values()):
        raise ValueError("No funding history")
    with localcontext() as ctx:
        ctx.prec = 48
        units = Decimal(0)
        fee = Decimal(cost_bps) / 10000
        for day, amount in sorted(flows.items()):
            index = bisect_left(dates, day)
            if index == len(dates) or (dates[index] - day).days > 5:
                raise ValueError("Missing execution price")
            price = closes[dates[index]]
            if not amount.is_finite():
                raise ValueError("Invalid flow")
            if amount >= 0:
                units += amount / (price * (1 + fee))
            else:
                if -amount > units * price * (1 - fee):
                    raise ValueError("Alternative cannot fund the required withdrawal")
                units += amount / (price * (1 - fee))
        retained = Decimal(0) if replaced is None else actual - replaced
        return Comparison(sum(flows.values()), actual, retained + units * closes[dates[-1]])


def main():
    import argparse
    import csv
    import json
    from pathlib import Path

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("ledger", type=Path)
    parser.add_argument("prices", type=Path)
    parser.add_argument("--cost-bps", type=int, default=0)
    args = parser.parse_args()
    data = json.loads(args.ledger.read_text())
    prices = {}
    with args.prices.open(newline="") as source:
        for row in csv.DictReader(source):
            day = date.fromisoformat(row["date"])
            if row["currency"] != data["currency"] or day in prices:
                raise ValueError("Mismatched currency or duplicate quote")
            prices[day] = Decimal(row["close"])
    result = compare(
        {date.fromisoformat(k): Decimal(v) for k, v in data["flows"].items()},
        prices, date.fromisoformat(data["as_of"]), Decimal(data["actual"]),
        Decimal(data["replaced"]) if data["replaced"] is not None else None,
        args.cost_bps,
    )
    print(data["currency"], "as of", data["as_of"])
    print(f"Net flows into strategy {result.contributed_net:,.2f}")
    print(f"Actual portfolio {result.actual:,.2f}")
    print(f"Alternative portfolio {result.alternative:,.2f}")
    print(f"Difference {result.difference:+,.2f}")


if __name__ == "__main__":
    main()
