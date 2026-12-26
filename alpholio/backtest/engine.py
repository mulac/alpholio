"""Replay ledger cash flows against allocation strategies and price series."""

from dataclasses import dataclass, field
from datetime import date, datetime
from decimal import Decimal, localcontext
from zoneinfo import ZoneInfo

from alpholio.backtest.metrics import (
    DEFAULT_CPI,
    deflate_amount,
    max_drawdown,
    parse_cpi,
    real_xirr,
    twr,
    xirr,
)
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


FUNDING_TYPES = frozenset({"deposit", "withdrawal", "transfer", "spending"})


def funding_delta(item):
    """Signed GBP contribution for a funding cash flow. Other kinds contribute 0."""
    kind, amount = item["flow_type"], item["amount"]
    if kind == "deposit" or (kind == "transfer" and amount > 0):
        return abs(amount)
    if kind == "withdrawal" or kind == "spending" or (kind == "transfer" and amount < 0):
        return -abs(amount)
    return ZERO


def eligible_funding_flows(flows, *, as_of=None):
    selected = []
    for item in flows:
        if item["flow_type"] not in FUNDING_TYPES:
            continue
        if as_of is not None and item["day"] > as_of:
            continue
        selected.append(item)
    return selected


def funding_total(flows, *, as_of=None):
    return sum((funding_delta(item) for item in eligible_funding_flows(flows, as_of=as_of)), ZERO)


@dataclass
class BacktestResult:
    as_of: str
    currency: str
    strategy: dict
    benchmark: dict
    comparison: dict
    cash_flows: dict
    series: list = field(default_factory=list)
    real: bool = False
    cpi: str = "0.025"
    requested_as_of: str | None = None
    effective_as_of: str | None = None
    price_source: str | None = None
    warnings: list = field(default_factory=list)
    unapplied_after_price_end_gbp: str = "0"
    unapplied_flow_count: int = 0
    actual_portfolio: dict | None = None

    def as_dict(self):
        payload = dict(as_of=self.as_of, currency=self.currency, strategy=self.strategy,
                       benchmark=self.benchmark, comparison=self.comparison,
                       cash_flows=self.cash_flows, series=self.series,
                       real=self.real, cpi=self.cpi,
                       requested_as_of=self.requested_as_of or self.as_of,
                       effective_as_of=self.effective_as_of or self.as_of,
                       warnings=list(self.warnings),
                       unapplied_after_price_end_gbp=self.unapplied_after_price_end_gbp,
                       unapplied_flow_count=self.unapplied_flow_count)
        if self.price_source:
            payload["price_source"] = self.price_source
        if self.actual_portfolio is not None:
            payload["actual_portfolio"] = self.actual_portfolio
        return payload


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
        if row.get("excluded"):
            continue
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


def _flows_through(by_day, prev_day, day):
    """Cash flows with prev_day < flow.date <= day. prev_day None means -inf."""
    items = []
    for stamp, group in by_day.items():
        if stamp > day:
            continue
        if prev_day is not None and stamp <= prev_day:
            continue
        items.extend(group)
    items.sort(key=lambda item: (item["day"], item["flow_type"]))
    return items


