"""UK Gilt vs Taxed Savings Calculator using official Bank of England GLC yields.

Uses BoE IADB zero-coupon gilt spot yields:
- IUDSNZC: 5-year nominal zero-coupon gilt yield (continuously compounded %)
- IUDMNZC: 10-year nominal zero-coupon gilt yield (continuously compounded %)
- IUDSRZC: 5-year real zero-coupon gilt yield (continuously compounded %)
- IUDMRZC: 10-year real zero-coupon gilt yield (continuously compounded %)
- IUDMIZC: 10-year implied inflation (continuously compounded %)

Falls back cleanly to the verified 2026-12-17 Bank of England snapshot from
uk_gilt_yields_daily.parquet when offline or unreachable.
"""

from __future__ import annotations

import csv
import json
import math
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal, InvalidOperation
from io import StringIO
from pathlib import Path

from alpholio.database import number
from alpholio.macro import USER_AGENT, load_macro, offline
from alpholio.uk_tax import DEFAULT_TAX_BAND, parse_tax_band

BOE_GILT_SERIES = ("IUDSNZC", "IUDMNZC", "IUDSRZC", "IUDMRZC", "IUDMIZC")
BOE_GILT_CSV = (
    "https://www.bankofengland.co.uk/boeapps/iadb/fromshowcolumns.asp"
    "?csv.x=yes&Datefrom={start}&Dateto={end}"
    "&SeriesCodes=IUDSNZC,IUDMNZC,IUDSRZC,IUDMRZC,IUDMIZC"
    "&CSVF=TN&UsingCodes=Y&VPD=Y&VFD=N"
)

# Verified official BoE GLC yield curve snapshot (2026-12-17) from
# /workspace/open-data/alpholio/uk_gilt_yields_daily.parquet.
FALLBACK_GILT_SNAPSHOT = {
    "date": "2026-12-17",
    "nominal_zc_5y_pct": "4.6506",
    "nominal_zc_10y_pct": "5.0402",
    "real_zc_5y_pct": "1.3808",
    "real_zc_10y_pct": "1.928",
    "inflation_zc_10y_pct": "3.1122",
    "source": "fallback",
    "fetched_at": None,
}

# HMRC Personal Savings Allowance & savings interest tax rates (GOV.UK).
SAVINGS_TAX_RATE = {
    "basic": Decimal("0.20"),
    "higher": Decimal("0.40"),
    "additional": Decimal("0.45"),
}
PSA_GBP = {
    "basic": Decimal("1000"),
    "higher": Decimal("500"),
    "additional": Decimal("0"),
}

DEFAULT_PRINCIPAL = Decimal("50000")
CACHE_TTL_HOURS = 12


def default_gilt_cache_path(db_path=None):
    if db_path:
        return Path(db_path).expanduser().resolve().parent / "gilt-yields-cache.json"
    return Path("/data/gilt-yields-cache.json")


def _http_get(url, getter=None):
    if getter is not None:
        return getter(url)
    import httpx

    response = httpx.get(
        url,
        headers={"User-Agent": USER_AGENT, "Accept": "text/csv"},
        timeout=20,
        follow_redirects=True,
    )
    response.raise_for_status()
    return response.text


def parse_boe_gilt_csv(text):
    """Parse BoE IADB gilt yield CSV and return the latest complete 5y/10y observation."""
    reader = csv.DictReader(StringIO(text))
    if not reader.fieldnames or "DATE" not in reader.fieldnames:
        raise ValueError("Bank of England gilt CSV is missing DATE column")
    latest = None
    for row in reader:
        raw_day = (row.get("DATE") or "").strip()
        n5 = (row.get("IUDSNZC") or "").strip()
        n10 = (row.get("IUDMNZC") or "").strip()
        if not raw_day or not n5 or not n10:
            continue
        try:
            day = datetime.strptime(raw_day, "%d %b %Y").date()
        except ValueError:
            try:
                day = date.fromisoformat(raw_day)
            except ValueError:
                continue
        try:
            d5 = Decimal(n5)
            d10 = Decimal(n10)
        except InvalidOperation:
            continue
        if not (d5.is_finite() and d10.is_finite()):
            continue
        r5 = (row.get("IUDSRZC") or "").strip()
        r10 = (row.get("IUDMRZC") or "").strip()
        inf10 = (row.get("IUDMIZC") or "").strip()
        item = {
            "date": day.isoformat(),
            "nominal_zc_5y_pct": number(d5),
            "nominal_zc_10y_pct": number(d10),
            "real_zc_5y_pct": number(Decimal(r5)) if r5 else None,
            "real_zc_10y_pct": number(Decimal(r10)) if r10 else None,
            "inflation_zc_10y_pct": number(Decimal(inf10)) if inf10 else None,
            "source": "boe",
            "fetched_at": datetime.now(UTC).isoformat(timespec="seconds"),
        }
        if latest is None or item["date"] >= latest["date"]:
            latest = item
    if latest is None:
        raise ValueError("Bank of England gilt CSV had no valid 5y/10y rows")
    return latest


