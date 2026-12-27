"""UK mortgage overpayment versus ISA / GIA / SIPP investing comparator.

Standalone, pure standard library, Decimal-exact. Monetary amounts, rates and
percentages must be :class:`decimal.Decimal` (`int` is accepted and
converted); `float` and `bool` raise `TypeError`.

Conventions
-----------
* Rates and percentages are expressed in percent: `Decimal("4.5")` is 4.5%.
* Mortgage months are 1-based. Months `1..fixed_months` are charged
  `initial_rate_pct`; later months are charged `revert_rate_pct`. The
  contractual payment is recalculated whenever the rate changes: in
  reduce_payment mode over the remaining contractual term; in reduce_term
  mode over the term implied by the current payment at the previous rate,
  so earlier term reductions are preserved.
* Interest, contractual payments and balances are rounded to the penny
  (half up) each month, as lenders do.
* Overpayments are applied after the contractual payment. The ERC-free
  allowance for each mortgage year (months 1-12, 13-24, ...) is
  `annual_erc_free_pct` of the balance at the start of that mortgage year.
  With `cap_at_erc_free=True` overpayments above the allowance are not made
  (the unused cash stays with the borrower); otherwise they are made and an
  ERC of `erc_penalty_pct` of the excess is charged.
* `reduce_term` keeps the contractual payment unchanged after
  overpayments; `reduce_payment` recalculates it over the remaining
  contractual term.
* A lump-sum overpayment is made in month 1.

Comparison
----------
Both strategies commit the same cash every month: the baseline contractual
mortgage payment plus the surplus (plus the lump sum in month 1). On the
overpay path, cash not spent on the mortgage (overpayments capped by the ERC
allowance, contractual payments reduced by `reduce_payment`, contractual
payments and surplus once the mortgage is repaid, and ERC fees as a negative)
is invested in the same investment option. Net positions at the horizon are
investment value after tax minus the outstanding mortgage balance.

Investments: the gross annual return includes the dividend yield. ISA growth
is tax free. In a GIA dividends are taxed as they arise and capital gains are
taxed on disposal at the horizon (reinvested net dividends increase the base
cost; fees do not). A SIPP contribution is grossed up by tax relief
(`net / (1 - relief)`) and taxed at `sipp_exit_effective_tax_pct` on exit.
Monthly growth uses the twelfth root of the annual factor.

Illustrations only; not financial or mortgage advice.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, replace
from decimal import ROUND_HALF_UP, Decimal, localcontext
from typing import Literal

ZERO = Decimal(0)
ONE = Decimal(1)
HUNDRED = Decimal(100)
TWELVE = Decimal(12)
PENNY = Decimal("0.01")

MAX_TERM_MONTHS = 600
MAX_HORIZON_MONTHS = 1200

Mode = Literal["reduce_term", "reduce_payment"]
Wrapper = Literal["isa", "gia", "sipp"]
Winner = Literal["invest", "overpay", "tie"]

MODES = ("reduce_term", "reduce_payment")
WRAPPERS = ("isa", "gia", "sipp")


class MortgageComparisonError(ValueError):
    """Raised when an input cannot be interpreted safely."""


# ---------------------------------------------------------------------------
# Validation helpers
# ---------------------------------------------------------------------------


def _decimal(value: object, name: str) -> Decimal:
    if isinstance(value, bool):
        raise TypeError(f"{name} must be a Decimal, not bool")
    if isinstance(value, float):
        raise TypeError(f"{name} must be a Decimal, not float")
    if isinstance(value, Decimal):
        result = value
    elif isinstance(value, int):
        result = Decimal(value)
    else:
        raise TypeError(f"{name} must be a Decimal")
    if not result.is_finite():
        raise MortgageComparisonError(f"{name} must be finite")
    return result


def _money(value: object, name: str, *, positive: bool = False) -> Decimal:
    result = _decimal(value, name)
    if positive and result <= ZERO:
        raise MortgageComparisonError(f"{name} must be positive")
    if not positive and result < ZERO:
        raise MortgageComparisonError(f"{name} must be non-negative")
    return result


def _pct(
    value: object,
    name: str,
    *,
    minimum: Decimal = ZERO,
    maximum: Decimal | None = HUNDRED,
    minimum_exclusive: bool = False,
) -> Decimal:
    result = _decimal(value, name)
    if minimum_exclusive:
        if result <= minimum:
            raise MortgageComparisonError(f"{name} must be greater than {minimum}")
    elif result < minimum:
        raise MortgageComparisonError(f"{name} must be at least {minimum}")
    if maximum is not None and result > maximum:
        raise MortgageComparisonError(f"{name} must be at most {maximum}")
    return result


def _int(value: object, name: str, *, minimum: int, maximum: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise TypeError(f"{name} must be an int")
    if value < minimum or value > maximum:
        raise MortgageComparisonError(f"{name} must be between {minimum} and {maximum}")
    return value


def _bool(value: object, name: str) -> bool:
    if not isinstance(value, bool):
        raise TypeError(f"{name} must be a bool")
    return value


def _penny(value: Decimal) -> Decimal:
    return value.quantize(PENNY, rounding=ROUND_HALF_UP)


# ---------------------------------------------------------------------------
# Dataclasses
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class MortgageTerms:
    principal_gbp: Decimal
    term_months: int
    initial_rate_pct: Decimal
    fixed_months: int
    revert_rate_pct: Decimal
    annual_erc_free_pct: Decimal = Decimal("10")
    erc_penalty_pct: Decimal = Decimal("3")
    mode: Mode = "reduce_term"

    def __post_init__(self) -> None:
        set_ = object.__setattr__
        set_(
            self,
            "principal_gbp",
            _money(self.principal_gbp, "principal_gbp", positive=True),
        )
        set_(
            self,
            "term_months",
            _int(self.term_months, "term_months", minimum=1, maximum=MAX_TERM_MONTHS),
        )
        set_(self, "initial_rate_pct", _pct(self.initial_rate_pct, "initial_rate_pct"))
        set_(
            self,
            "fixed_months",
            _int(self.fixed_months, "fixed_months", minimum=0, maximum=MAX_TERM_MONTHS),
        )
        set_(self, "revert_rate_pct", _pct(self.revert_rate_pct, "revert_rate_pct"))
        set_(
            self,
            "annual_erc_free_pct",
            _pct(self.annual_erc_free_pct, "annual_erc_free_pct"),
        )
        set_(self, "erc_penalty_pct", _pct(self.erc_penalty_pct, "erc_penalty_pct"))
        if self.mode not in MODES:
            raise MortgageComparisonError(
                "mode must be 'reduce_term' or 'reduce_payment'"
            )


@dataclass(frozen=True)
class InvestmentOption:
    wrapper: Wrapper
    expected_annual_return_pct: Decimal
    annual_fee_pct: Decimal = Decimal("0.15")
    dividend_yield_pct: Decimal = Decimal("2.0")
    dividend_tax_rate_pct: Decimal = Decimal("33.75")
    cgt_rate_pct: Decimal = Decimal("24")
    sipp_relief_rate_pct: Decimal = Decimal("45")
    sipp_exit_effective_tax_pct: Decimal = Decimal("30")

    def __post_init__(self) -> None:
        set_ = object.__setattr__
        if self.wrapper not in WRAPPERS:
            raise MortgageComparisonError("wrapper must be 'isa', 'gia' or 'sipp'")
        set_(
            self,
            "expected_annual_return_pct",
            _pct(
                self.expected_annual_return_pct,
                "expected_annual_return_pct",
                minimum=Decimal("-100"),
                maximum=None,
                minimum_exclusive=True,
            ),
        )
        for name in (
            "annual_fee_pct",
            "dividend_yield_pct",
            "dividend_tax_rate_pct",
            "cgt_rate_pct",
            "sipp_relief_rate_pct",
            "sipp_exit_effective_tax_pct",
        ):
            set_(self, name, _pct(getattr(self, name), name))
        if self.sipp_relief_rate_pct >= HUNDRED:
            raise MortgageComparisonError("sipp_relief_rate_pct must be less than 100")


@dataclass(frozen=True)
class MonthlyMortgageRow:
    month: int
    interest_rate_pct: Decimal
    opening_balance_gbp: Decimal
    scheduled_payment_gbp: Decimal
    overpayment_gbp: Decimal
    erc_fee_gbp: Decimal
    interest_gbp: Decimal
    principal_paid_gbp: Decimal
    closing_balance_gbp: Decimal


@dataclass(frozen=True)
class OverpayVsInvestComparison:
    horizon_months: int
    monthly_surplus_gbp: Decimal
    lump_sum_gbp: Decimal
    total_surplus_deployed_gbp: Decimal
    baseline_total_interest_gbp: Decimal
    overpay_total_interest_gbp: Decimal
    interest_saved_gbp: Decimal
    erc_fees_paid_gbp: Decimal
    months_saved: int
    overpay_net_position_gbp: Decimal
    invest_gross_value_gbp: Decimal
    invest_after_tax_value_gbp: Decimal
    invest_net_position_gbp: Decimal
    advantage_invest_over_overpay_gbp: Decimal
    winner: Winner
    breakeven_gross_return_pct: Decimal | None


@dataclass(frozen=True)
class SensitivityPoint:
    expected_return_pct: Decimal
    mortgage_rate_pct: Decimal
    advantage_invest_over_overpay_gbp: Decimal
    winner: Winner


# ---------------------------------------------------------------------------
# Mortgage simulation
# ---------------------------------------------------------------------------


def monthly_repayment(
    principal_gbp: Decimal, annual_rate_pct: Decimal, term_months: int
) -> Decimal:
    """Contractual monthly repayment for a capital-and-interest mortgage."""
    principal = _money(principal_gbp, "principal_gbp")
    rate = _pct(annual_rate_pct, "annual_rate_pct")
    months = _int(term_months, "term_months", minimum=1, maximum=MAX_TERM_MONTHS)
    with localcontext() as ctx:
        ctx.prec = 50
        return _repayment(principal, rate / HUNDRED / TWELVE, months)


def _repayment(principal: Decimal, monthly_rate: Decimal, months: int) -> Decimal:
    if principal <= ZERO:
        return ZERO
    if monthly_rate == ZERO:
        return _penny(principal / months)
    factor = (ONE + monthly_rate) ** months
    return _penny(principal * monthly_rate * factor / (factor - ONE))


def _implied_term(
    balance: Decimal,
    monthly_rate: Decimal,
    payment: Decimal,
    contractual_remaining: int,
) -> int:
    """Whole months needed to clear the balance with this payment."""
    if balance <= ZERO or payment <= ZERO:
        return contractual_remaining
    if monthly_rate == ZERO:
        months = balance / payment
    else:
        ratio = ONE - monthly_rate * balance / payment
        if ratio <= ZERO:
            return contractual_remaining
        months = -ratio.ln() / (ONE + monthly_rate).ln()
    whole = int(months.to_integral_value(rounding=ROUND_HALF_UP))
    return max(whole, 1)


def _rate_for_month(terms: MortgageTerms, month: int) -> Decimal:
    if month <= terms.fixed_months:
        return terms.initial_rate_pct
    return terms.revert_rate_pct


@dataclass
class _MortgageRun:
    rows: list[MonthlyMortgageRow]
    total_interest: Decimal
    erc_fees: Decimal
    payoff_month: int | None
    closing_balance: Decimal


def _run_mortgage(
    terms: MortgageTerms,
    monthly_over: Decimal,
    lump: Decimal,
    horizon: int,
    cap: bool,
) -> _MortgageRun:
    balance = terms.principal_gbp
    rows: list[MonthlyMortgageRow] = []
    total_interest = ZERO
    erc_total = ZERO
    payoff: int | None = None
    payment = ZERO
    payment_rate: Decimal | None = None
    previous_monthly_rate: Decimal | None = None
    recalc_next = True
    year_allowance = ZERO
    year_used = ZERO

    for month in range(1, horizon + 1):
        if balance <= ZERO:
            break
        rate_pct = _rate_for_month(terms, month)
        monthly_rate = rate_pct / HUNDRED / TWELVE
        contractual_remaining = max(terms.term_months - month + 1, 1)
        if payment_rate is None or recalc_next:
            payment = _repayment(balance, monthly_rate, contractual_remaining)
        elif payment_rate != rate_pct:
            if terms.mode == "reduce_term":
                # Keep the shortened term: reprice over the term implied by
                # the current payment at the previous rate.
                assert previous_monthly_rate is not None
                implied = _implied_term(
                    balance, previous_monthly_rate, payment, contractual_remaining
                )
                payment = _repayment(balance, monthly_rate, implied)
            else:
                payment = _repayment(balance, monthly_rate, contractual_remaining)
        payment_rate = rate_pct
        previous_monthly_rate = monthly_rate
        recalc_next = False
        if (month - 1) % 12 == 0:
            year_allowance = _penny(balance * terms.annual_erc_free_pct / HUNDRED)
            year_used = ZERO

        opening = balance
        interest = _penny(opening * monthly_rate)
        principal_part = max(payment - interest, ZERO)
        if principal_part >= opening or month >= terms.term_months:
            principal_part = opening
        scheduled = principal_part + interest
        balance = opening - principal_part

        intended = monthly_over + (lump if month == 1 else ZERO)
        over = min(intended, balance)
        erc = ZERO
        if over > ZERO:
            free_left = max(year_allowance - year_used, ZERO)
            if over > free_left and not cap:
                erc = _penny((over - free_left) * terms.erc_penalty_pct / HUNDRED)
            elif over > free_left:
                over = free_left
            year_used += over
            balance -= over

        total_interest += interest
        erc_total += erc
        if balance <= ZERO:
            balance = ZERO
            payoff = month
        if terms.mode == "reduce_payment" and over > ZERO and balance > ZERO:
            recalc_next = True
        rows.append(
            MonthlyMortgageRow(
                month=month,
                interest_rate_pct=rate_pct,
                opening_balance_gbp=opening,
                scheduled_payment_gbp=scheduled,
                overpayment_gbp=over,
                erc_fee_gbp=erc,
                interest_gbp=interest,
                principal_paid_gbp=principal_part + over,
                closing_balance_gbp=balance,
            )
        )
    return _MortgageRun(rows, total_interest, erc_total, payoff, balance)


def _check_terms(terms: object) -> MortgageTerms:
    if not isinstance(terms, MortgageTerms):
        raise TypeError("terms must be a MortgageTerms")
    return terms


def _check_option(option: object) -> InvestmentOption:
    if not isinstance(option, InvestmentOption):
        raise TypeError("investment must be an InvestmentOption")
    return option


def _horizon(value: object, default: int) -> int:
    if value is None:
        return default
    return _int(value, "horizon_months", minimum=1, maximum=MAX_HORIZON_MONTHS)


def simulate_mortgage(
    terms: MortgageTerms,
    *,
    monthly_overpayment_gbp: Decimal = Decimal("0"),
    lump_sum_overpayment_gbp: Decimal = Decimal("0"),
    horizon_months: int | None = None,
    cap_at_erc_free: bool = True,
) -> tuple[MonthlyMortgageRow, ...]:
    """Simulate the mortgage month by month.

    Returns one row per month until the earlier of the horizon (default: the
    contractual term) and full repayment.
    """
    _check_terms(terms)
    monthly_over = _money(monthly_overpayment_gbp, "monthly_overpayment_gbp")
    lump = _money(lump_sum_overpayment_gbp, "lump_sum_overpayment_gbp")
    horizon = _horizon(horizon_months, terms.term_months)
    cap = _bool(cap_at_erc_free, "cap_at_erc_free")
    with localcontext() as ctx:
        ctx.prec = 50
        return tuple(_run_mortgage(terms, monthly_over, lump, horizon, cap).rows)


# ---------------------------------------------------------------------------
# Investment simulation
# ---------------------------------------------------------------------------


@dataclass
class _Pot:
    value: Decimal = ZERO
    basis: Decimal = ZERO


@dataclass(frozen=True)
class _Growth:
    price: Decimal
    dividend: Decimal
    fee: Decimal
    dividend_tax: Decimal
    gross_up: Decimal


def _growth(option: InvestmentOption) -> _Growth:
    gross = option.expected_annual_return_pct / HUNDRED
    dividend = option.dividend_yield_pct / HUNDRED
    fee = option.annual_fee_pct / HUNDRED
    # Split the same total growth factor into price and dividend components.
    monthly_total = (ONE + gross) ** (ONE / TWELVE) - ONE
    monthly_price = monthly_total - dividend / TWELVE
    div_tax = (
        option.dividend_tax_rate_pct / HUNDRED if option.wrapper == "gia" else ZERO
    )
    gross_up = (
        ONE / (ONE - option.sipp_relief_rate_pct / HUNDRED)
        if option.wrapper == "sipp"
        else ONE
    )
    return _Growth(monthly_price, dividend / TWELVE, fee / TWELVE, div_tax, gross_up)


def _grow(pot: _Pot, g: _Growth) -> None:
    if pot.value > ZERO:
        price_gain = pot.value * g.price
        dividend = pot.value * g.dividend
        fee = pot.value * g.fee
        net_dividend = dividend * (ONE - g.dividend_tax)
        pot.value = pot.value + price_gain + net_dividend - fee
        pot.basis += net_dividend
    elif pot.value < ZERO:
        # Unfunded costs (for example ERC fees) accrue at the same net rate.
        pot.value = pot.value * (ONE + g.price + g.dividend - g.fee)


def _contribute(pot: _Pot, amount: Decimal, g: _Growth) -> None:
    if amount > ZERO:
        invested = amount * g.gross_up
        pot.value += invested
        pot.basis += invested
    else:
        pot.value += amount


def _after_tax(pot: _Pot, option: InvestmentOption) -> Decimal:
    if pot.value <= ZERO:
        return pot.value
    if option.wrapper == "gia":
        gain = pot.value - pot.basis
        if gain > ZERO:
            return pot.value - gain * option.cgt_rate_pct / HUNDRED
        return pot.value
    if option.wrapper == "sipp":
        return pot.value * (ONE - option.sipp_exit_effective_tax_pct / HUNDRED)
    return pot.value


# ---------------------------------------------------------------------------
# Comparison
# ---------------------------------------------------------------------------


def _winner(advantage: Decimal) -> Winner:
    rounded = _penny(advantage)
    if rounded > ZERO:
        return "invest"
    if rounded < ZERO:
        return "overpay"
    return "tie"


@dataclass
class _Outcome:
    baseline_interest: Decimal
    overpay_interest: Decimal
    erc_fees: Decimal
    months_saved: int
    overpay_net: Decimal
    invest_gross: Decimal
    invest_after_tax: Decimal
    invest_net: Decimal


def _outcome(
    terms: MortgageTerms,
    option: InvestmentOption,
    surplus: Decimal,
    lump: Decimal,
    horizon: int,
    cap: bool,
) -> _Outcome:
    baseline = _run_mortgage(terms, ZERO, ZERO, horizon, cap)
    over = _run_mortgage(terms, surplus, lump, horizon, cap)
    full_base = _run_mortgage(terms, ZERO, ZERO, terms.term_months, cap)
    full_over = _run_mortgage(terms, surplus, lump, terms.term_months, cap)
    base_payoff = full_base.payoff_month or terms.term_months
    over_payoff = full_over.payoff_month or terms.term_months

    g = _growth(option)
    invest = _Pot()
    side = _Pot()
    for month in range(1, horizon + 1):
        _grow(invest, g)
        _grow(side, g)
        cash = surplus + (lump if month == 1 else ZERO)
        base_payment = ZERO
        if month <= len(baseline.rows):
            base_payment = baseline.rows[month - 1].scheduled_payment_gbp
        spent = ZERO
        if month <= len(over.rows):
            row = over.rows[month - 1]
            spent = row.scheduled_payment_gbp + row.overpayment_gbp + row.erc_fee_gbp
        _contribute(invest, cash, g)
        _contribute(side, base_payment + cash - spent, g)

    invest_after = _after_tax(invest, option)
    side_after = _after_tax(side, option)
    return _Outcome(
        baseline_interest=baseline.total_interest,
        overpay_interest=over.total_interest,
        erc_fees=over.erc_fees,
        months_saved=base_payoff - over_payoff,
        overpay_net=side_after - over.closing_balance,
        invest_gross=invest.value,
        invest_after_tax=invest_after,
        invest_net=invest_after - baseline.closing_balance,
    )


def _breakeven(
    terms: MortgageTerms,
    option: InvestmentOption,
    surplus: Decimal,
    lump: Decimal,
    horizon: int,
    cap: bool,
) -> Decimal | None:
    if surplus == ZERO and lump == ZERO:
        return None

    def advantage(rate: Decimal) -> Decimal:
        trial = replace(option, expected_annual_return_pct=rate)
        out = _outcome(terms, trial, surplus, lump, horizon, cap)
        return out.invest_net - out.overpay_net

    low = Decimal("-99.99")
    high = Decimal("100")
    f_low = advantage(low)
    f_high = advantage(high)
    while f_low * f_high > ZERO and high < Decimal("10000"):
        high *= 2
        f_high = advantage(high)
    if f_low == ZERO:
        return low
    if f_high == ZERO:
        return high
    if f_low * f_high > ZERO:
        return None
    for _ in range(200):
        mid = (low + high) / 2
        f_mid = advantage(mid)
        if f_mid == ZERO or high - low < Decimal("1e-10"):
            low = high = mid
            break
        if (f_mid > ZERO) == (f_low > ZERO):
            low, f_low = mid, f_mid
        else:
            high = mid
    return ((low + high) / 2).quantize(Decimal("0.0001"), rounding=ROUND_HALF_UP)


def compare_overpay_vs_invest(
    terms: MortgageTerms,
    investment: InvestmentOption,
    *,
    monthly_surplus_gbp: Decimal = Decimal("0"),
    lump_sum_gbp: Decimal = Decimal("0"),
    horizon_months: int | None = None,
    cap_at_erc_free: bool = True,
) -> OverpayVsInvestComparison:
    """Compare overpaying the mortgage with investing the same surplus.

    `horizon_months` defaults to the contractual term. See the module
    docstring for the cash-flow and tax conventions.
    """
    _check_terms(terms)
    _check_option(investment)
    surplus = _money(monthly_surplus_gbp, "monthly_surplus_gbp")
    lump = _money(lump_sum_gbp, "lump_sum_gbp")
    horizon = _horizon(horizon_months, terms.term_months)
    cap = _bool(cap_at_erc_free, "cap_at_erc_free")
    with localcontext() as ctx:
        ctx.prec = 50
        out = _outcome(terms, investment, surplus, lump, horizon, cap)
        advantage = out.invest_net - out.overpay_net
        breakeven = _breakeven(terms, investment, surplus, lump, horizon, cap)
        return OverpayVsInvestComparison(
            horizon_months=horizon,
            monthly_surplus_gbp=surplus,
            lump_sum_gbp=lump,
            total_surplus_deployed_gbp=lump + surplus * horizon,
            baseline_total_interest_gbp=_penny(out.baseline_interest),
            overpay_total_interest_gbp=_penny(out.overpay_interest),
            interest_saved_gbp=_penny(out.baseline_interest - out.overpay_interest),
            erc_fees_paid_gbp=_penny(out.erc_fees),
            months_saved=out.months_saved,
            overpay_net_position_gbp=_penny(out.overpay_net),
            invest_gross_value_gbp=_penny(out.invest_gross),
            invest_after_tax_value_gbp=_penny(out.invest_after_tax),
            invest_net_position_gbp=_penny(out.invest_net),
            advantage_invest_over_overpay_gbp=_penny(advantage),
            winner=_winner(advantage),
            breakeven_gross_return_pct=breakeven,
        )


def run_sensitivity_grid(
    terms: MortgageTerms,
    investment: InvestmentOption,
    *,
    return_rates_pct: Sequence[Decimal],
    mortgage_rates_pct: Sequence[Decimal],
    monthly_surplus_gbp: Decimal = Decimal("0"),
    lump_sum_gbp: Decimal = Decimal("0"),
    horizon_months: int | None = None,
) -> tuple[SensitivityPoint, ...]:
    """Advantage of investing for each (return, mortgage rate) pair.

    Each mortgage rate replaces both `initial_rate_pct` and
    `revert_rate_pct`. Points are ordered by return rate (outer) and
    mortgage rate (inner), in the order given. ERC capping is enabled.
    """
    _check_terms(terms)
    _check_option(investment)
    if isinstance(return_rates_pct, (str, bytes)) or not isinstance(
        return_rates_pct, Sequence
    ):
        raise TypeError("return_rates_pct must be a sequence")
    if isinstance(mortgage_rates_pct, (str, bytes)) or not isinstance(
        mortgage_rates_pct, Sequence
    ):
        raise TypeError("mortgage_rates_pct must be a sequence")
    returns = [
        _pct(
            r,
            "return_rates_pct",
            minimum=Decimal("-100"),
            maximum=None,
            minimum_exclusive=True,
        )
        for r in return_rates_pct
    ]
    rates = [_pct(r, "mortgage_rates_pct") for r in mortgage_rates_pct]
    points: list[SensitivityPoint] = []
    for ret in returns:
        option = replace(investment, expected_annual_return_pct=ret)
        for rate in rates:
            scenario = replace(terms, initial_rate_pct=rate, revert_rate_pct=rate)
            result = compare_overpay_vs_invest(
                scenario,
                option,
                monthly_surplus_gbp=monthly_surplus_gbp,
                lump_sum_gbp=lump_sum_gbp,
                horizon_months=horizon_months,
            )
            points.append(
                SensitivityPoint(
                    expected_return_pct=ret,
                    mortgage_rate_pct=rate,
                    advantage_invest_over_overpay_gbp=(
                        result.advantage_invest_over_overpay_gbp
                    ),
                    winner=result.winner,
                )
            )
    return tuple(points)
