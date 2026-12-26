"""Replay ledger cash flows against allocation strategies and price series."""

from dataclasses import dataclass, field
from datetime import date, datetime
from decimal import Decimal, localcontext
from zoneinfo import ZoneInfo

from alpholio.backtest.metrics import max_drawdown, twr, xirr
from alpholio.backtest.prices import PriceError, calendar, close_on_or_after, close_on_or_before
from alpholio.database import number
from alpholio.flows import BASE
from alpholio.ledger import breakdown, cash_flows

LONDON = ZoneInfo("Europe/London")
ZERO = Decimal(0)


@dataclass(frozen=True)
class Strategy:
    weights: dict
    rebalance: str = "on_flow"
    cost_bps: int = 0
    reinvest_income: bool = True

    def normalised(self):
        if self.rebalance not in {"on_flow", "monthly", "never"}:
            raise ValueError("Unknown rebalance rule")
        if not 0 <= self.cost_bps < 10000:
            raise ValueError("Invalid costs")
        weights = {symbol: Decimal(str(weight)) for symbol, weight in self.weights.items()}
        if not weights or any(weight < 0 for weight in weights.values()):
            raise ValueError("Invalid allocation")
        total = sum(weights.values(), ZERO)
        if total <= 0:
            raise ValueError("Invalid allocation")
        return {symbol: weight / total for symbol, weight in weights.items()}


@dataclass
class BacktestResult:
    as_of: str
    currency: str
    strategy: dict
    benchmark: dict
    comparison: dict
    cash_flows: dict
    series: list = field(default_factory=list)

    def as_dict(self):
        return dict(as_of=self.as_of, currency=self.currency, strategy=self.strategy,
                    benchmark=self.benchmark, comparison=self.comparison,
                    cash_flows=self.cash_flows, series=self.series)


def parse_weights(text):
    weights = {}
    for item in text.split(","):
        item = item.strip()
        if not item:
            continue
        if ":" in item:
            symbol, weight = item.split(":", 1)
        elif "=" in item:
            symbol, weight = item.split("=", 1)
        else:
            symbol, weight = item, "1"
        weights[symbol.strip().upper()] = Decimal(weight)
    if not weights:
        raise ValueError("Invalid allocation")
    return weights


def _day(stamp):
    return datetime.fromisoformat(stamp).astimezone(LONDON).date()


def extract_flows(rows, *, include_bank_spending=False):
    """Turn classified ledger rows into dated GBP cash-flow buckets."""
    flows = []
    for row in rows:
        if row["amount_base"] is None:
            raise ValueError("Cash flow is missing a GBP conversion rate")
        amount = Decimal(row["amount_base"])
        kind = row["flow_type"]
        if kind == "spending" and not include_bank_spending:
            continue
        if kind in {"buy", "sell", "fx", "corporate_action", "other"}:
            continue
        flows.append(dict(day=_day(row["occurred_at"]), flow_type=kind, amount=amount,
                          provider=row["provider"], label=row["label"]))
    flows.sort(key=lambda item: (item["day"], item["flow_type"]))
    return flows


def _price(series_map, symbol, day):
    return close_on_or_after(series_map[symbol], day)[1]


def _mark(holdings, cash, series_map, day):
    value = cash
    for symbol, units in holdings.items():
        if units:
            value += units * close_on_or_before(series_map[symbol], day)[1]
    return value


def _trade(holdings, cash, series_map, day, target, cost_bps):
    nav = _mark(holdings, cash, series_map, day)
    fee = Decimal(cost_bps) / 10000
    # Sell first so buys can be funded.
    desired = {symbol: nav * weight for symbol, weight in target.items()}
    for symbol in list(holdings):
        price = _price(series_map, symbol, day)
        want = desired.get(symbol, ZERO) / price
        if holdings[symbol] > want:
            sold = holdings[symbol] - want
            cash += sold * price * (1 - fee)
            holdings[symbol] = want
    for symbol, weight in target.items():
        price = _price(series_map, symbol, day)
        want = desired[symbol] / price
        current = holdings.get(symbol, ZERO)
        if want > current:
            buy = want - current
            cost = buy * price * (1 + fee)
            if cost > cash + Decimal("1e-12"):
                buy = cash / (price * (1 + fee))
                cost = cash
            holdings[symbol] = current + buy
            cash -= cost
        else:
            holdings.setdefault(symbol, current)
    cash = max(cash, ZERO) if cash > Decimal("-1e-10") else cash
    if cash < 0:
        raise ValueError("Strategy cannot fund the required cash movement")
    return holdings, cash