def _is_fresh(payload):
    fetched = payload.get("fetched_at")
    if not fetched:
        return False
    try:
        ts = datetime.fromisoformat(fetched)
        if ts.tzinfo is None:
            ts = ts.replace(tzinfo=UTC)
        return (datetime.now(UTC) - ts) < timedelta(hours=CACHE_TTL_HOURS)
    except ValueError:
        return False


def load_gilt_yields(*, cache_path=None, live=True, getter=None, today=None):
    """Load latest BoE 5y/10y gilt yields from cache, live BoE IADB, or verified fallback."""
    cache_file = Path(cache_path) if cache_path else None
    cached = None
    if cache_file and cache_file.is_file():
        try:
            cached = json.loads(cache_file.read_text())
            if cached.get("nominal_zc_5y_pct") and cached.get("nominal_zc_10y_pct"):
                if not live or _is_fresh(cached):
                    out = dict(cached)
                    if out.get("source") == "boe":
                        out["source"] = "cache"
                    return out
        except (OSError, json.JSONDecodeError, ValueError):
            cached = None

    if live and (not offline() or getter is not None):
        try:
            today = today or date.today()
            start = (today - timedelta(days=45)).strftime("%d/%b/%Y")
            end = today.strftime("%d/%b/%Y")
            url = BOE_GILT_CSV.format(start=start, end=end)
            payload = parse_boe_gilt_csv(_http_get(url, getter=getter))
            if cache_file:
                try:
                    cache_file.parent.mkdir(parents=True, exist_ok=True)
                    cache_file.write_text(json.dumps(payload, indent=2, sort_keys=True))
                except OSError:
                    pass
            return payload
        except Exception:
            pass

    if cached and cached.get("nominal_zc_5y_pct") and cached.get("nominal_zc_10y_pct"):
        out = dict(cached)
        out["source"] = "cache"
        return out
    return dict(FALLBACK_GILT_SNAPSHOT)


def _parse_positive_decimal(value, default, *, name, minimum=Decimal("0"), maximum=Decimal("100000000")):
    if value in (None, ""):
        return default
    try:
        dec = value if isinstance(value, Decimal) else Decimal(str(value).strip())
    except InvalidOperation:
        raise ValueError(f"Invalid {name}") from None
    if not dec.is_finite() or dec < minimum or dec > maximum:
        raise ValueError(f"{name} out of range")
    return dec


def _parse_bool(value, default=False):
    if value in (None, ""):
        return default
    if isinstance(value, bool):
        return value
    text = str(value).strip().lower()
    if text in {"1", "true", "yes", "on"}:
        return True
    if text in {"0", "false", "no", "off"}:
        return False
    raise ValueError("Invalid psa_used flag")


def _r(value, places=4):
    return number(Decimal(f"{value:.{places}f}"))


def _savings(principal, rate, years, tax_rate, psa):
    balance, tax_paid = principal, 0.0
    for _ in range(years):
        interest = balance * rate
        tax = tax_rate * max(interest - psa, 0.0)
        balance += interest - tax
        tax_paid += tax
    return balance, tax_paid


def _tax_equivalent_rate(gilt_eff, tax_rate, psa, principal, years):
    """Match terminal wealth, including the fixed annual allowance."""
    if gilt_eff <= 0:
        return gilt_eff
    low, high = gilt_eff, gilt_eff / (1.0 - tax_rate)
    target = principal * (1.0 + gilt_eff) ** years
    for _ in range(60):
        mid = (low + high) / 2
        balance, _ = _savings(principal, mid, years, tax_rate, psa)
        if balance < target:
            low = mid
        else:
            high = mid
    return (low + high) / 2