def simulate(flows, prices, strategy: Strategy, *, as_of=None):
    weights = strategy.normalised()
    symbols = tuple(weights)
    missing = [symbol for symbol in symbols if symbol not in prices]
    if missing:
        raise PriceError("Missing price series")
    if not flows:
        raise ValueError("No funding history")
    requested = as_of
    eligible = [item for item in flows if requested is None or item["day"] <= requested]
    if not eligible:
        raise ValueError("No funding history")
    start = min(item["day"] for item in eligible)
    price_end = max(prices[symbols[0]]["closes"])
    end = min(requested, price_end) if requested is not None else max(
        max(item["day"] for item in eligible), price_end)
    days = calendar({symbol: prices[symbol] for symbol in symbols}, start, end)
    last_price_day = days[-1]
    total_return = all(prices[symbol]["kind"] in {"total_return", "cash"} for symbol in symbols)
    by_day = {}
    for item in eligible:
        by_day.setdefault(item["day"], []).append(item)

    holdings = {symbol: ZERO for symbol in symbols}
    cash = ZERO
    contributed = ZERO
    navs = []
    twr_pairs = []
    investor = []
    peak_index = []
    last_month = None
    applied_funding = ZERO

    with localcontext() as ctx:
        ctx.prec = 48
        prev_nav = None
        prev_day = None
        for day in days:
            marked_before = _mark(holdings, cash, prices, day) if prev_nav is not None else None
            # Apply every flow in (prev_price_date, price_date], including weekends,
            # holidays, and gaps between sparse quotes. Pre-start flows land on d_0.
            day_flows = _flows_through(by_day, prev_day, day)
            external = ZERO
            income = ZERO
            costs = ZERO
            for item in day_flows:
                kind, amount = item["flow_type"], item["amount"]
                delta = funding_delta(item)
                if delta:
                    applied_funding += delta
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
            prev_day = day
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
        unapplied = [item for item in eligible_funding_flows(eligible, as_of=requested)
                     if item["day"] > last_price_day]
        unapplied_gbp = sum((funding_delta(item) for item in unapplied), ZERO)
        total_eligible = funding_total(eligible, as_of=requested)
        warnings = []
        if unapplied:
            warnings.append(
                f"{len(unapplied)} funding cash flow(s) dated after the last price "
                f"{last_price_day.isoformat()} were not applied "
                f"({number(unapplied_gbp)} GBP)."
            )
        if applied_funding + unapplied_gbp != total_eligible:
            raise ValueError("Cash-flow accounting invariant failed")
        metrics = dict(
            terminal_value=number(terminal),
            net_contributions=number(contributed),
            xirr=None if (rate := xirr(investor)) is None else number(rate),
            twr=None if (growth := twr(twr_pairs)) is None else number(growth),
            max_drawdown=number(max_drawdown(index or [Decimal(1)])),
            nav_drawdown=number(max_drawdown(peak_index or [ZERO])),
            unapplied_after_price_end_gbp=number(unapplied_gbp),
            unapplied_flow_count=len(unapplied),
            total_eligible_funding_gbp=number(total_eligible),
        )
        return dict(metrics=metrics, series=navs, holdings={symbol: number(units)
                                                            for symbol, units in holdings.items()},
                    cash=number(cash), weights={symbol: number(weight)
                                                for symbol, weight in weights.items()},
                    investor=investor, warnings=warnings,
                    unapplied_after_price_end_gbp=number(unapplied_gbp),
                    unapplied_flow_count=len(unapplied),
                    effective_as_of=last_price_day.isoformat(),
                    requested_as_of=(requested or last_price_day).isoformat())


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


def _normalise_filter(provider=None, account=None):
    provider = (str(provider).strip().lower() if provider not in (None, "") else None)
    account = (str(account).strip() if account not in (None, "") else None)
    if provider in {"all", "combined"}:
        provider = None
    if account in {"all", "combined"}:
        account = None
    return provider, account


def ledger_flows(db, *, include_bank_spending=False, include_bank_transfers=False, base=BASE,
                 provider=None, account=None):
    provider, account = _normalise_filter(provider, account)
    rows = cash_flows(db, provider=provider, label=account, base=base)
    usable = [row for row in rows if not row.get("excluded")]
    selected = usable if include_bank_transfers or include_bank_spending else [
        row for row in usable if row["provider"] in BROKERS or row["provider"] == "manual"
    ]
    if not selected and not provider and not account:
        selected = usable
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


def apply_real_terms(series, metrics, investor, cpi):
    """Deflate a NAV curve and attach real-terms metrics beside the nominal ones."""
    cpi = parse_cpi(cpi)
    if not series:
        return series, dict(metrics, real_xirr=None, real_terminal_value=None, cpi=number(cpi))
    origin = date.fromisoformat(series[0]["date"])
    real_series = []
    real_index = []
    for point in series:
        day = date.fromisoformat(point["date"])
        item = dict(point)
        for key in ("nav", "benchmark_nav", "contributions", "cash"):
            if item.get(key) is not None:
                item["real_" + key] = number(deflate_amount(item[key], origin, day, cpi))
        if item.get("real_nav") is not None:
            real_index.append(Decimal(item["real_nav"]))
        real_series.append(item)
    real_metrics = dict(metrics)
    terminal_day = date.fromisoformat(series[-1]["date"])
    if metrics.get("terminal_value") is not None:
        real_metrics["real_terminal_value"] = number(
            deflate_amount(metrics["terminal_value"], origin, terminal_day, cpi)
        )
    rate = real_xirr(investor or [], cpi)
    real_metrics["real_xirr"] = None if rate is None else number(rate)
    real_metrics["cpi"] = number(cpi)
    if real_index:
        real_metrics["real_max_drawdown"] = number(max_drawdown(real_index))
    return real_series, real_metrics


def attach_real_book(book, cpi):
    series, metrics = apply_real_terms(
        book["series"], book["metrics"], book.get("investor") or [], cpi,
    )
    book = dict(book)
    book["series"] = series
    book["metrics"] = metrics
    book.pop("investor", None)
    return book


def _with_drawdown(series):
    peak = None
    out = []
    for point in series:
        level = Decimal(point.get("index") or point["nav"])
        peak = level if peak is None or level > peak else peak
        drawdown = (level / peak - 1) if peak else Decimal(0)
        out.append(dict(point, drawdown=number(drawdown)))
    return out