def simulate(flows, prices, strategy: Strategy, *, as_of=None):
    weights = strategy.normalised()
    symbols = tuple(weights)
    missing = [symbol for symbol in symbols if symbol not in prices]
    if missing:
        raise PriceError("Missing price series")
    if not flows:
        raise ValueError("No funding history")
    start = min(item["day"] for item in flows)
    end = as_of or max(max(item["day"] for item in flows),
                       max(prices[symbols[0]]["closes"]))
    days = calendar({symbol: prices[symbol] for symbol in symbols}, start, end)
    total_return = all(prices[symbol]["kind"] in {"total_return", "cash"} for symbol in symbols)
    by_day = {}
    for item in flows:
        by_day.setdefault(item["day"], []).append(item)

    holdings = {symbol: ZERO for symbol in symbols}
    cash = ZERO
    contributed = ZERO
    navs = []
    twr_pairs = []
    investor = []
    peak_index = []
    last_month = None

    with localcontext() as ctx:
        ctx.prec = 48
        prev_nav = None
        for day in days:
            marked_before = _mark(holdings, cash, prices, day) if prev_nav is not None else None
            day_flows = by_day.get(day, [])
            # Apply flows dated on non-trading days on the next priced day.
            if day == days[0]:
                for earlier, items in by_day.items():
                    if earlier < day:
                        day_flows = items + day_flows
            external = ZERO
            income = ZERO
            costs = ZERO
            for item in day_flows:
                kind, amount = item["flow_type"], item["amount"]
                if kind == "deposit" or (kind == "transfer" and amount > 0):
                    cash += abs(amount)
                    external += abs(amount)
                    contributed += abs(amount)
                    investor.append((day, -abs(amount)))
                elif kind == "withdrawal" or kind == "spending" or (kind == "transfer" and amount < 0):
                    need = abs(amount)
                    cash -= need
                    external -= need
                    contributed -= need
                    investor.append((day, need))
                elif kind in {"dividend", "interest"}:
                    income += amount
                    # Total-return prices already include reinvested income.
                    if strategy.reinvest_income and not total_return:
                        cash += amount
                elif kind == "fee":
                    costs += abs(amount)
                    cash -= abs(amount)
            if cash < 0:
                # Raise cash by selling pro-rata before rebalancing.
                nav = _mark(holdings, ZERO, prices, day)
                if nav <= 0:
                    raise ValueError("Strategy cannot fund the required withdrawal")
                need = -cash
                for symbol in holdings:
                    price = _price(prices, symbol, day)
                    value = holdings[symbol] * price
                    sell = min(holdings[symbol], (need * (value / nav) / price) if nav else ZERO)
                    holdings[symbol] -= sell
                    cash += sell * price * (1 - Decimal(strategy.cost_bps) / 10000)
                if cash < Decimal("-1e-8"):
                    raise ValueError("Strategy cannot fund the required withdrawal")
                cash = max(cash, ZERO)

            month = (day.year, day.month)
            should_rebalance = (
                strategy.rebalance == "on_flow" and (day_flows or not navs)
                or strategy.rebalance == "monthly" and month != last_month
                or strategy.rebalance == "never" and (day_flows or not navs)
            )
            if should_rebalance:
                if strategy.rebalance == "never" and navs:
                    # Invest new cash only; leave existing holdings untouched.
                    target_cash_weights = weights
                    holdings, cash = _invest_cash(holdings, cash, prices, day, target_cash_weights,
                                                  strategy.cost_bps)
                else:
                    holdings, cash = _trade(holdings, cash, prices, day, weights, strategy.cost_bps)
            last_month = month
            if abs(cash) < Decimal("1e-10"):
                cash = ZERO
            nav = _mark(holdings, cash, prices, day)
            if prev_nav is not None and prev_nav > 0 and marked_before is not None:
                twr_pairs.append((prev_nav, marked_before))
            prev_nav = nav
            level = Decimal(1)
            if twr_pairs:
                start, finish = twr_pairs[-1]
                prior = Decimal(navs[-1]["index"]) if navs else Decimal(1)
                level = prior * (finish / start) if start > 0 else prior
            navs.append(dict(date=day.isoformat(), nav=number(nav), cash=number(cash),
                             contributions=number(contributed), index=number(level),
                             holdings={symbol: number(units) for symbol, units in holdings.items()}))
            peak_index.append(nav)

        terminal = _mark(holdings, cash, prices, days[-1])
        investor.append((days[-1], terminal))
        index = [Decimal(point["index"]) for point in navs] or [Decimal(1)]
        metrics = dict(
            terminal_value=number(terminal),
            net_contributions=number(contributed),
            xirr=None if (rate := xirr(investor)) is None else number(rate),
            twr=None if (growth := twr(twr_pairs)) is None else number(growth),
            max_drawdown=number(max_drawdown(index or [Decimal(1)])),
            nav_drawdown=number(max_drawdown(peak_index or [ZERO])),
        )
        return dict(metrics=metrics, series=navs, holdings={symbol: number(units)
                                                            for symbol, units in holdings.items()},
                    cash=number(cash), weights={symbol: number(weight)
                                                for symbol, weight in weights.items()})


