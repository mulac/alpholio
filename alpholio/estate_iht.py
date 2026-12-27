"""UK Inheritance Tax (IHT) and generational estate planning engine.

Standalone, pure standard library and strictly typed. Every monetary input is
handled as decimal.Decimal; float inputs are rejected so binary rounding never
enters a calculation. Results are frozen dataclasses exposing to_dict(), which
serialises Decimal values as strings.

Covered rules
-------------
* Nil-rate band (NRB) of 325,000 pounds plus any transferred NRB from a
  predeceased spouse or civil partner (up to 325,000 pounds).
* Residence nil-rate band (RNRB) of 175,000 pounds plus any transferred RNRB
  (up to 175,000 pounds), limited to the net value of the qualifying residence
  left to direct descendants.
* RNRB taper: the RNRB is reduced by 1 pound for every 2 pounds by which the
  estate (after liabilities, before exemptions and reliefs, including unused
  defined-contribution pensions when they are in scope) exceeds the 2,000,000
  pound taper threshold (IHTA84/s8D, IHTM46023).
* Spouse or civil partner exemption and charity exemption.
* Reduced IHT rate of 36% where at least 10% of the baseline amount is left to
  charity. The baseline amount is the chargeable estate after deducting the
  NRB available after lifetime gifts, with the charitable legacy added back;
  the RNRB is not deducted (IHTA84/Sch1A, IHTM45009).
* Potentially exempt transfers (PETs) within seven years of death, which use
  the NRB in chronological order. Only the excess over the NRB is taxed, at
  40% reduced by taper relief: 0% within 3 years, then 20%, 40%, 60% and 80%
  for 3-4, 4-5, 5-6 and 6-7 years (IHTA84/s7).
* Unused defined-contribution pension funds, brought into IHT for deaths on or
  after 6 April 2027 (Autumn Budget 2024), with a toggle for comparison.
* A gifting planner for normal expenditure out of income, the 3,000 pound
  annual exemption with one-year carry-forward, and periodic PETs.

Simplifications: no business or agricultural relief, no gifts with reservation,
no chargeable lifetime transfers or trusts, no downsizing addition, no
grossing-up of lifetime gifts, no income tax on inherited pensions (proposed
from April 2027), and failed-PET tax is assumed to be paid by the recipient.
Illustrations only; not tax or legal advice.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, fields, is_dataclass
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation, localcontext
from typing import cast

ZERO = Decimal(0)
PENNY = Decimal("0.01")
RATE_PLACES = Decimal("0.000001")

NRB = Decimal(325000)
RNRB = Decimal(175000)
RNRB_TAPER_THRESHOLD = Decimal(2000000)
STANDARD_RATE = Decimal("0.40")
CHARITY_RATE = Decimal("0.36")
CHARITY_THRESHOLD_FRACTION = Decimal("0.10")
ANNUAL_EXEMPTION = Decimal(3000)
PET_WINDOW_YEARS = Decimal(7)

# (minimum whole years since the gift, fraction of the 40% tax remaining)
TAPER_RELIEF_BANDS: tuple[tuple[int, Decimal], ...] = (
    (6, Decimal("0.20")),
    (5, Decimal("0.40")),
    (4, Decimal("0.60")),
    (3, Decimal("0.80")),
    (0, Decimal("1.00")),
)


class EstateIHTInputError(ValueError):
    """Raised when an input cannot be interpreted safely."""


# ---------------------------------------------------------------------------
# Input helpers and serialisation
# ---------------------------------------------------------------------------


def _decimal(value: object, name: str) -> Decimal:
    if isinstance(value, bool) or value is None:
        raise EstateIHTInputError(f"{name} must be a decimal number")
    if isinstance(value, float):
        raise EstateIHTInputError(
            f"{name} must not be a float; pass Decimal, int or str"
        )
    if isinstance(value, Decimal):
        result = value
    elif isinstance(value, (int, str)):
        try:
            result = Decimal(value)
        except InvalidOperation as exc:
            raise EstateIHTInputError(
                f"{name} is not a valid decimal: {value!r}"
            ) from exc
    else:
        raise EstateIHTInputError(f"{name} must be a decimal number")
    if not result.is_finite():
        raise EstateIHTInputError(f"{name} must be finite")
    return result


def _money(value: object, name: str, *, allow_zero: bool = True) -> Decimal:
    result = _decimal(value, name)
    if result < ZERO or (result == ZERO and not allow_zero):
        kind = "non-negative" if allow_zero else "positive"
        raise EstateIHTInputError(f"{name} must be {kind}")
    return result


def _capped(value: object, name: str, cap: Decimal) -> Decimal:
    result = _money(value, name)
    if result > cap:
        raise EstateIHTInputError(f"{name} must not exceed {cap}")
    return result


def _int(value: object, name: str, *, minimum: int, maximum: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise EstateIHTInputError(f"{name} must be an integer")
    if value < minimum or value > maximum:
        raise EstateIHTInputError(f"{name} must be between {minimum} and {maximum}")
    return value


def _bool(value: object, name: str) -> bool:
    if not isinstance(value, bool):
        raise EstateIHTInputError(f"{name} must be a bool")
    return value


def _penny(value: Decimal) -> Decimal:
    return value.quantize(PENNY, rounding=ROUND_HALF_UP)


def _ratio(numerator: Decimal, denominator: Decimal) -> Decimal:
    if denominator <= ZERO:
        return ZERO.quantize(RATE_PLACES)
    with localcontext() as ctx:
        ctx.prec = 28
        return (numerator / denominator).quantize(RATE_PLACES, ROUND_HALF_UP)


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
# Lifetime gifts
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class LifetimeGift:
    """A gift made before death.

    amount_gbp is the value transferred. annual_exempt_used_gbp is the part
    covered by the annual exemption (including carry-forward). When
    normal_expenditure_exempt is True the whole gift is exempt as normal
    expenditure out of income.
    """

    amount_gbp: Decimal
    years_before_death: Decimal
    annual_exempt_used_gbp: Decimal = ZERO
    normal_expenditure_exempt: bool = False


@dataclass(frozen=True)
class LifetimeGiftResult(_Result):
    amount_gbp: Decimal
    years_before_death: Decimal
    exempt_amount_gbp: Decimal
    chargeable_amount_gbp: Decimal
    within_seven_years: bool
    nrb_allocated_gbp: Decimal
    taxable_excess_gbp: Decimal
    taper_relief_fraction: Decimal
    tax_rate: Decimal
    tax_gbp: Decimal


def _coerce_gift(item: object, index: int) -> LifetimeGift:
    prefix = f"lifetime_gifts[{index}]"
    keys = {
        "amount_gbp",
        "years_before_death",
        "annual_exempt_used_gbp",
        "normal_expenditure_exempt",
    }
    if isinstance(item, LifetimeGift):
        raw: Mapping[str, object] = {
            "amount_gbp": item.amount_gbp,
            "years_before_death": item.years_before_death,
            "annual_exempt_used_gbp": item.annual_exempt_used_gbp,
            "normal_expenditure_exempt": item.normal_expenditure_exempt,
        }
    elif isinstance(item, Mapping):
        raw = cast(Mapping[str, object], item)
        unknown = set(map(str, raw)) - keys
        if unknown:
            raise EstateIHTInputError(
                f"{prefix} has unknown keys: {', '.join(sorted(unknown))}"
            )
        if "amount_gbp" not in raw or "years_before_death" not in raw:
            raise EstateIHTInputError(
                f"{prefix} must include amount_gbp and years_before_death"
            )
    else:
        raise EstateIHTInputError(f"{prefix} must be a LifetimeGift or mapping")
    amount = _money(raw["amount_gbp"], f"{prefix}.amount_gbp")
    years = _money(raw["years_before_death"], f"{prefix}.years_before_death")
    exempt = _money(
        raw.get("annual_exempt_used_gbp", ZERO), f"{prefix}.annual_exempt_used_gbp"
    )
    if exempt > amount:
        raise EstateIHTInputError(
            f"{prefix}.annual_exempt_used_gbp must not exceed amount_gbp"
        )
    normal = _bool(
        raw.get("normal_expenditure_exempt", False),
        f"{prefix}.normal_expenditure_exempt",
    )
    return LifetimeGift(amount, years, exempt, normal)


def taper_relief_tax_rate(years_before_death: object) -> Decimal:
    """IHT rate on the taxable excess of a failed PET, after taper relief."""
    years = _money(years_before_death, "years_before_death")
    if years >= PET_WINDOW_YEARS:
        return ZERO.quantize(RATE_PLACES)
    for minimum, fraction in TAPER_RELIEF_BANDS:
        if years >= minimum:
            return (STANDARD_RATE * fraction).quantize(RATE_PLACES)
    raise EstateIHTInputError("years_before_death must be non-negative")


def _assess_gifts(
    gifts: Sequence[object], nrb_available: Decimal
) -> tuple[tuple[LifetimeGiftResult, ...], Decimal, Decimal, Decimal]:
    coerced = [_coerce_gift(item, i) for i, item in enumerate(gifts)]
    # Oldest first; stable for gifts made at the same time.
    order = sorted(range(len(coerced)), key=lambda i: -coerced[i].years_before_death)
    remaining = nrb_available
    results: list[LifetimeGiftResult | None] = [None] * len(coerced)
    total_tax = ZERO
    used_by_gifts = ZERO
    gifts_total_amount = ZERO
    for i in order:
        gift = coerced[i]
        within = gift.years_before_death < PET_WINDOW_YEARS
        if gift.normal_expenditure_exempt:
            exempt = gift.amount_gbp
        else:
            exempt = gift.annual_exempt_used_gbp
        chargeable = gift.amount_gbp - exempt if within else ZERO
        allocated = min(remaining, chargeable)
        remaining -= allocated
        used_by_gifts += allocated
        excess = chargeable - allocated
        rate = taper_relief_tax_rate(gift.years_before_death)
        tax = _penny(excess * rate)
        total_tax += tax
        gifts_total_amount += gift.amount_gbp
        fraction = (rate / STANDARD_RATE).quantize(RATE_PLACES)
        results[i] = LifetimeGiftResult(
            amount_gbp=_penny(gift.amount_gbp),
            years_before_death=gift.years_before_death,
            exempt_amount_gbp=_penny(exempt if within else gift.amount_gbp),
            chargeable_amount_gbp=_penny(chargeable),
            within_seven_years=within,
            nrb_allocated_gbp=_penny(allocated),
            taxable_excess_gbp=_penny(excess),
            taper_relief_fraction=(Decimal(1) - fraction).quantize(RATE_PLACES),
            tax_rate=rate,
            tax_gbp=tax,
        )
    assessed = tuple(cast(LifetimeGiftResult, r) for r in results)
    return assessed, total_tax, used_by_gifts, gifts_total_amount


# ---------------------------------------------------------------------------
# Core IHT calculation
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class UKIHTResult(_Result):
    gross_estate_gbp: Decimal
    liabilities_gbp: Decimal
    unused_dc_pension_gbp: Decimal
    pensions_included_in_estate: bool
    pension_included_gbp: Decimal
    net_estate_gbp: Decimal
    taper_estate_value_gbp: Decimal
    spouse_exemption_gbp: Decimal
    charity_legacy_gbp: Decimal
    estate_after_exemptions_gbp: Decimal
    nil_rate_band_gbp: Decimal
    transferred_nrb_gbp: Decimal
    total_nrb_gbp: Decimal
    nrb_used_by_lifetime_gifts_gbp: Decimal
    effective_nrb_gbp: Decimal
    main_residence_net_value_gbp: Decimal
    left_to_direct_descendants: bool
    transferred_rnrb_gbp: Decimal
    rnrb_before_taper_gbp: Decimal
    rnrb_taper_lost_gbp: Decimal
    effective_rnrb_gbp: Decimal
    lifetime_gifts: tuple[LifetimeGiftResult, ...]
    failed_pet_tax_gbp: Decimal
    estate_taxable_amount_gbp: Decimal
    charity_baseline_amount_gbp: Decimal
    charity_qualifies_for_reduced_rate: bool
    applicable_rate: Decimal
    estate_iht_gbp: Decimal
    total_iht_payable_gbp: Decimal
    net_inheritance_to_heirs_gbp: Decimal
    effective_iht_rate: Decimal


def _gift_sequence(lifetime_gifts: object) -> Sequence[object]:
    if lifetime_gifts is None:
        return ()
    if isinstance(lifetime_gifts, (str, bytes)) or not isinstance(
        lifetime_gifts, Sequence
    ):
        raise EstateIHTInputError("lifetime_gifts must be a sequence")
    return lifetime_gifts


def calculate_uk_iht(
    gross_estate_gbp: object,
    *,
    liabilities_gbp: object = ZERO,
    main_residence_net_value_gbp: object = ZERO,
    left_to_direct_descendants: bool = False,
    spouse_exemption_gbp: object = ZERO,
    charity_legacy_gbp: object = ZERO,
    unused_dc_pension_gbp: object = ZERO,
    include_pensions_in_estate: bool = True,
    transferred_nrb_gbp: object = ZERO,
    transferred_rnrb_gbp: object = ZERO,
    lifetime_gifts: Sequence[object] | None = None,
) -> UKIHTResult:
    """Calculate UK Inheritance Tax on death with a full breakdown.

    gross_estate_gbp is the non-pension estate (property, ISA, GIA, cash and
    other assets) before liabilities. net_inheritance_to_heirs_gbp is the net
    estate less the charity legacy and the IHT borne by the estate, plus
    lifetime gifts less any tax on them.
    """
    gross = _money(gross_estate_gbp, "gross_estate_gbp")
    liabilities = _money(liabilities_gbp, "liabilities_gbp")
    residence = _money(main_residence_net_value_gbp, "main_residence_net_value_gbp")
    descendants = _bool(left_to_direct_descendants, "left_to_direct_descendants")
    spouse = _money(spouse_exemption_gbp, "spouse_exemption_gbp")
    charity = _money(charity_legacy_gbp, "charity_legacy_gbp")
    pension = _money(unused_dc_pension_gbp, "unused_dc_pension_gbp")
    include_pension = _bool(include_pensions_in_estate, "include_pensions_in_estate")
    transferred_nrb = _capped(transferred_nrb_gbp, "transferred_nrb_gbp", NRB)
    transferred_rnrb = _capped(transferred_rnrb_gbp, "transferred_rnrb_gbp", RNRB)
    gifts = _gift_sequence(lifetime_gifts)
    if liabilities > gross:
        raise EstateIHTInputError("liabilities_gbp must not exceed gross_estate_gbp")
    if residence > gross - liabilities:
        raise EstateIHTInputError(
            "main_residence_net_value_gbp must not exceed the net non-pension estate"
        )

    pension_included = pension if include_pension else ZERO
    net_estate = gross - liabilities + pension_included
    if spouse + charity > net_estate:
        raise EstateIHTInputError(
            "spouse_exemption_gbp plus charity_legacy_gbp must not exceed the net estate"
        )

    total_nrb = NRB + transferred_nrb
    assessed, pet_tax, nrb_used_by_gifts, gifts_total_amount = _assess_gifts(
        gifts, total_nrb
    )
    effective_nrb = total_nrb - nrb_used_by_gifts

    # RNRB and its taper. Lifetime gifts are not part of the taper estate.
    taper_estate = net_estate
    if descendants:
        rnrb_before_taper = min(RNRB + transferred_rnrb, residence)
    else:
        rnrb_before_taper = ZERO
    if taper_estate > RNRB_TAPER_THRESHOLD:
        taper_loss = (taper_estate - RNRB_TAPER_THRESHOLD) / 2
    else:
        taper_loss = ZERO
    effective_rnrb = max(ZERO, rnrb_before_taper - taper_loss)
    rnrb_lost = rnrb_before_taper - effective_rnrb

    after_exemptions = net_estate - spouse - charity
    estate_taxable = max(ZERO, after_exemptions - effective_nrb - effective_rnrb)

    # Charity baseline: chargeable estate excluding the charity legacy, less
    # the NRB left after lifetime gifts, then add the charity legacy back.
    baseline = max(ZERO, net_estate - spouse - effective_nrb)
    qualifies = charity > ZERO and charity >= baseline * CHARITY_THRESHOLD_FRACTION
    rate = CHARITY_RATE if qualifies else STANDARD_RATE
    estate_iht = _penny(estate_taxable * rate)
    total_iht = estate_iht + pet_tax

    gifts_net = gifts_total_amount - pet_tax
    net_to_heirs = net_estate - charity - estate_iht + gifts_net
    effective_rate = _ratio(total_iht, net_estate + gifts_total_amount)

    return UKIHTResult(
        gross_estate_gbp=_penny(gross),
        liabilities_gbp=_penny(liabilities),
        unused_dc_pension_gbp=_penny(pension),
        pensions_included_in_estate=include_pension,
        pension_included_gbp=_penny(pension_included),
        net_estate_gbp=_penny(net_estate),
        taper_estate_value_gbp=_penny(taper_estate),
        spouse_exemption_gbp=_penny(spouse),
        charity_legacy_gbp=_penny(charity),
        estate_after_exemptions_gbp=_penny(after_exemptions),
        nil_rate_band_gbp=_penny(NRB),
        transferred_nrb_gbp=_penny(transferred_nrb),
        total_nrb_gbp=_penny(total_nrb),
        nrb_used_by_lifetime_gifts_gbp=_penny(nrb_used_by_gifts),
        effective_nrb_gbp=_penny(effective_nrb),
        main_residence_net_value_gbp=_penny(residence),
        left_to_direct_descendants=descendants,
        transferred_rnrb_gbp=_penny(transferred_rnrb),
        rnrb_before_taper_gbp=_penny(rnrb_before_taper),
        rnrb_taper_lost_gbp=_penny(rnrb_lost),
        effective_rnrb_gbp=_penny(effective_rnrb),
        lifetime_gifts=assessed,
        failed_pet_tax_gbp=_penny(pet_tax),
        estate_taxable_amount_gbp=_penny(estate_taxable),
        charity_baseline_amount_gbp=_penny(baseline),
        charity_qualifies_for_reduced_rate=qualifies,
        applicable_rate=rate.quantize(RATE_PLACES),
        estate_iht_gbp=estate_iht,
        total_iht_payable_gbp=_penny(total_iht),
        net_inheritance_to_heirs_gbp=_penny(net_to_heirs),
        effective_iht_rate=effective_rate,
    )


# ---------------------------------------------------------------------------
# Gifting and generational transfer planner
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class PlannedGift(_Result):
    year: int
    kind: str
    amount_gbp: Decimal
    exempt_amount_gbp: Decimal
    pet_amount_gbp: Decimal


@dataclass(frozen=True)
class SurvivalYear(_Result):
    survival_years: int
    gifts_made_gbp: Decimal
    estate_at_death_gbp: Decimal
    iht_with_plan_gbp: Decimal
    iht_without_plan_gbp: Decimal
    iht_saved_gbp: Decimal
    net_to_heirs_with_plan_gbp: Decimal
    net_to_heirs_without_plan_gbp: Decimal
    gifts_outside_seven_years_gbp: Decimal


@dataclass(frozen=True)
class GiftingPlanResult(_Result):
    current_estate_gbp: Decimal
    horizon_years: int
    planned_gifts: tuple[PlannedGift, ...]
    total_gifts_gbp: Decimal
    total_exempt_gifts_gbp: Decimal
    total_pet_gifts_gbp: Decimal
    timeline: tuple[SurvivalYear, ...]
    iht_with_plan_at_horizon_gbp: Decimal
    iht_without_plan_at_horizon_gbp: Decimal
    iht_saved_at_horizon_gbp: Decimal
    net_to_heirs_with_plan_at_horizon_gbp: Decimal
    net_to_heirs_without_plan_at_horizon_gbp: Decimal


@dataclass(frozen=True)
class _EstateContext:
    liabilities: Decimal
    residence: Decimal
    spouse: Decimal
    charity: Decimal
    pension: Decimal
    include_pension: bool
    descendants: bool
    transferred_nrb: Decimal
    transferred_rnrb: Decimal
    existing: tuple[LifetimeGift, ...]


def _evaluate(
    estate: Decimal,
    ctx: _EstateContext,
    made: Sequence[tuple[int, Decimal, Decimal, bool]],
    survival: int,
    with_plan: bool,
) -> tuple[UKIHTResult, Decimal, Decimal]:
    gifts_total = ZERO
    outside = ZERO
    gifts: list[LifetimeGift] = []
    if with_plan:
        for index, amount, exempt, normal in made:
            if index >= survival:
                continue
            # Made at the start of plan year index + 1; death at the end of
            # survival year: (survival - index) years later.
            years = Decimal(survival - index)
            gifts_total += amount
            if years >= PET_WINDOW_YEARS:
                outside += amount
            gifts.append(LifetimeGift(amount, years, exempt, normal))
    for gift in ctx.existing:
        gifts.append(
            LifetimeGift(
                gift.amount_gbp,
                gift.years_before_death + survival,
                gift.annual_exempt_used_gbp,
                gift.normal_expenditure_exempt,
            )
        )
    gross = estate - gifts_total
    liabilities = min(ctx.liabilities, gross)
    net_non_pension = gross - liabilities
    residence = min(ctx.residence, net_non_pension)
    net_estate = net_non_pension + (ctx.pension if ctx.include_pension else ZERO)
    spouse = min(ctx.spouse, net_estate)
    charity = min(ctx.charity, net_estate - spouse)
    result = calculate_uk_iht(
        gross,
        liabilities_gbp=liabilities,
        main_residence_net_value_gbp=residence,
        left_to_direct_descendants=ctx.descendants,
        spouse_exemption_gbp=spouse,
        charity_legacy_gbp=charity,
        unused_dc_pension_gbp=ctx.pension,
        include_pensions_in_estate=ctx.include_pension,
        transferred_nrb_gbp=ctx.transferred_nrb,
        transferred_rnrb_gbp=ctx.transferred_rnrb,
        lifetime_gifts=gifts,
    )
    return result, gifts_total, outside


def model_gifting_plan(
    current_estate_gbp: object,
    horizon_years: object,
    *,
    annual_surplus_income_gift_gbp: object = ZERO,
    annual_exemption_gift_gbp: object = ZERO,
    periodic_pet_gbp: object = ZERO,
    pet_interval_years: object = 1,
    unused_annual_exemption_brought_forward_gbp: object = ZERO,
    existing_lifetime_gifts: Sequence[object] | None = None,
    liabilities_gbp: object = ZERO,
    main_residence_net_value_gbp: object = ZERO,
    left_to_direct_descendants: bool = False,
    spouse_exemption_gbp: object = ZERO,
    charity_legacy_gbp: object = ZERO,
    unused_dc_pension_gbp: object = ZERO,
    include_pensions_in_estate: bool = True,
    transferred_nrb_gbp: object = ZERO,
    transferred_rnrb_gbp: object = ZERO,
) -> GiftingPlanResult:
    """Model a gifting plan over a horizon and compare it with doing nothing.

    Gifts are made at the start of each plan year and death is evaluated at
    the end of each year, so a gift made at the start of plan year 1 is
    exactly 7 years before a death at the end of plan year 7 and is exempt.

    Each plan year applies, in order: the surplus-income gift (exempt as
    normal expenditure out of income), the annual-exemption gift and, every
    pet_interval_years, the periodic PET. The 3,000 pound annual exemption,
    plus up to 3,000 pounds carried forward from the previous year, covers the
    annual-exemption gift first and then the periodic PET; any excess is a
    PET. Gifts are capped at the estate remaining. No growth is assumed.
    existing_lifetime_gifts are gifts already made before the plan starts,
    with years_before_death measured at the plan start.
    """
    estate = _money(current_estate_gbp, "current_estate_gbp")
    horizon = _int(horizon_years, "horizon_years", minimum=1, maximum=100)
    surplus = _money(annual_surplus_income_gift_gbp, "annual_surplus_income_gift_gbp")
    annual_gift = _money(annual_exemption_gift_gbp, "annual_exemption_gift_gbp")
    periodic = _money(periodic_pet_gbp, "periodic_pet_gbp")
    interval = _int(pet_interval_years, "pet_interval_years", minimum=1, maximum=100)
    carry_in = _capped(
        unused_annual_exemption_brought_forward_gbp,
        "unused_annual_exemption_brought_forward_gbp",
        ANNUAL_EXEMPTION,
    )
    existing = tuple(
        _coerce_gift(g, i)
        for i, g in enumerate(_gift_sequence(existing_lifetime_gifts))
    )
    liabilities = _money(liabilities_gbp, "liabilities_gbp")
    residence = _money(main_residence_net_value_gbp, "main_residence_net_value_gbp")
    if liabilities > estate:
        raise EstateIHTInputError("liabilities_gbp must not exceed current_estate_gbp")
    if residence > estate - liabilities:
        raise EstateIHTInputError(
            "main_residence_net_value_gbp must not exceed the net current estate"
        )
    ctx = _EstateContext(
        liabilities=liabilities,
        residence=residence,
        spouse=_money(spouse_exemption_gbp, "spouse_exemption_gbp"),
        charity=_money(charity_legacy_gbp, "charity_legacy_gbp"),
        pension=_money(unused_dc_pension_gbp, "unused_dc_pension_gbp"),
        include_pension=_bool(include_pensions_in_estate, "include_pensions_in_estate"),
        descendants=_bool(left_to_direct_descendants, "left_to_direct_descendants"),
        transferred_nrb=_capped(transferred_nrb_gbp, "transferred_nrb_gbp", NRB),
        transferred_rnrb=_capped(transferred_rnrb_gbp, "transferred_rnrb_gbp", RNRB),
        existing=existing,
    )
    pension_part = ctx.pension if ctx.include_pension else ZERO
    if ctx.spouse + ctx.charity > estate - liabilities + pension_part:
        raise EstateIHTInputError(
            "spouse_exemption_gbp plus charity_legacy_gbp must not exceed the net estate"
        )

    # (year index made, amount, annual exemption used, normal expenditure)
    made: list[tuple[int, Decimal, Decimal, bool]] = []
    planned: list[PlannedGift] = []
    remaining_estate = estate - liabilities

    def take(amount: Decimal) -> Decimal:
        nonlocal remaining_estate
        given = min(amount, remaining_estate)
        remaining_estate -= given
        return given

    for year in range(1, horizon + 1):
        available = ANNUAL_EXEMPTION + carry_in
        used = ZERO

        income_gift = take(surplus)
        if income_gift > ZERO:
            made.append((year - 1, income_gift, ZERO, True))
            planned.append(
                PlannedGift(year, "normal_expenditure", income_gift, income_gift, ZERO)
            )

        exemption_gift = take(annual_gift)
        if exemption_gift > ZERO:
            exempt = min(exemption_gift, available - used)
            used += exempt
            made.append((year - 1, exemption_gift, exempt, False))
            planned.append(
                PlannedGift(
                    year,
                    "annual_exemption",
                    exemption_gift,
                    exempt,
                    exemption_gift - exempt,
                )
            )

        if (year - 1) % interval == 0:
            pet_gift = take(periodic)
            if pet_gift > ZERO:
                exempt = min(pet_gift, available - used)
                used += exempt
                made.append((year - 1, pet_gift, exempt, False))
                planned.append(
                    PlannedGift(
                        year, "periodic_pet", pet_gift, exempt, pet_gift - exempt
                    )
                )

        carry_in = ANNUAL_EXEMPTION - min(used, ANNUAL_EXEMPTION)

    timeline: list[SurvivalYear] = []
    for survival in range(1, horizon + 1):
        plan, gifts_total, outside = _evaluate(estate, ctx, made, survival, True)
        base, _, _ = _evaluate(estate, ctx, made, survival, False)
        timeline.append(
            SurvivalYear(
                survival_years=survival,
                gifts_made_gbp=_penny(gifts_total),
                estate_at_death_gbp=plan.gross_estate_gbp,
                iht_with_plan_gbp=plan.total_iht_payable_gbp,
                iht_without_plan_gbp=base.total_iht_payable_gbp,
                iht_saved_gbp=_penny(
                    base.total_iht_payable_gbp - plan.total_iht_payable_gbp
                ),
                net_to_heirs_with_plan_gbp=plan.net_inheritance_to_heirs_gbp,
                net_to_heirs_without_plan_gbp=base.net_inheritance_to_heirs_gbp,
                gifts_outside_seven_years_gbp=_penny(outside),
            )
        )

    total_gifts = sum((p.amount_gbp for p in planned), ZERO)
    total_exempt = sum((p.exempt_amount_gbp for p in planned), ZERO)
    last = timeline[-1]
    return GiftingPlanResult(
        current_estate_gbp=_penny(estate),
        horizon_years=horizon,
        planned_gifts=tuple(
            PlannedGift(
                p.year,
                p.kind,
                _penny(p.amount_gbp),
                _penny(p.exempt_amount_gbp),
                _penny(p.pet_amount_gbp),
            )
            for p in planned
        ),
        total_gifts_gbp=_penny(total_gifts),
        total_exempt_gifts_gbp=_penny(total_exempt),
        total_pet_gifts_gbp=_penny(total_gifts - total_exempt),
        timeline=tuple(timeline),
        iht_with_plan_at_horizon_gbp=last.iht_with_plan_gbp,
        iht_without_plan_at_horizon_gbp=last.iht_without_plan_gbp,
        iht_saved_at_horizon_gbp=last.iht_saved_gbp,
        net_to_heirs_with_plan_at_horizon_gbp=last.net_to_heirs_with_plan_gbp,
        net_to_heirs_without_plan_at_horizon_gbp=last.net_to_heirs_without_plan_gbp,
    )