def snapshot_portfolio_value(db, *, brokers_only=True, provider=None, account=None):
    """Latest GBP snapshot totals. Broker accounts are the invested portfolio."""
    provider, account = _normalise_filter(provider, account)
    rows = db.execute("""
        SELECT a.provider, a.label, s.observed_at, s.currency, s.total, s.cash, s.investments
        FROM accounts a
        JOIN snapshots s ON s.account=a.id AND s.observed_at=(
            SELECT max(observed_at) FROM snapshots WHERE account=a.id)
        ORDER BY a.provider, a.label
    """).fetchall()
    total = ZERO
    cash = ZERO
    observed = None
    incomplete = False
    accounts = []
    for row_provider, label, observed_at, currency, value, cash_value, investments in rows:
        if provider and row_provider != provider:
            continue
        if account and label != account:
            continue
        if brokers_only and row_provider not in BROKERS:
            continue
        if currency and currency != "GBP":
            incomplete = True
            continue
        if value in (None, ""):
            incomplete = True
            continue
        total += Decimal(value)
        cash += Decimal(cash_value or 0)
        observed = observed_at if observed is None or observed_at > observed else observed
        accounts.append(dict(provider=row_provider, label=label, total=value, cash=cash_value,
                             investments=investments, observed_at=observed_at, currency=currency))
    return dict(value=total, cash=cash, observed_at=observed, incomplete=incomplete,
                accounts=accounts)


def actual_portfolio_book(db, flows, *, as_of=None, provider=None, account=None):
    """Actual money-weighted result from live snapshots and the same funding flows."""
    snap = snapshot_portfolio_value(db, provider=provider, account=account)
    eligible = [item for item in flows if as_of is None or item["day"] <= as_of]
    investor = []
    contributed = ZERO
    for item in eligible:
        delta = funding_delta(item)
        if not delta:
            continue
        contributed += delta
        investor.append((item["day"], -delta))
    terminal = snap["value"]
    terminal_day = as_of
    if snap["observed_at"]:
        observed_day = _day(snap["observed_at"])
        terminal_day = observed_day if terminal_day is None else min(terminal_day, observed_day)
        if as_of is None:
            terminal_day = observed_day
    if terminal_day is None:
        terminal_day = max((item["day"] for item in eligible), default=date.today())
    if terminal > 0:
        investor.append((terminal_day, terminal))
    rate = xirr(investor) if investor else None
    metrics = dict(
        terminal_value=number(terminal),
        net_contributions=number(contributed),
        net_profit=number(terminal - contributed),
        xirr=None if rate is None else number(rate),
        twr=None,
        max_drawdown=None,
        cash=number(snap["cash"]),
        incomplete=snap["incomplete"] or not snap["accounts"],
        observed_at=snap["observed_at"],
    )
    return dict(
        name="Actual portfolio",
        weights={},
        metrics=metrics,
        series=[],
        holdings={},
        cash=number(snap["cash"]),
        accounts=snap["accounts"],
    )


def _as_of_fields(requested, effective):
    requested_text = requested.isoformat() if requested is not None else effective
    warnings = []
    if requested is not None and effective < requested.isoformat():
        warnings.append(
            f"Price series ends on {effective}; requested as-of {requested.isoformat()} "
            "uses the last available close."
        )
    return requested_text, effective, warnings


