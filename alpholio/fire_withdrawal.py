"""UK retirement, safe withdrawal rate, Guyton-Klinger and wrapper sequencing engine.

Standalone, pure standard library, strict :class:`decimal.Decimal` arithmetic.
``float`` inputs raise :class:`TypeError`; other invalid inputs raise
:class:`WithdrawalInputError` (a ``ValueError``). Results are frozen dataclasses
whose ``to_dict()`` serialises every ``Decimal`` as a string.

All money is in real (inflation-adjusted) GBP and all returns are real annual
returns expressed in percent (``Decimal("5")`` means 5%).

Model conventions
-----------------
* Each simulated year starts at ``age = retire_age + year_index``. At the start
  of the year the spending decision is made and money is withdrawn; the year's
  real return is then applied to whatever remains in every wrapper.
* Wrapper sequencing. Before ``pension_access_age`` the SIPP is locked and
  spending is drawn from the GIA, then the ISA. If the GIA and ISA cannot meet
  the net spending need, the year records a bridge shortfall.
* Pension commencement lump sum (PCLS). At the start of the first year at or
  after ``pension_access_age`` the pension is crystallised once: tax-free cash
  of 25% of the SIPP, capped by the lump sum allowance
  (``UK_LUMP_SUM_ALLOWANCE_GBP``), moves into a tax-free drawdown pot that
  stays invested and grows with the portfolio. From then on spending is drawn
  from the tax-free pot first, then the GIA, then the ISA, then the taxable SIPP.
* Tax. GIA withdrawals are grossed up at ``gia_effective_tax_rate_pct`` and
  taxable SIPP withdrawals at ``sipp_effective_tax_rate_pct``: to deliver a net
  amount ``n`` the wrapper loses ``n / (1 - t)``. ISA and PCLS withdrawals are
  tax free. The effective GIA rate is a caller-supplied blended rate standing
  in for capital gains tax.
* State pension. From ``state_pension_age`` the State Pension
  (``state_pension_real_gbp``) offsets the required portfolio withdrawal. Any
  excess over spending is ignored rather than saved.
* Strategies.
  - ``fixed_real``: spend ``annual_real_spend_gbp`` every year.
  - ``percent_of_portfolio``: spend the initial withdrawal rate
    (``annual_real_spend_gbp / initial_total``) times the portfolio at the
    start of each year.
  - ``guyton_klinger``: start at ``annual_real_spend_gbp``. From the second
    year the previous real spending carries forward (the inflation rule is a
    no-op in real terms). Down-year freeze: if the previous year's return was
    negative and the carried spending divided by the current portfolio exceeds
    the initial withdrawal rate, the inflation uplift is skipped; in real terms
    this reduces real spending by ``gk_inflation_pct`` (default 0, which makes
    the freeze a recorded no-op). Capital preservation: if the withdrawal rate
    exceeds ``initial_rate * gk_upper_guardrail_ratio`` spending is cut by
    ``gk_adjustment_pct``. Prosperity: if it is below
    ``initial_rate * gk_lower_guardrail_ratio`` spending is raised by
    ``gk_adjustment_pct``.
* Survival means every year's spending need was fully met.

Illustrations only; not financial or tax advice.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, fields, is_dataclass
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation, localcontext
from typing import Literal, cast

ZERO = Decimal(0)
ONE = Decimal(1)
HUNDRED = Decimal(100)
PENNY = Decimal("0.01")

UK_FULL_NEW_STATE_PENSION_ANNUAL_GBP = Decimal("11973.00")  # 2025/26: 230.25/wk x 52
UK_LUMP_SUM_ALLOWANCE_GBP = Decimal(268275)
DEFAULT_NMPA_AGE = 57  # normal minimum pension age from 6 April 2028
DEFAULT_STATE_PENSION_AGE = 67
PCLS_FRACTION = Decimal("0.25")

Strategy = Literal["fixed_real", "percent_of_portfolio", "guyton_klinger"]
STRATEGIES: tuple[str, ...] = ("fixed_real", "percent_of_portfolio", "guyton_klinger")

_PRECISION = 50
_MAX_AGE = 130
_MAX_HORIZON = 120


class WithdrawalInputError(ValueError):
    """Raised when an input cannot be interpreted safely."""


# ---------------------------------------------------------------------------
# Input helpers and serialisation
# ---------------------------------------------------------------------------


def _decimal(value: object, name: str) -> Decimal:
    if isinstance(value, float):
        raise TypeError(f"{name} must not be a float; pass Decimal, int or str")
    if isinstance(value, bool) or value is None:
        raise WithdrawalInputError(f"{name} must be a decimal number")
    if isinstance(value, Decimal):
        result = value
    elif isinstance(value, (int, str)):
        try:
            result = Decimal(value)
        except InvalidOperation as exc:
            raise WithdrawalInputError(
                f"{name} is not a valid decimal: {value!r}"
            ) from exc
    else:
        raise WithdrawalInputError(f"{name} must be a decimal number")
    if not result.is_finite():
        raise WithdrawalInputError(f"{name} must be finite")
    return result


def _money(value: object, name: str, *, allow_zero: bool = True) -> Decimal:
    result = _decimal(value, name)
    if result < ZERO or (result == ZERO and not allow_zero):
        kind = "non-negative" if allow_zero else "positive"
        raise WithdrawalInputError(f"{name} must be {kind}")
    return result


def _pct(value: object, name: str, *, minimum: Decimal, maximum: Decimal) -> Decimal:
    result = _decimal(value, name)
    if result < minimum or result > maximum:
        raise WithdrawalInputError(f"{name} must be between {minimum} and {maximum}")
    return result


def _return_pct(value: object, name: str) -> Decimal:
    return _pct(value, name, minimum=Decimal(-100), maximum=Decimal(1000))


def _tax_pct(value: object, name: str) -> Decimal:
    result = _decimal(value, name)
    if result < ZERO or result >= HUNDRED:
        raise WithdrawalInputError(f"{name} must be at least 0 and below 100")
    return result


def _int(value: object, name: str, *, minimum: int, maximum: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise WithdrawalInputError(f"{name} must be an integer")
    if value < minimum or value > maximum:
        raise WithdrawalInputError(f"{name} must be between {minimum} and {maximum}")
    return value


def _strategy(value: object) -> str:
    if not isinstance(value, str) or value not in STRATEGIES:
        raise WithdrawalInputError(f"strategy must be one of {', '.join(STRATEGIES)}")
    return value


def _returns(values: object, name: str) -> tuple[Decimal, ...]:
    if isinstance(values, (str, bytes)) or not isinstance(values, Sequence):
        raise WithdrawalInputError(f"{name} must be a sequence of percentages")
    seq = cast(Sequence[object], values)
    return tuple(_return_pct(v, f"{name}[{i}]") for i, v in enumerate(seq))


def _rate(pct: Decimal) -> Decimal:
    return pct / HUNDRED


def _jsonable(value: object) -> object:
    if isinstance(value, Decimal):
        return str(value)
    if is_dataclass(value) and not isinstance(value, type):
        return {f.name: _jsonable(getattr(value, f.name)) for f in fields(value)}
    if isinstance(value, Mapping):
        mapping = cast(Mapping[object, object], value)
        return {str(k): _jsonable(v) for k, v in mapping.items()}
    if isinstance(value, (list, tuple)):
        items = cast("list[object] | tuple[object, ...]", value)
        return [_jsonable(v) for v in items]
    return value


class _Result:
    def to_dict(self) -> dict[str, object]:
        return cast(dict[str, object], _jsonable(self))


# ---------------------------------------------------------------------------
# Results
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class BridgeRequirement(_Result):
    """ISA/GIA capital needed to fund the years before pension access."""

    retire_age: int
    pension_access_age: int
    bridge_years: int
    annual_real_spend_gbp: Decimal
    other_real_income_gbp: Decimal
    net_annual_bridge_spend_gbp: Decimal
    expected_real_return_pct: Decimal
    bridge_required_gbp: Decimal
    undiscounted_bridge_gbp: Decimal


@dataclass(frozen=True)
class WithdrawalYear(_Result):
    """One simulated retirement year, all figures real GBP."""

    year_index: int
    age: int
    real_return_pct: Decimal
    start_total_real_gbp: Decimal
    pcls_crystallised_real_gbp: Decimal
    desired_spend_real_gbp: Decimal
    state_pension_real_gbp: Decimal
    net_need_real_gbp: Decimal
    from_tax_free_pot_real_gbp: Decimal
    from_gia_gross_real_gbp: Decimal
    from_isa_real_gbp: Decimal
    from_sipp_gross_real_gbp: Decimal
    tax_paid_real_gbp: Decimal
    delivered_spend_real_gbp: Decimal
    shortfall_real_gbp: Decimal
    bridge_shortfall: bool
    withdrawal_rate_pct: Decimal | None
    guyton_klinger_action: str | None
    end_isa_real_gbp: Decimal
    end_gia_real_gbp: Decimal
    end_tax_free_pot_real_gbp: Decimal
    end_sipp_real_gbp: Decimal
    end_total_real_gbp: Decimal


@dataclass(frozen=True)
class WithdrawalSimulationResult(_Result):
    """Outcome of a year-by-year wrapper drawdown simulation."""

    strategy: str
    retire_age: int
    horizon_years: int
    pension_access_age: int
    state_pension_age: int
    initial_total_real_gbp: Decimal
    initial_withdrawal_rate_pct: Decimal
    pcls_total_real_gbp: Decimal
    survived: bool
    depletion_age: int | None
    bridge_shortfall: bool
    ending_total_real_gbp: Decimal
    min_portfolio_real_gbp: Decimal
    total_real_withdrawals_gbp: Decimal
    total_tax_paid_real_gbp: Decimal
    total_state_pension_real_gbp: Decimal
    min_annual_spend_real_gbp: Decimal
    max_annual_spend_real_gbp: Decimal
    years: tuple[WithdrawalYear, ...]


@dataclass(frozen=True)
class SequenceWindow(_Result):
    """One rolling historical window."""

    start_index: int
    survived: bool
    depletion_age: int | None
    ending_total_real_gbp: Decimal


@dataclass(frozen=True)
class SequenceStressResult(_Result):
    """Rolling-window historical sequence-of-returns stress test."""

    strategy: str
    horizon_years: int
    initial_portfolio_gbp: Decimal
    annual_real_spend_gbp: Decimal
    initial_withdrawal_rate_pct: Decimal
    window_count: int
    success_count: int
    success_rate_pct: Decimal
    worst_ending_real_gbp: Decimal
    median_ending_real_gbp: Decimal
    worst_start_index: int
    max_safe_withdrawal_rate_pct: Decimal
    windows: tuple[SequenceWindow, ...]


@dataclass(frozen=True)
class CoastFireResult(_Result):
    """Coast FIRE assessment in real terms."""

    current_age: int
    target_retire_age: int
    years_to_retirement: int
    swr_pct: Decimal
    expected_real_return_pct: Decimal
    target_annual_real_spend_gbp: Decimal
    state_pension_real_gbp: Decimal
    target_corpus_gbp: Decimal
    coast_number_today_gbp: Decimal
    current_invested_gbp: Decimal
    already_coast_fire: bool
    gap_to_coast_gbp: Decimal
    projected_corpus_at_retirement_no_new_savings_gbp: Decimal


# ---------------------------------------------------------------------------
# 1. Pre-pension bridge
# ---------------------------------------------------------------------------


def size_pre_pension_bridge(
    retire_age: int,
    pension_access_age: int,
    annual_real_spend_gbp: Decimal,
    expected_real_return_pct: Decimal,
    other_real_income_gbp: Decimal = Decimal(0),
) -> BridgeRequirement:
    """Present value of the ISA/GIA bridge covering retirement until pension access.

    Spending is assumed at the start of each bridge year (annuity due):
    ``PV = net * (1 - (1 + r) ** -n) / r * (1 + r)``, or ``net * n`` when
    ``r == 0``. ``bridge_years`` is zero when retirement is at or after pension
    access.
    """
    retire = _int(retire_age, "retire_age", minimum=0, maximum=_MAX_AGE)
    access = _int(pension_access_age, "pension_access_age", minimum=0, maximum=_MAX_AGE)
    spend = _money(annual_real_spend_gbp, "annual_real_spend_gbp")
    other = _money(other_real_income_gbp, "other_real_income_gbp")
    ret = _return_pct(expected_real_return_pct, "expected_real_return_pct")
    if ret <= Decimal(-100):
        raise WithdrawalInputError("expected_real_return_pct must be greater than -100")
    with localcontext() as ctx:
        ctx.prec = _PRECISION
        years = max(0, access - retire)
        net = max(ZERO, spend - other)
        r = _rate(ret)
        undiscounted = net * years
        if years == 0 or net == ZERO:
            pv = ZERO
        elif r == ZERO:
            pv = undiscounted
        else:
            growth = ONE + r
            pv = net * (ONE - growth ** (-years)) / r * growth
        return BridgeRequirement(
            retire_age=retire,
            pension_access_age=access,
            bridge_years=years,
            annual_real_spend_gbp=spend,
            other_real_income_gbp=other,
            net_annual_bridge_spend_gbp=net,
            expected_real_return_pct=ret,
            bridge_required_gbp=+pv,
            undiscounted_bridge_gbp=undiscounted,
        )


# ---------------------------------------------------------------------------
# 2. Wrapper drawdown simulation
# ---------------------------------------------------------------------------


@dataclass
class _Pots:
    isa: Decimal
    gia: Decimal
    tax_free: Decimal
    sipp: Decimal
    crystallised: bool = False

    def total(self) -> Decimal:
        return self.isa + self.gia + self.tax_free + self.sipp


def _take_taxed(
    balance: Decimal, need: Decimal, tax: Decimal
) -> tuple[Decimal, Decimal, Decimal]:
    """Withdraw from a taxed wrapper to meet ``need`` net.

    Returns (new_balance, gross_withdrawn, net_delivered).
    """
    if need <= ZERO or balance <= ZERO:
        return balance, ZERO, ZERO
    gross_needed = need / (ONE - tax)
    if gross_needed <= balance:
        return balance - gross_needed, gross_needed, need
    return ZERO, balance, balance * (ONE - tax)


def _take_free(balance: Decimal, need: Decimal) -> tuple[Decimal, Decimal]:
    taken = min(balance, need) if need > ZERO else ZERO
    return balance - taken, taken


def simulate_withdrawal_plan(
    initial_isa_gbp: Decimal,
    initial_gia_gbp: Decimal,
    initial_sipp_gbp: Decimal,
    retire_age: int,
    horizon_years: int,
    annual_real_spend_gbp: Decimal,
    annual_real_returns_pct: Sequence[Decimal],
    strategy: Strategy = "fixed_real",
    pension_access_age: int = DEFAULT_NMPA_AGE,
    state_pension_age: int = DEFAULT_STATE_PENSION_AGE,
    state_pension_real_gbp: Decimal = UK_FULL_NEW_STATE_PENSION_ANNUAL_GBP,
    sipp_effective_tax_rate_pct: Decimal = Decimal(20),
    gia_effective_tax_rate_pct: Decimal = Decimal(10),
    gk_upper_guardrail_ratio: Decimal = Decimal("1.20"),
    gk_lower_guardrail_ratio: Decimal = Decimal("0.80"),
    gk_adjustment_pct: Decimal = Decimal(10),
    *,
    gk_inflation_pct: Decimal = Decimal(0),
    lump_sum_allowance_gbp: Decimal = UK_LUMP_SUM_ALLOWANCE_GBP,
) -> WithdrawalSimulationResult:
    """Simulate year-by-year real-terms UK wrapper drawdown.

    See the module docstring for sequencing, tax, State Pension and strategy
    conventions. ``annual_real_returns_pct`` must contain at least
    ``horizon_years`` values; extra values are ignored.
    ``total_real_withdrawals_gbp`` is the net spending funded by the portfolio
    (excluding tax paid and excluding State Pension income).
    """
    isa0 = _money(initial_isa_gbp, "initial_isa_gbp")
    gia0 = _money(initial_gia_gbp, "initial_gia_gbp")
    sipp0 = _money(initial_sipp_gbp, "initial_sipp_gbp")
    retire = _int(retire_age, "retire_age", minimum=0, maximum=_MAX_AGE)
    horizon = _int(horizon_years, "horizon_years", minimum=1, maximum=_MAX_HORIZON)
    spend0 = _money(annual_real_spend_gbp, "annual_real_spend_gbp")
    returns = _returns(annual_real_returns_pct, "annual_real_returns_pct")
    strat = _strategy(strategy)
    access = _int(pension_access_age, "pension_access_age", minimum=0, maximum=_MAX_AGE)
    spa = _int(state_pension_age, "state_pension_age", minimum=0, maximum=_MAX_AGE)
    state_pension = _money(state_pension_real_gbp, "state_pension_real_gbp")
    sipp_tax = _rate(
        _tax_pct(sipp_effective_tax_rate_pct, "sipp_effective_tax_rate_pct")
    )
    gia_tax = _rate(_tax_pct(gia_effective_tax_rate_pct, "gia_effective_tax_rate_pct"))
    upper = _decimal(gk_upper_guardrail_ratio, "gk_upper_guardrail_ratio")
    lower = _decimal(gk_lower_guardrail_ratio, "gk_lower_guardrail_ratio")
    if lower <= ZERO or upper <= lower:
        raise WithdrawalInputError(
            "guardrail ratios must satisfy 0 < gk_lower_guardrail_ratio"
            " < gk_upper_guardrail_ratio"
        )
    adjust = _rate(
        _pct(gk_adjustment_pct, "gk_adjustment_pct", minimum=ZERO, maximum=HUNDRED)
    )
    inflation = _rate(
        _pct(gk_inflation_pct, "gk_inflation_pct", minimum=ZERO, maximum=Decimal(1000))
    )
    lsa = _money(lump_sum_allowance_gbp, "lump_sum_allowance_gbp")
    if len(returns) < horizon:
        raise WithdrawalInputError(
            "annual_real_returns_pct must contain at least horizon_years values"
        )

    with localcontext() as ctx:
        ctx.prec = _PRECISION
        pots = _Pots(isa=isa0, gia=gia0, tax_free=ZERO, sipp=sipp0)
        initial_total = pots.total()
        if initial_total > ZERO:
            initial_rate = spend0 / initial_total
        else:
            # Nothing invested: the initial rate is undefined, so guardrails are
            # measured against zero and only income such as the State Pension
            # can fund spending.
            initial_rate = ZERO

        years: list[WithdrawalYear] = []
        previous_spend = spend0
        previous_return: Decimal | None = None
        depletion_age: int | None = None
        bridge_shortfall_any = False
        pcls_total = ZERO
        total_withdrawn = ZERO
        total_tax = ZERO
        total_state = ZERO
        min_portfolio: Decimal | None = None
        spends: list[Decimal] = []

        for i in range(horizon):
            age = retire + i
            ret_pct = returns[i]
            pcls = ZERO
            if not pots.crystallised and age >= access:
                pcls = min(pots.sipp * PCLS_FRACTION, lsa)
                pots.sipp -= pcls
                pots.tax_free += pcls
                pots.crystallised = True
                pcls_total += pcls
            start_total = pots.total()

            action: str | None = None
            if strat == "fixed_real":
                desired = spend0
            elif strat == "percent_of_portfolio":
                desired = initial_rate * start_total
            elif i == 0:
                desired = spend0
                action = "initial"
            else:
                desired = previous_spend
                actions: list[str] = []
                if (
                    previous_return is not None
                    and previous_return < ZERO
                    and start_total > ZERO
                    and desired / start_total > initial_rate
                ):
                    desired = desired / (ONE + inflation)
                    actions.append("down_year_freeze")
                if start_total > ZERO:
                    rate = desired / start_total
                    if rate > initial_rate * upper:
                        desired = desired * (ONE - adjust)
                        actions.append("capital_preservation")
                    elif rate < initial_rate * lower:
                        desired = desired * (ONE + adjust)
                        actions.append("prosperity")
                action = "+".join(actions) if actions else "maintain"

            sp = state_pension if age >= spa else ZERO
            sp_used = min(sp, desired)
            need = desired - sp_used
            remaining = need
            tax_paid = ZERO

            pots.tax_free, from_tf = _take_free(pots.tax_free, remaining)
            remaining -= from_tf
            pots.gia, gross_gia, got = _take_taxed(pots.gia, remaining, gia_tax)
            tax_paid += gross_gia - got
            remaining -= got
            pots.isa, from_isa = _take_free(pots.isa, remaining)
            remaining -= from_isa
            gross_sipp = ZERO
            if pots.crystallised:
                pots.sipp, gross_sipp, got = _take_taxed(pots.sipp, remaining, sipp_tax)
                tax_paid += gross_sipp - got
                remaining -= got

            shortfall = max(ZERO, remaining)
            bridge_shortfall = shortfall > ZERO and age < access
            bridge_shortfall_any = bridge_shortfall_any or bridge_shortfall
            delivered_portfolio = need - shortfall
            delivered = delivered_portfolio + sp_used
            if shortfall > ZERO and depletion_age is None:
                depletion_age = age

            growth = ONE + _rate(ret_pct)
            pots.isa *= growth
            pots.gia *= growth
            pots.tax_free *= growth
            pots.sipp *= growth
            end_total = pots.total()

            wr = (desired / start_total * HUNDRED) if start_total > ZERO else None
            years.append(
                WithdrawalYear(
                    year_index=i,
                    age=age,
                    real_return_pct=ret_pct,
                    start_total_real_gbp=start_total,
                    pcls_crystallised_real_gbp=pcls,
                    desired_spend_real_gbp=desired,
                    state_pension_real_gbp=sp_used,
                    net_need_real_gbp=need,
                    from_tax_free_pot_real_gbp=from_tf,
                    from_gia_gross_real_gbp=gross_gia,
                    from_isa_real_gbp=from_isa,
                    from_sipp_gross_real_gbp=gross_sipp,
                    tax_paid_real_gbp=tax_paid,
                    delivered_spend_real_gbp=delivered,
                    shortfall_real_gbp=shortfall,
                    bridge_shortfall=bridge_shortfall,
                    withdrawal_rate_pct=wr,
                    guyton_klinger_action=action,
                    end_isa_real_gbp=pots.isa,
                    end_gia_real_gbp=pots.gia,
                    end_tax_free_pot_real_gbp=pots.tax_free,
                    end_sipp_real_gbp=pots.sipp,
                    end_total_real_gbp=end_total,
                )
            )
            total_withdrawn += delivered_portfolio
            total_tax += tax_paid
            total_state += sp_used
            spends.append(delivered)
            for value in (start_total, end_total):
                if min_portfolio is None or value < min_portfolio:
                    min_portfolio = value
            previous_spend = desired
            previous_return = ret_pct

        return WithdrawalSimulationResult(
            strategy=strat,
            retire_age=retire,
            horizon_years=horizon,
            pension_access_age=access,
            state_pension_age=spa,
            initial_total_real_gbp=initial_total,
            initial_withdrawal_rate_pct=initial_rate * HUNDRED,
            pcls_total_real_gbp=pcls_total,
            survived=depletion_age is None,
            depletion_age=depletion_age,
            bridge_shortfall=bridge_shortfall_any,
            ending_total_real_gbp=pots.total(),
            min_portfolio_real_gbp=min_portfolio if min_portfolio is not None else ZERO,
            total_real_withdrawals_gbp=total_withdrawn,
            total_tax_paid_real_gbp=total_tax,
            total_state_pension_real_gbp=total_state,
            min_annual_spend_real_gbp=min(spends),
            max_annual_spend_real_gbp=max(spends),
            years=tuple(years),
        )


# ---------------------------------------------------------------------------
# 3. Historical sequence stress test and SWR
# ---------------------------------------------------------------------------


def _median(values: Sequence[Decimal]) -> Decimal:
    ordered = sorted(values)
    n = len(ordered)
    mid = n // 2
    if n % 2 == 1:
        return ordered[mid]
    return (ordered[mid - 1] + ordered[mid]) / 2


def stress_test_historical_sequences(
    initial_portfolio_gbp: Decimal,
    annual_real_spend_gbp: Decimal,
    horizon_years: int,
    historical_real_returns_pct: Sequence[Decimal],
    strategy: Strategy = "fixed_real",
    *,
    initial_isa_gbp: Decimal | None = None,
    initial_gia_gbp: Decimal | None = None,
    initial_sipp_gbp: Decimal | None = None,
    retire_age: int = 60,
    pension_access_age: int = DEFAULT_NMPA_AGE,
    state_pension_age: int = DEFAULT_STATE_PENSION_AGE,
    state_pension_real_gbp: Decimal = UK_FULL_NEW_STATE_PENSION_ANNUAL_GBP,
    sipp_effective_tax_rate_pct: Decimal = Decimal(20),
    gia_effective_tax_rate_pct: Decimal = Decimal(10),
    gk_upper_guardrail_ratio: Decimal = Decimal("1.20"),
    gk_lower_guardrail_ratio: Decimal = Decimal("0.80"),
    gk_adjustment_pct: Decimal = Decimal(10),
    gk_inflation_pct: Decimal = Decimal(0),
    lump_sum_allowance_gbp: Decimal = UK_LUMP_SUM_ALLOWANCE_GBP,
) -> SequenceStressResult:
    """Run rolling historical windows and binary-search the 100%-survival SWR.

    Unless wrapper balances are given, the whole ``initial_portfolio_gbp`` is
    held in the ISA. If any wrapper balance is given, the unspecified wrappers
    are zero and their sum must equal ``initial_portfolio_gbp``.

    ``max_safe_withdrawal_rate_pct`` is the largest withdrawal rate, as a
    percentage of the initial portfolio to two decimal places (rounded down),
    at which every window survives.
    """
    total = _money(initial_portfolio_gbp, "initial_portfolio_gbp", allow_zero=False)
    spend = _money(annual_real_spend_gbp, "annual_real_spend_gbp")
    horizon = _int(horizon_years, "horizon_years", minimum=1, maximum=_MAX_HORIZON)
    history = _returns(historical_real_returns_pct, "historical_real_returns_pct")
    strat = cast(Strategy, _strategy(strategy))
    if len(history) < horizon:
        raise WithdrawalInputError(
            "historical_real_returns_pct must contain at least horizon_years values"
        )
    if initial_isa_gbp is None and initial_gia_gbp is None and initial_sipp_gbp is None:
        isa, gia, sipp = total, ZERO, ZERO
    else:
        isa = (
            ZERO
            if initial_isa_gbp is None
            else _money(initial_isa_gbp, "initial_isa_gbp")
        )
        gia = (
            ZERO
            if initial_gia_gbp is None
            else _money(initial_gia_gbp, "initial_gia_gbp")
        )
        sipp = (
            ZERO
            if initial_sipp_gbp is None
            else _money(initial_sipp_gbp, "initial_sipp_gbp")
        )
        if isa + gia + sipp != total:
            raise WithdrawalInputError(
                "wrapper balances must sum to initial_portfolio_gbp"
            )

    def run(window: tuple[Decimal, ...], amount: Decimal) -> WithdrawalSimulationResult:
        return simulate_withdrawal_plan(
            isa,
            gia,
            sipp,
            retire_age,
            horizon,
            amount,
            window,
            strat,
            pension_access_age=pension_access_age,
            state_pension_age=state_pension_age,
            state_pension_real_gbp=state_pension_real_gbp,
            sipp_effective_tax_rate_pct=sipp_effective_tax_rate_pct,
            gia_effective_tax_rate_pct=gia_effective_tax_rate_pct,
            gk_upper_guardrail_ratio=gk_upper_guardrail_ratio,
            gk_lower_guardrail_ratio=gk_lower_guardrail_ratio,
            gk_adjustment_pct=gk_adjustment_pct,
            gk_inflation_pct=gk_inflation_pct,
            lump_sum_allowance_gbp=lump_sum_allowance_gbp,
        )

    windows_returns = [
        history[s : s + horizon] for s in range(len(history) - horizon + 1)
    ]

    def survives_bp(bp: int) -> bool:
        amount = total * Decimal(bp) / Decimal(10000)
        return all(run(w, amount).survived for w in windows_returns)

    with localcontext() as ctx:
        ctx.prec = _PRECISION
        windows: list[SequenceWindow] = []
        for s, w in enumerate(windows_returns):
            res = run(w, spend)
            windows.append(
                SequenceWindow(
                    start_index=s,
                    survived=res.survived,
                    depletion_age=res.depletion_age,
                    ending_total_real_gbp=res.ending_total_real_gbp,
                )
            )
        endings = [w.ending_total_real_gbp for w in windows]
        worst_index = min(range(len(windows)), key=lambda k: (endings[k], k))
        success = sum(1 for w in windows if w.survived)

        if not survives_bp(0):
            best_bp = 0
        else:
            lo = 0  # known to survive
            hi = 100  # 1.00%
            limit = 10_000_000  # 100,000%
            while hi < limit and survives_bp(hi):
                lo = hi
                hi *= 2
            if survives_bp(hi):
                lo = hi
            else:
                while hi - lo > 1:
                    mid = (lo + hi) // 2
                    if survives_bp(mid):
                        lo = mid
                    else:
                        hi = mid
            best_bp = lo

        return SequenceStressResult(
            strategy=strat,
            horizon_years=horizon,
            initial_portfolio_gbp=total,
            annual_real_spend_gbp=spend,
            initial_withdrawal_rate_pct=spend / total * HUNDRED,
            window_count=len(windows),
            success_count=success,
            success_rate_pct=(
                Decimal(success) / Decimal(len(windows)) * HUNDRED
            ).quantize(PENNY, rounding=ROUND_HALF_UP),
            worst_ending_real_gbp=endings[worst_index],
            median_ending_real_gbp=_median(endings),
            worst_start_index=worst_index,
            max_safe_withdrawal_rate_pct=(Decimal(best_bp) / HUNDRED).quantize(PENNY),
            windows=tuple(windows),
        )


# ---------------------------------------------------------------------------
# 4. Coast FIRE
# ---------------------------------------------------------------------------


def compute_coast_fire(
    current_age: int,
    target_retire_age: int,
    current_invested_gbp: Decimal,
    target_annual_real_spend_gbp: Decimal,
    swr_pct: Decimal = Decimal("3.5"),
    expected_real_return_pct: Decimal = Decimal("5.0"),
    state_pension_real_gbp: Decimal = Decimal(0),
) -> CoastFireResult:
    """Compute the Coast FIRE number for a target retirement age.

    ``target_corpus = max(0, spend - state_pension) / swr`` and
    ``coast_number_today = target_corpus / (1 + r) ** years``.
    """
    current = _int(current_age, "current_age", minimum=0, maximum=_MAX_AGE)
    target_age = _int(
        target_retire_age, "target_retire_age", minimum=0, maximum=_MAX_AGE
    )
    if target_age < current:
        raise WithdrawalInputError("target_retire_age must not be before current_age")
    invested = _money(current_invested_gbp, "current_invested_gbp")
    spend = _money(target_annual_real_spend_gbp, "target_annual_real_spend_gbp")
    swr = _decimal(swr_pct, "swr_pct")
    if swr <= ZERO or swr > HUNDRED:
        raise WithdrawalInputError("swr_pct must be greater than 0 and at most 100")
    ret = _return_pct(expected_real_return_pct, "expected_real_return_pct")
    if ret <= Decimal(-100):
        raise WithdrawalInputError("expected_real_return_pct must be greater than -100")
    state_pension = _money(state_pension_real_gbp, "state_pension_real_gbp")
    with localcontext() as ctx:
        ctx.prec = _PRECISION
        years = target_age - current
        corpus = max(ZERO, spend - state_pension) / _rate(swr)
        growth = (ONE + _rate(ret)) ** years
        coast = corpus / growth
        projected = invested * growth
        return CoastFireResult(
            current_age=current,
            target_retire_age=target_age,
            years_to_retirement=years,
            swr_pct=swr,
            expected_real_return_pct=ret,
            target_annual_real_spend_gbp=spend,
            state_pension_real_gbp=state_pension,
            target_corpus_gbp=+corpus,
            coast_number_today_gbp=+coast,
            current_invested_gbp=invested,
            already_coast_fire=invested >= coast,
            gap_to_coast_gbp=max(ZERO, coast - invested),
            projected_corpus_at_retirement_no_new_savings_gbp=+projected,
        )


__all__ = [
    "DEFAULT_NMPA_AGE",
    "DEFAULT_STATE_PENSION_AGE",
    "STRATEGIES",
    "UK_FULL_NEW_STATE_PENSION_ANNUAL_GBP",
    "UK_LUMP_SUM_ALLOWANCE_GBP",
    "BridgeRequirement",
    "CoastFireResult",
    "SequenceStressResult",
    "SequenceWindow",
    "Strategy",
    "WithdrawalInputError",
    "WithdrawalSimulationResult",
    "WithdrawalYear",
    "compute_coast_fire",
    "simulate_withdrawal_plan",
    "size_pre_pension_bridge",
    "stress_test_historical_sequences",
]