def _invest_cash(holdings, cash, prices, day, weights, cost_bps):
    if cash <= 0:
        return holdings, cash
    fee = Decimal(cost_bps) / 10000
    budget = cash
    for symbol, weight in weights.items():
        price = _price(prices, symbol, day)
        spend = budget * weight
        units = spend / (price * (1 + fee))
        holdings[symbol] = holdings.get(symbol, ZERO) + units
        cash -= spend
    return holdings, max(cash, ZERO)


BROKERS = frozenset({"trading212", "ibkr"})
DEFAULT_COMPARE = (
    dict(name="100% VWRL", weights="VWRL:1"),
    dict(name="100% VUSA", weights="VUSA:1"),
    dict(name="60/40 VWRL/VUSA", weights="VWRL:0.6,VUSA:0.4"),
    dict(name="80/20 Global/Cash", weights="VWRL:0.8,CASH:0.2"),
)


def ledger_flows(db, *, include_bank_spending=False, include_bank_transfers=False, base=BASE):
    rows = cash_flows(db, base=base)
    selected = rows if include_bank_transfers or include_bank_spending else [
        row for row in rows if row["provider"] in BROKERS
    ] or rows
    return rows, extract_flows(selected, include_bank_spending=include_bank_spending)


def parse_strategy_list(raw):
    """Accept 2–4 named allocations from JSON, query text, or the default set."""
    if raw in (None, "", []):
        items = [dict(item) for item in DEFAULT_COMPARE]
    elif isinstance(raw, str):
        items = []
        for chunk in raw.split(";"):
            chunk = chunk.strip()
            if not chunk:
                continue
            if "|" in chunk:
                name, weights = chunk.split("|", 1)
            elif "=" in chunk and ":" in chunk.split("=", 1)[1]:
                name, weights = chunk.split("=", 1)
            else:
                name, weights = chunk, chunk
            items.append(dict(name=name.strip(), weights=weights.strip()))
    elif isinstance(raw, (list, tuple)):
        items = []
        for entry in raw:
            if isinstance(entry, str):
                items.append(dict(name=entry, weights=entry))
            elif isinstance(entry, dict):
                name = str(entry.get("name") or "").strip()
                weights = entry.get("weights")
                if weights is None:
                    raise ValueError("Each strategy needs weights")
                if isinstance(weights, dict):
                    weights = ",".join(f"{key}:{value}" for key, value in weights.items())
                items.append(dict(name=name or str(weights), weights=str(weights)))
            else:
                raise ValueError("Invalid strategy")
    else:
        raise ValueError("Invalid strategy list")
    if not 2 <= len(items) <= 4:
        raise ValueError("Compare 2 to 4 strategies")
    parsed = []
    seen = set()
    for item in items:
        name = item["name"] or item["weights"]
        if name in seen:
            raise ValueError("Strategy names must be unique")
        seen.add(name)
        parsed.append(dict(name=name, weights=parse_weights(item["weights"])))
    return parsed


def _with_drawdown(series):
    peak = None
    out = []
    for point in series:
        level = Decimal(point.get("index") or point["nav"])
        peak = level if peak is None or level > peak else peak
        drawdown = (level / peak - 1) if peak else Decimal(0)
        out.append(dict(point, drawdown=number(drawdown)))
    return out