def gilt_comparison(
    *,
    principal=DEFAULT_PRINCIPAL,
    tax_band=DEFAULT_TAX_BAND,
    savings_rate_pct=None,
    psa_used=False,
    macro=None,
    gilt_yields=None,
    gilt_cache_path=None,
    live_gilts=True,
):
    """Compare CGT-exempt UK zero-coupon gilts (5y & 10y) against taxed cash savings."""
    band = parse_tax_band(tax_band)
    amount = _parse_positive_decimal(
        principal, DEFAULT_PRINCIPAL, name="principal",
        minimum=Decimal("1"), maximum=Decimal("100000000"),
    )
    psa_already_used = _parse_bool(psa_used, default=False)
    macro = macro if macro is not None else load_macro()
    yields = gilt_yields if gilt_yields is not None else load_gilt_yields(
        cache_path=gilt_cache_path, live=live_gilts
    )

    bank_rate_days = macro.get("bank_rate") or {}
    latest_bank_day = max(bank_rate_days) if bank_rate_days else None
    boe_bank_rate_pct = bank_rate_days[latest_bank_day] if latest_bank_day else Decimal("4.0")
    if savings_rate_pct in (None, ""):
        cash_rate_pct = boe_bank_rate_pct
        cash_rate_source = "boe_bank_rate"
    else:
        cash_rate_pct = _parse_positive_decimal(
            savings_rate_pct, boe_bank_rate_pct, name="savings_rate_pct",
            minimum=Decimal("0"), maximum=Decimal("25"),
        )
        cash_rate_source = "custom"

    cpih_annual = macro.get("cpih_annual") or {}
    infl_month = macro.get("inflation_as_of") or (max(cpih_annual) if cpih_annual else None)
    infl_yoy_pct = float(cpih_annual.get(infl_month, Decimal("0"))) if infl_month else 0.0
    infl_yoy = infl_yoy_pct / 100.0

    tax_rate = float(SAVINGS_TAX_RATE[band])
    band_psa = float(PSA_GBP[band])
    effective_psa = 0.0 if psa_already_used else band_psa
    p = float(amount)
    cash_rate = float(cash_rate_pct) / 100.0

    horizons = []
    for years, nom_key, real_key in (
        (5, "nominal_zc_5y_pct", "real_zc_5y_pct"),
        (10, "nominal_zc_10y_pct", "real_zc_10y_pct"),
    ):
        y_cc = float(yields[nom_key]) / 100.0
        gilt_eff = math.exp(y_cc) - 1.0
        gilt_terminal = p * math.exp(y_cc * years)

        w_sav, tax_paid = _savings(p, cash_rate, years, tax_rate, effective_psa)
        w_sav_marg = p * ((1.0 + cash_rate * (1.0 - tax_rate)) ** years)

        sav_net_ann = (w_sav / p) ** (1.0 / years) - 1.0
        sav_marg_ann = cash_rate * (1.0 - tax_rate)
        gilt_net_ann = (gilt_terminal / p) ** (1.0 / years) - 1.0

        sav_real_ann = (1.0 + sav_net_ann) / (1.0 + infl_yoy) - 1.0
        gilt_real_ann = (1.0 + gilt_net_ann) / (1.0 + infl_yoy) - 1.0
        sav_marg_real_ann = (1.0 + sav_marg_ann) / (1.0 + infl_yoy) - 1.0

        tax_eq_rate = _tax_equivalent_rate(gilt_eff, tax_rate, effective_psa, p, years)
        tax_eq_marginal = gilt_eff / (1.0 - tax_rate) if tax_rate < 1.0 else gilt_eff

        horizons.append(dict(
            horizon_years=years,
            gilt_nominal_zc_pct=_r(y_cc * 100.0, 4),
            gilt_effective_yield_pct=_r(gilt_eff * 100.0, 4),
            gilt_real_zc_pct=yields.get(real_key),
            savings_gross_rate_pct=_r(cash_rate * 100.0, 4),
            savings_after_tax_yield_pct=_r(sav_net_ann * 100.0, 4),
            savings_marginal_after_tax_pct=_r(sav_marg_ann * 100.0, 4),
            tax_equivalent_savings_rate_pct=_r(tax_eq_rate * 100.0, 8),
            tax_equivalent_marginal_rate_pct=_r(tax_eq_marginal * 100.0, 4),
            gilt_terminal_gbp=_r(gilt_terminal, 2),
            savings_terminal_gbp=_r(w_sav, 2),
            savings_terminal_psa_used_gbp=_r(w_sav_marg, 2),
            savings_tax_paid_gbp=_r(tax_paid, 2),
            advantage_gbp=_r(gilt_terminal - w_sav, 2),
            advantage_psa_used_gbp=_r(gilt_terminal - w_sav_marg, 2),
            gilt_net_real_pct=_r(gilt_real_ann * 100.0, 4),
            savings_net_real_pct=_r(sav_real_ann * 100.0, 4),
            real_advantage_bps=_r((gilt_real_ann - sav_real_ann) * 10000.0, 1),
            real_advantage_psa_used_bps=_r((gilt_real_ann - sav_marg_real_ann) * 10000.0, 1),
        ))

    return dict(
        principal_gbp=_r(p, 2),
        tax_band=band,
        savings_tax_rate_pct=_r(tax_rate * 100.0, 2),
        psa_gbp=_r(band_psa, 2),
        effective_psa_gbp=_r(effective_psa, 2),
        psa_used=psa_already_used,
        savings_rate_pct=_r(cash_rate * 100.0, 4),
        savings_rate_source=cash_rate_source,
        boe_bank_rate_pct=number(boe_bank_rate_pct),
        bank_rate_as_of=macro.get("bank_rate_as_of"),
        gilt_yield_date=yields.get("date"),
        gilt_yield_source=yields.get("source") or "fallback",
        inflation_as_of=infl_month,
        inflation_yoy_pct=_r(infl_yoy_pct, 2),
        horizons=horizons,
        assumptions=(
            "BoE GLC zero-coupon spot yields are continuously compounded and converted to annual "
            "effective via exp(y) - 1. UK gilts held to maturity are exempt from CGT under TCGA "
            "1992 s.115 (low-coupon gilts pay small taxable coupons, so zero-coupon is an upper "
            "bound; price risk applies if sold before maturity)."
        ),
    )