def compare_strategies(db, prices, strategies=None, *, rebalance="on_flow", cost_bps=0,
                       as_of=None, include_bank_spending=False, include_bank_transfers=False,
                       base=BASE, real=False, cpi=DEFAULT_CPI, price_source=None,
                       provider=None, account=None):
    """Replay the same cash-flow ledger against 2–4 named allocations."""
    specs = parse_strategy_list(strategies)
    provider, account = _normalise_filter(provider, account)
    rows, flows = ledger_flows(
        db, include_bank_spending=include_bank_spending,
        include_bank_transfers=include_bank_transfers, base=base,
        provider=provider, account=account,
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
    first_sim = None
    for name, strategy, weights in prepared:
        simulated = simulate(flows, chosen, strategy, as_of=as_of)
        if first_sim is None:
            first_sim = simulated
        metrics = dict(simulated["metrics"])
        terminal = Decimal(metrics["terminal_value"])
        contributed = Decimal(metrics["net_contributions"])
        metrics["net_profit"] = number(terminal - contributed)
        series = _with_drawdown(simulated["series"])
        book = dict(
            name=name,
            weights={symbol: number(weight) for symbol, weight in weights.items()},
            metrics=metrics,
            series=series,
            holdings=simulated["holdings"],
            cash=simulated["cash"],
            investor=simulated.get("investor") or [],
        )
        books.append(attach_real_book(book, cpi))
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
            real_values={book["name"]: indexed[i][day].get("real_nav") for i, book in enumerate(books)
                         if day in indexed[i]},
        ))
    effective = books[0]["series"][-1]["date"]
    requested_text, effective, as_of_warnings = _as_of_fields(as_of, effective)
    ranked_real = [book for book in books if book["metrics"].get("real_xirr") is not None]
    best_real = (max(ranked_real, key=lambda book: Decimal(book["metrics"]["real_xirr"]))["name"]
                 if ranked_real else None)
    warnings = list(as_of_warnings)
    warnings.extend((first_sim or {}).get("warnings") or [])
    if price_source == "fixture":
        warnings.append("Using last-resort fixture prices. Refresh market data for live daily closes.")
    actual = actual_portfolio_book(db, flows, as_of=as_of, provider=provider, account=account)
    payload = dict(
        as_of=effective,
        requested_as_of=requested_text,
        effective_as_of=effective,
        currency=base,
        real=bool(real),
        cpi=number(parse_cpi(cpi)),
        provider=provider,
        account=account,
        strategies=books,
        actual_portfolio=actual,
        ranking=dict(best_xirr=best_xirr, lowest_max_drawdown=lowest_dd, best_real_xirr=best_real),
        overlay=overlay,
        cash_flows=dict(monthly=breakdown(rows, grain="month"),
                        annual=breakdown(rows, grain="year"),
                        count=len(rows)),
        warnings=warnings,
        unapplied_after_price_end_gbp=first_sim.get("unapplied_after_price_end_gbp") or "0",
        unapplied_flow_count=first_sim.get("unapplied_flow_count") or 0,
    )
    if price_source:
        payload["price_source"] = price_source
    return payload


def run(db, prices, *, weights, benchmark="VWRL", rebalance="on_flow", cost_bps=0,
        as_of=None, include_bank_spending=False, include_bank_transfers=False, base=BASE,
        real=False, cpi=DEFAULT_CPI, price_source=None, provider=None, account=None):
    provider, account = _normalise_filter(provider, account)
    rows, flows = ledger_flows(
        db, include_bank_spending=include_bank_spending,
        include_bank_transfers=include_bank_transfers, base=base,
        provider=provider, account=account,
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
    cpi = parse_cpi(cpi)
    left_series, left_metrics = apply_real_terms(series, left["metrics"], left.get("investor") or [], cpi)
    _bench_series, right_metrics = apply_real_terms(
        right["series"], right["metrics"], right.get("investor") or [], cpi,
    )
    # Keep benchmark real NAV on the combined series used by the dashboard.
    origin = date.fromisoformat(series[0]["date"]) if series else None
    if origin is not None:
        for point in left_series:
            day = date.fromisoformat(point["date"])
            if point.get("benchmark_nav") is not None:
                point["real_benchmark_nav"] = number(
                    deflate_amount(point["benchmark_nav"], origin, day, cpi)
                )
    left = dict(left, metrics=left_metrics, series=left_series)
    right = dict(right, metrics=right_metrics)
    left.pop("investor", None)
    right.pop("investor", None)
    comparison = dict(
        comparison,
        strategy_real_xirr=left_metrics.get("real_xirr"),
        benchmark_real_xirr=right_metrics.get("real_xirr"),
        strategy_real_terminal=left_metrics.get("real_terminal_value"),
        benchmark_real_terminal=right_metrics.get("real_terminal_value"),
    )
    effective = left["series"][-1]["date"]
    requested_text, effective, as_of_warnings = _as_of_fields(as_of, effective)
    warnings = list(as_of_warnings)
    warnings.extend(left.get("warnings") or [])
    if price_source == "fixture":
        warnings.append("Using last-resort fixture prices. Refresh market data for live daily closes.")
    actual = actual_portfolio_book(db, flows, as_of=as_of, provider=provider, account=account)
    comparison = dict(
        comparison,
        actual_terminal=actual["metrics"]["terminal_value"],
        actual_xirr=actual["metrics"]["xirr"],
        actual_net_profit=actual["metrics"]["net_profit"],
    )
    result = BacktestResult(
        as_of=effective,
        currency=base, strategy=left, benchmark=right, comparison=comparison,
        cash_flows=dict(monthly=breakdown(rows, grain="month"),
                        annual=breakdown(rows, grain="year"),
                        count=len(rows)),
        series=left_series, real=bool(real), cpi=number(cpi),
        requested_as_of=requested_text, effective_as_of=effective,
        price_source=price_source, warnings=warnings,
        unapplied_after_price_end_gbp=left.get("unapplied_after_price_end_gbp") or "0",
        unapplied_flow_count=left.get("unapplied_flow_count") or 0,
        actual_portfolio=actual,
    )
    return result