def compare_strategies(db, prices, strategies=None, *, rebalance="on_flow", cost_bps=0,
                       as_of=None, include_bank_spending=False, include_bank_transfers=False,
                       base=BASE):
    """Replay the same cash-flow ledger against 2–4 named allocations."""
    specs = parse_strategy_list(strategies)
    rows, flows = ledger_flows(
        db, include_bank_spending=include_bank_spending,
        include_bank_transfers=include_bank_transfers, base=base,
    )
    needed = set()
    prepared = []
    for spec in specs:
        strategy = Strategy(weights=spec["weights"], rebalance=rebalance, cost_bps=cost_bps)
        weights = strategy.normalised()
        needed.update(weights)
        prepared.append((spec["name"], strategy, weights))
    missing = [symbol for symbol in needed if symbol not in prices]
    if missing:
        raise PriceError("Missing price series")
    chosen = {symbol: prices[symbol] for symbol in needed}
    books = []
    for name, strategy, weights in prepared:
        simulated = simulate(flows, chosen, strategy, as_of=as_of)
        metrics = dict(simulated["metrics"])
        terminal = Decimal(metrics["terminal_value"])
        contributed = Decimal(metrics["net_contributions"])
        metrics["net_profit"] = number(terminal - contributed)
        series = _with_drawdown(simulated["series"])
        books.append(dict(
            name=name,
            weights={symbol: number(weight) for symbol, weight in weights.items()},
            metrics=metrics,
            series=series,
            holdings=simulated["holdings"],
            cash=simulated["cash"],
        ))
    ranked_xirr = [book for book in books if book["metrics"]["xirr"] is not None]
    best_xirr = max(ranked_xirr, key=lambda book: Decimal(book["metrics"]["xirr"]))["name"] if ranked_xirr else None
    lowest_dd = max(books, key=lambda book: Decimal(book["metrics"]["max_drawdown"]))["name"]
    dates = [point["date"] for point in books[0]["series"]]
    overlay = []
    indexed = [{point["date"]: point for point in book["series"]} for book in books]
    for day in dates:
        overlay.append(dict(
            date=day,
            values={book["name"]: indexed[i][day]["nav"] for i, book in enumerate(books)
                    if day in indexed[i]},
        ))
    as_of_day = as_of or date.fromisoformat(books[0]["series"][-1]["date"])
    return dict(
        as_of=as_of_day.isoformat(),
        currency=base,
        strategies=books,
        ranking=dict(best_xirr=best_xirr, lowest_max_drawdown=lowest_dd),
        overlay=overlay,
        cash_flows=dict(monthly=breakdown(rows, grain="month"),
                        annual=breakdown(rows, grain="year"),
                        count=len(rows)),
    )


def run(db, prices, *, weights, benchmark="VWRL", rebalance="on_flow", cost_bps=0,
        as_of=None, include_bank_spending=False, include_bank_transfers=False, base=BASE):
    rows, flows = ledger_flows(
        db, include_bank_spending=include_bank_spending,
        include_bank_transfers=include_bank_transfers, base=base,
    )
    strategy = Strategy(weights=weights, rebalance=rebalance, cost_bps=cost_bps)
    bench = Strategy(weights={benchmark: Decimal(1)}, rebalance=rebalance, cost_bps=cost_bps)
    needed = set(strategy.normalised()) | {benchmark}
    missing = [symbol for symbol in needed if symbol not in prices]
    if missing:
        raise PriceError("Missing price series")
    chosen = {symbol: prices[symbol] for symbol in needed}
    left = simulate(flows, chosen, strategy, as_of=as_of)
    right = simulate(flows, chosen, bench, as_of=as_of)
    comparison = dict(
        strategy_terminal=left["metrics"]["terminal_value"],
        benchmark_terminal=right["metrics"]["terminal_value"],
        difference=number(Decimal(left["metrics"]["terminal_value"])
                          - Decimal(right["metrics"]["terminal_value"])),
        strategy_xirr=left["metrics"]["xirr"],
        benchmark_xirr=right["metrics"]["xirr"],
        strategy_twr=left["metrics"]["twr"],
        benchmark_twr=right["metrics"]["twr"],
    )
    series = []
    bench_by_day = {point["date"]: point for point in right["series"]}
    peak = None
    bench_peak = None
    for point in left["series"]:
        level = Decimal(point.get("index") or point["nav"])
        peak = level if peak is None or level > peak else peak
        drawdown = (level / peak - 1) if peak else Decimal(0)
        bench = bench_by_day.get(point["date"]) or {}
        bench_nav = Decimal(bench["nav"]) if bench.get("nav") is not None else None
        bench_level = Decimal(bench["index"]) if bench.get("index") is not None else bench_nav
        if bench_level is not None:
            bench_peak = bench_level if bench_peak is None or bench_level > bench_peak else bench_peak
        bench_dd = (bench_level / bench_peak - 1) if bench_level is not None and bench_peak else None
        series.append(dict(
            point,
            benchmark_nav=None if bench_nav is None else number(bench_nav),
            drawdown=number(drawdown),
            benchmark_drawdown=None if bench_dd is None else number(bench_dd),
        ))
    return BacktestResult(
        as_of=(as_of or date.fromisoformat(left["series"][-1]["date"])).isoformat(),
        currency=base, strategy=left, benchmark=right, comparison=comparison,
        cash_flows=dict(monthly=breakdown(rows, grain="month"),
                        annual=breakdown(rows, grain="year"),
                        count=len(rows)),
        series=series,
    )
