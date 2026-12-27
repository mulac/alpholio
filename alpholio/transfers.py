"""Cross-provider internal-transfer deduplication for Alpholio.

Matches ledger rows stored in ``events`` + ``event_details`` and proposes
1-to-1 pairs between a Monzo leg and a broker leg (Trading 212 or Interactive
Brokers), or between two Monzo accounts.

Design summary
--------------
* Candidates are generated per (outflow, inflow) pair behind hard gates:
  opposite signs, different accounts, posted status, eligible flow types, a
  directional business-day window (settlement lag ``0..+3`` business days, with
  a one-business-day posting-skew allowance for card top-ups) and an amount
  rule (exact GBP, fee tolerance, or FX tolerance).
* Each candidate gets a score from amount agreement, settlement lag and
  counterparty/reference evidence, and a tier: ``exact_match`` or
  ``probable_match``.
* Pairs are chosen by a minimum-cost assignment (Jonker-Volgenant shortest
  augmenting path) that prioritises exact matches, then cardinality and score, so
  two identical same-day transfers pair 1-to-1 and an early greedy choice can
  never block a better global assignment.
* Manual overrides (force a pair, forbid a pair, lock a row as external) are
  applied before automatic matching and are never overridden by it.
* Only ``exact_match`` pairs are applied automatically. ``probable_match``
  pairs are suggestions for review; confirming one is a manual force.
* Portfolio boundary: when Monzo cash is inside the portfolio, both legs of an
  internal transfer are removed from external cash flow. When the boundary is
  broker-only, the broker leg stays as the external contribution and the Monzo
  leg is ignored, matching Alpholio's current "broker deposits are the funding
  source" rule.
"""

from __future__ import annotations

import re
from bisect import bisect_left, bisect_right
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from decimal import Decimal, InvalidOperation
from enum import Enum
from zoneinfo import ZoneInfo

from alpholio.database import number

__all__ = [
    "BANK_PROVIDERS",
    "BROKER_PROVIDERS",
    "DEFAULT_MAX_LAG_BUSINESS_DAYS",
    "LONDON",
    "MATCH_TYPES",
    "TransferError",
    "UK_BANK_HOLIDAYS",
    "WINDOW_DAYS",
    "annotate_ledger",
    "detect_transfers",
    "ensure_cashflow_ids",
    "is_pot_movement",
    "ledger_flow_from_row",
    "match_pairs",
    "Boundary",
    "Confidence",
    "DedupResult",
    "ExternalFlow",
    "LedgerFlow",
    "Match",
    "MatchConfig",
    "Overrides",
    "PairOverride",
    "Unmatched",
    "business_days_between",
    "deduplicate",
    "external_cash_flows",
    "net_external",
    "xirr",
]

LONDON = ZoneInfo("Europe/London")
BASE = "GBP"

BANK_PROVIDERS = frozenset({"monzo"})
BROKER_PROVIDERS = frozenset({"trading212", "ibkr"})

# England & Wales bank holidays. Extend yearly; unknown years fall back to
# weekends only, which can only make the window stricter, never looser.
UK_BANK_HOLIDAYS: frozenset[date] = frozenset(
    date.fromisoformat(d)
    for d in (
        "2024-01-01", "2024-03-29", "2024-04-01", "2024-05-06", "2024-05-27",
        "2024-08-26", "2024-12-25", "2024-12-26",
        "2025-01-01", "2025-04-18", "2025-04-21", "2025-05-05", "2025-05-26",
        "2025-08-25", "2025-12-25", "2025-12-26",
        "2026-01-01", "2026-04-03", "2026-04-06", "2026-05-04", "2026-05-25",
        "2026-08-31", "2026-12-25", "2026-12-28",
        "2027-01-01", "2027-03-26", "2027-03-29", "2027-05-03", "2027-05-31",
        "2027-08-30", "2027-12-27", "2027-12-28",
        "2028-01-03", "2028-04-14", "2028-04-17", "2028-05-01", "2028-05-29",
        "2028-08-28", "2028-12-25", "2028-12-26",
    )
)


class Confidence(str, Enum):
    EXACT = "exact_match"
    PROBABLE = "probable_match"
    UNMATCHED = "unmatched"
    MANUAL = "manual_match"


class Boundary(str, Enum):
    """Which accounts count as inside the portfolio for external cash flow."""

    CONSOLIDATED = "consolidated"  # Monzo cash + Trading 212 + IBKR
    BROKERS_ONLY = "brokers_only"  # Trading 212 + IBKR (Alpholio default today)


# --------------------------------------------------------------------------- #
# Inputs
# --------------------------------------------------------------------------- #


def _dec(value: object) -> Decimal | None:
    if value is None or value == "":
        return None
    if isinstance(value, Decimal):
        return value
    try:
        return Decimal(str(value))
    except (InvalidOperation, ValueError):
        raise ValueError(f"not a decimal amount: {value!r}") from None


@dataclass(frozen=True)
class LedgerFlow:
    """One ledger row, provider-agnostic.

    ``amount`` is signed in ``currency``: negative leaves the account.
    ``amount_base`` is the signed GBP value when known (Alpholio stores
    ``fx_to_base`` on the row); for GBP rows it defaults to ``amount``.
    """

    id: str
    provider: str
    label: str
    occurred_at: datetime
    amount: Decimal
    currency: str = BASE
    amount_base: Decimal | None = None
    flow_type: str = "other"
    kind: str = ""
    status: str = "posted"
    description: str | None = None
    counterparty: str | None = None
    reference: str | None = None
    scheme: str | None = None
    category: str | None = None
    metadata: Mapping[str, str] = field(default_factory=dict)
    fee_base: Decimal | None = None  # explicit fee charged on this leg, GBP
    excluded: bool = False  # Alpholio event_details.excluded

    def __post_init__(self) -> None:
        if self.occurred_at.tzinfo is None:
            raise ValueError(f"{self.id}: occurred_at must be timezone-aware")
        object.__setattr__(self, "amount", _dec(self.amount))
        base = _dec(self.amount_base)
        if base is None and self.currency == BASE:
            base = self.amount
        object.__setattr__(self, "amount_base", base)
        object.__setattr__(self, "fee_base", _dec(self.fee_base))

    @property
    def account(self) -> tuple[str, str]:
        return (self.provider, self.label)

    @property
    def day(self) -> date:
        return self.occurred_at.astimezone(LONDON).date()

    @property
    def text(self) -> str:
        parts = [self.description, self.counterparty, self.reference, self.category]
        parts.extend(str(v) for v in self.metadata.values())
        return " ".join(p for p in parts if p).lower()


@dataclass(frozen=True)
class PairOverride:
    left: str
    right: str
    note: str | None = None


@dataclass(frozen=True)
class Overrides:
    """Manual hooks. Ids are ``LedgerFlow.id`` values and must be unique."""

    forced: tuple[PairOverride, ...] = ()
    forbidden: tuple[PairOverride, ...] = ()
    locked_external: frozenset[str] = frozenset()


@dataclass(frozen=True)
class MatchConfig:
    max_lag_business_days: int = 3
    posting_skew_business_days: int = 1
    fee_abs_tolerance: Decimal = Decimal("5.00")
    fee_rel_tolerance: Decimal = Decimal("0.03")
    fx_rel_tolerance: Decimal = Decimal("0.015")
    fx_abs_tolerance: Decimal = Decimal("1.00")
    exact_threshold: int = 80
    probable_threshold: int = 50
    holidays: frozenset[date] = UK_BANK_HOLIDAYS


# --------------------------------------------------------------------------- #
# Outputs
# --------------------------------------------------------------------------- #


@dataclass(frozen=True)
class Match:
    pair_id: str
    outflow_id: str
    inflow_id: str
    tier: Confidence
    score: int
    amount_gbp: Decimal  # GBP moved, magnitude of the outflow leg
    lag_business_days: int
    reasons: tuple[str, ...]
    applied: bool  # True when the pair is removed from external cash flow


@dataclass(frozen=True)
class Unmatched:
    flow_id: str
    tier: Confidence
    reason: str
    best_candidate: str | None = None
    best_score: int | None = None


@dataclass(frozen=True)
class DedupResult:
    matches: tuple[Match, ...]
    unmatched: tuple[Unmatched, ...]
    audit: tuple[str, ...]

    @property
    def applied_pairs(self) -> tuple[Match, ...]:
        return tuple(m for m in self.matches if m.applied)

    @property
    def review_pairs(self) -> tuple[Match, ...]:
        return tuple(m for m in self.matches if not m.applied)


@dataclass(frozen=True)
class ExternalFlow:
    day: date
    amount_gbp: Decimal  # positive = money entering the portfolio boundary
    flow_id: str
    provider: str
    flow_type: str


# --------------------------------------------------------------------------- #
# Calendar
# --------------------------------------------------------------------------- #


def _is_business_day(day: date, holidays: frozenset[date]) -> bool:
    return day.weekday() < 5 and day not in holidays


def business_days_between(
    start: date, end: date, holidays: frozenset[date] = UK_BANK_HOLIDAYS
) -> int:
    """Signed count of business days in (start, end]; 0 on the same day.

    Friday -> Monday is 1. Thursday before Good Friday -> Tuesday is 1.
    """
    if start == end:
        return 0
    lo, hi = (start, end) if end > start else (end, start)
    count = 0
    day = lo
    while day < hi:
        day += timedelta(days=1)
        if _is_business_day(day, holidays):
            count += 1
    return count if end > start else -count


# --------------------------------------------------------------------------- #
# Classification helpers
# --------------------------------------------------------------------------- #

_T212 = re.compile(r"trading\s*212|\bt212\b|trading212")
_IBKR = re.compile(r"interactive\s*brokers|\bibkr\b|\bib\s*uk\b")
_IBKR_BANK = re.compile(
    r"citi\s*bank|citibank|jp\s*morgan|j\.p\.\s*morgan|jpmorgan|jpm\s*chase"
)
_TRUELAYER = re.compile(r"true\s*layer")
_CARD_TOPUP = re.compile(r"top[\s-]*up|card\s*payment|debit\s*card")

MATCHABLE_TYPES = frozenset(
    {"deposit", "withdrawal", "transfer", "internal_transfer", "spending"}
)
NON_CASH_TYPES = frozenset({"buy", "sell", "fx", "corporate_action"})


def is_pot_movement(flow: LedgerFlow) -> bool:
    if flow.provider != "monzo":
        return False
    if flow.kind == "pot_transfer" or flow.scheme == "uk_pot":
        return True
    return bool(flow.metadata.get("pot_id"))


def _broker_evidence(bank: LedgerFlow, broker_provider: str) -> tuple[str, int]:
    """Counterparty/reference evidence on the Monzo leg about the broker."""
    text = bank.text
    if broker_provider == "trading212":
        if _T212.search(text):
            return "counterparty_trading212", 30
        if _TRUELAYER.search(text):
            return "open_banking_truelayer", 15
        if bank.scheme == "mastercard" or _CARD_TOPUP.search(text):
            return "card_topup", 10
        return "no_counterparty_evidence", 0
    if broker_provider == "ibkr":
        if _IBKR.search(text):
            return "counterparty_ibkr", 30
        if _IBKR_BANK.search(text):
            return "ibkr_client_money_bank", 20
        return "no_counterparty_evidence", 0
    return "no_counterparty_evidence", 0


def _contradicts(bank: LedgerFlow, broker_provider: str) -> bool:
    text = bank.text
    if broker_provider == "trading212":
        return bool(_IBKR.search(text)) and not _T212.search(text)
    if broker_provider == "ibkr":
        return bool(_T212.search(text)) and not _IBKR.search(text)
    return False


def _eligible(flow: LedgerFlow) -> tuple[bool, str]:
    if flow.status != "posted":
        return False, f"status_{flow.status}"
    if flow.amount_base is None:
        return False, "missing_gbp_value"
    if flow.amount_base == 0:
        return False, "zero_amount"
    if flow.flow_type in NON_CASH_TYPES:
        return False, f"non_cash_{flow.flow_type}"
    if flow.flow_type not in MATCHABLE_TYPES:
        return False, f"flow_type_{flow.flow_type}"
    return True, "eligible"


# --------------------------------------------------------------------------- #
# Candidate scoring
# --------------------------------------------------------------------------- #


@dataclass(frozen=True)
class _Candidate:
    out: LedgerFlow
    inn: LedgerFlow
    tier: Confidence
    score: int
    lag: int
    reasons: tuple[str, ...]


def _amount_rule(
    out: LedgerFlow, inn: LedgerFlow, bank: LedgerFlow | None, cfg: MatchConfig
) -> tuple[str, int, str] | None:
    """Return (kind, points, reason) or None if the amounts cannot agree."""
    a_out = abs(out.amount_base or Decimal(0))
    a_in = abs(inn.amount_base or Decimal(0))
    if out.currency == BASE and inn.currency == BASE:
        if a_out == a_in:
            return "exact", 40, "amount_exact_gbp"
        diff = a_out - a_in  # positive when the sender paid more than arrived
        fee = (bank.fee_base if bank is not None else None) or Decimal(0)
        tolerance = max(cfg.fee_abs_tolerance, cfg.fee_rel_tolerance * a_out)
        if fee and abs(diff - fee) <= Decimal("0.01"):
            return "fee", 25, f"amount_fee_explained_{fee}"
        if Decimal(0) < diff <= tolerance:
            return "fee", 15, f"amount_short_by_{diff}_within_fee_tolerance"
        return None
    scale = max(a_out, a_in)
    tolerance = max(cfg.fx_abs_tolerance, cfg.fx_rel_tolerance * scale)
    diff = abs(a_out - a_in)
    if diff <= tolerance:
        return "fx", 20, f"amount_fx_within_tolerance_{diff}"
    return None


def _candidate(out: LedgerFlow, inn: LedgerFlow, cfg: MatchConfig) -> _Candidate | str:
    """Score one ordered pair, or return a rejection reason."""
    if out.account == inn.account:
        return "same_account"
    providers = {out.provider, inn.provider}
    bank: LedgerFlow | None = None
    broker: LedgerFlow | None = None
    if providers & BANK_PROVIDERS and providers & BROKER_PROVIDERS:
        bank = out if out.provider in BANK_PROVIDERS else inn
        broker = inn if bank is out else out
        if _contradicts(bank, broker.provider):
            return "counterparty_names_other_broker"
    elif providers <= BANK_PROVIDERS:
        pass  # two Monzo accounts, e.g. personal and joint
    else:
        return "not_a_bank_broker_pair"

    lag = business_days_between(out.day, inn.day, cfg.holidays)
    if lag > cfg.max_lag_business_days:
        return "outside_settlement_window"
    if lag < -cfg.posting_skew_business_days:
        return "inflow_precedes_outflow"

    amount = _amount_rule(out, inn, bank, cfg)
    if amount is None:
        return "amount_mismatch"
    amount_kind, amount_points, amount_reason = amount

    reasons = [amount_reason]
    score = amount_points

    if lag < 0:
        lag_points = 5
        reasons.append("posting_skew_inflow_first")
    else:
        lag_points = {0: 20, 1: 17, 2: 13, 3: 9}.get(lag, 5)
        reasons.append(f"lag_{lag}_business_days")
    score += lag_points

    strong_evidence = False
    if bank is not None and broker is not None:
        label, evidence_points = _broker_evidence(bank, broker.provider)
        reasons.append(label)
        strong_evidence = evidence_points >= 20
        if broker.flow_type in {"deposit", "withdrawal", "transfer"}:
            evidence_points += 10
            reasons.append(f"broker_leg_{broker.flow_type}")
    else:
        evidence_points = 10
        reasons.append("monzo_to_monzo")
    score += evidence_points

    exact = amount_kind == "exact" and lag >= 0 and (strong_evidence or bank is None)
    if exact and score >= cfg.exact_threshold:
        tier = Confidence.EXACT
    elif score >= cfg.probable_threshold:
        tier = Confidence.PROBABLE
    else:
        return "below_probable_threshold"
    return _Candidate(out, inn, tier, score, lag, tuple(reasons))


# --------------------------------------------------------------------------- #
# Minimum-cost assignment (Jonker-Volgenant shortest augmenting path)
# --------------------------------------------------------------------------- #

_INF = float("inf")


def _assign(cost: list[list[float]]) -> list[int]:
    """Minimum-cost assignment of rows to columns, rows <= columns."""
    n = len(cost)
    if n == 0:
        return []
    m = len(cost[0])
    u = [0.0] * (n + 1)
    v = [0.0] * (m + 1)
    p = [0] * (m + 1)  # column -> row (1-based), 0 = free
    way = [0] * (m + 1)
    for i in range(1, n + 1):
        p[0] = i
        j0 = 0
        minv = [_INF] * (m + 1)
        used = [False] * (m + 1)
        while True:
            used[j0] = True
            i0 = p[j0]
            delta = _INF
            j1 = -1
            for j in range(1, m + 1):
                if used[j]:
                    continue
                cur = cost[i0 - 1][j - 1] - u[i0] - v[j]
                if cur < minv[j]:
                    minv[j] = cur
                    way[j] = j0
                if minv[j] < delta:
                    delta = minv[j]
                    j1 = j
            for j in range(m + 1):
                if used[j]:
                    u[p[j]] += delta
                    v[j] -= delta
                else:
                    minv[j] -= delta
            j0 = j1
            if p[j0] == 0:
                break
        while True:
            j1 = way[j0]
            p[j0] = p[j1]
            j0 = j1
            if j0 == 0:
                break
    result = [-1] * n
    for j in range(1, m + 1):
        if p[j] != 0:
            result[p[j] - 1] = j - 1
    return result


def _components(outs, inns, candidates):
    """Only legs connected by feasible edges can compete for a match."""
    neighbors = {}
    for left, right in candidates:
        neighbors.setdefault(left, set()).add(right)
        neighbors.setdefault(right, set()).add(left)
    order = {leg.id: i for i, leg in enumerate((*outs, *inns))}
    for out in outs:
        if out.id not in neighbors:
            continue
        group = set()
        stack = [out.id]
        while stack:
            key = stack.pop()
            if key not in group:
                group.add(key)
                stack.extend(neighbors.pop(key))
        indices = sorted(order[key] for key in group)
        yield ([outs[i] for i in indices if i < len(outs)],
               [inns[i - len(outs)] for i in indices if i >= len(outs)])


def _solve(
    outs: Sequence[LedgerFlow],
    inns: Sequence[LedgerFlow],
    candidates: Mapping[tuple[str, str], _Candidate],
) -> list[_Candidate]:
    """Maximise exact count, then total pair count, then total score."""
    if not outs or not inns or not candidates:
        return []
    rows, cols = list(outs), list(inns)
    transposed = len(rows) > len(cols)
    if transposed:
        rows, cols = cols, rows
    # One extra exact match outweighs every possible review-only edge.
    # A single edge scores at most 100 points.
    pair_weight = len(rows) * 100 + 1
    exact_weight = (len(rows) + 1) * pair_weight
    cost: list[list[float]] = []
    for r in rows:
        line: list[float] = []
        for c in cols:
            key = (c.id, r.id) if transposed else (r.id, c.id)
            cand = candidates.get(key)
            if cand is None:
                line.append(_INF)
            else:
                bonus = exact_weight if cand.tier is Confidence.EXACT else 0
                line.append(-(bonus + pair_weight + cand.score))
        line.extend([0.0] * len(rows))  # dummy columns: leave unmatched
        cost.append(line)
    assignment = _assign(cost)
    chosen: list[_Candidate] = []
    for i, j in enumerate(assignment):
        if j < 0 or j >= len(cols):
            continue
        r, c = rows[i], cols[j]
        key = (c.id, r.id) if transposed else (r.id, c.id)
        cand = candidates.get(key)
        if cand is not None:
            chosen.append(cand)
    return chosen


# --------------------------------------------------------------------------- #
# Main entry point
# --------------------------------------------------------------------------- #


def _pair_id(a: LedgerFlow, b: LedgerFlow) -> str:
    left, right = sorted((a, b), key=lambda f: (f.provider, f.label, f.id))
    return (
        f"{left.provider}:{left.label}:{left.id}|"
        f"{right.provider}:{right.label}:{right.id}"
    )


def deduplicate(
    flows: Iterable[LedgerFlow],
    *,
    overrides: Overrides | None = None,
    config: MatchConfig | None = None,
) -> DedupResult:
    """Find cross-provider internal transfers. Pure and deterministic."""
    cfg = config or MatchConfig()
    ov = overrides or Overrides()
    rows = list(flows)
    by_id: dict[str, LedgerFlow] = {}
    for f in rows:
        if f.id in by_id:
            raise ValueError(f"duplicate flow id {f.id!r}; ids must be unique")
        by_id[f.id] = f

    audit: list[str] = []
    unmatched: dict[str, Unmatched] = {}
    used: set[str] = set()
    matches: list[Match] = []

    eligible: list[LedgerFlow] = []
    for f in sorted(rows, key=lambda f: (f.day, f.provider, f.label, f.id)):
        if is_pot_movement(f):
            unmatched[f.id] = Unmatched(f.id, Confidence.UNMATCHED, "monzo_pot_internal")
            audit.append(f"{f.id}: skipped, Monzo pot movement (internal to Monzo)")
            continue
        ok, why = _eligible(f)
        if not ok:
            unmatched[f.id] = Unmatched(f.id, Confidence.UNMATCHED, why)
            continue
        if f.id in ov.locked_external:
            unmatched[f.id] = Unmatched(
                f.id, Confidence.UNMATCHED, "manual_locked_external"
            )
            audit.append(f"{f.id}: locked as external by user")
            continue
        eligible.append(f)

    for pair in ov.forced:
        a, b = by_id.get(pair.left), by_id.get(pair.right)
        if a is None or b is None:
            audit.append(f"forced {pair.left}<->{pair.right}: ignored, unknown id")
            continue
        if a.id in used or b.id in used:
            audit.append(f"forced {pair.left}<->{pair.right}: ignored, leg already paired")
            continue
        if a.account == b.account or (a.amount_base or 0) * (b.amount_base or 0) >= 0:
            audit.append(
                f"forced {pair.left}<->{pair.right}: rejected, needs opposite signs"
                " in different accounts"
            )
            continue
        out, inn = (a, b) if (a.amount_base or 0) < 0 else (b, a)
        lag = business_days_between(out.day, inn.day, cfg.holidays)
        note = (pair.note,) if pair.note else ()
        matches.append(
            Match(
                _pair_id(a, b),
                out.id,
                inn.id,
                Confidence.MANUAL,
                100,
                abs(out.amount_base or Decimal(0)),
                lag,
                ("manual_force",) + note,
                True,
            )
        )
        used.update({a.id, b.id})
        audit.append(f"forced {out.id}->{inn.id}: manual_match")

    forbidden = {frozenset((p.left, p.right)) for p in ov.forbidden}

    pool = [f for f in eligible if f.id not in used]
    outs = [f for f in pool if (f.amount_base or 0) < 0]
    inns = [f for f in pool if (f.amount_base or 0) > 0]

    candidates: dict[tuple[str, str], _Candidate] = {}
    rejected: dict[str, set[str]] = {}
    best: dict[str, tuple[int, str]] = {}
    # Cumulative ranks preserve (start, end] even across holiday weekends.
    rank: dict[date, int] = {}
    previous = None
    for leg in pool:
        day = leg.day
        if day not in rank:
            rank[day] = (0 if previous is None else rank[previous] +
                         business_days_between(previous, day, cfg.holidays))
            previous = day
    incoming = [rank[leg.day] for leg in inns]
    for out in outs:
        start = bisect_left(incoming, rank[out.day] - cfg.posting_skew_business_days)
        stop = bisect_right(incoming, rank[out.day] + cfg.max_lag_business_days)
        for inn in inns[start:stop]:
            if frozenset((out.id, inn.id)) in forbidden:
                result = "manual_forbidden"
            else:
                result = _candidate(out, inn, cfg)
            if isinstance(result, str):
                if result not in {"same_account", "not_a_bank_broker_pair"}:
                    rejected.setdefault(out.id, set()).add(result)
                    rejected.setdefault(inn.id, set()).add(result)
                continue
            candidates[(out.id, inn.id)] = result
            for me, other in ((out.id, inn.id), (inn.id, out.id)):
                if me not in best or result.score > best[me][0]:
                    best[me] = (result.score, other)

    groups = _components(outs, inns, candidates)
    for cand in (c for left, right in groups for c in _solve(left, right, candidates)):
        applied = cand.tier is Confidence.EXACT
        matches.append(
            Match(
                _pair_id(cand.out, cand.inn),
                cand.out.id,
                cand.inn.id,
                cand.tier,
                cand.score,
                abs(cand.out.amount_base or Decimal(0)),
                cand.lag,
                cand.reasons,
                applied,
            )
        )
        used.update({cand.out.id, cand.inn.id})
        audit.append(
            f"{cand.out.id}->{cand.inn.id}: {cand.tier.value} score={cand.score} "
            f"lag={cand.lag}bd {'applied' if applied else 'review'} "
            f"[{', '.join(cand.reasons)}]"
        )

    for f in pool:
        if f.id in used:
            continue
        why = "no_candidate"
        if f.id in best:
            why = "candidate_taken_by_better_global_assignment"
        elif f.id in rejected:
            why = "rejected:" + ",".join(sorted(rejected[f.id]))
        best_score: int | None = None
        best_other: str | None = None
        if f.id in best:
            best_score, best_other = best[f.id]
        unmatched[f.id] = Unmatched(f.id, Confidence.UNMATCHED, why, best_other, best_score)
        audit.append(f"{f.id}: unmatched ({why})")

    matches.sort(key=lambda m: (by_id[m.outflow_id].day, m.pair_id))
    return DedupResult(
        tuple(matches),
        tuple(unmatched[k] for k in sorted(unmatched)),
        tuple(audit),
    )


# --------------------------------------------------------------------------- #
# External cash flow and XIRR
# --------------------------------------------------------------------------- #


def external_cash_flows(
    flows: Iterable[LedgerFlow],
    result: DedupResult,
    *,
    boundary: Boundary = Boundary.CONSOLIDATED,
) -> tuple[ExternalFlow, ...]:
    """Portfolio-level external cash flows after removing internal transfers.

    Sign convention: positive = money entering the boundary from outside.
    """
    rows = list(flows)
    internal: set[str] = set()
    for m in result.applied_pairs:
        internal.update({m.outflow_id, m.inflow_id})
    pot_ids = {u.flow_id for u in result.unmatched if u.reason == "monzo_pot_internal"}

    out: list[ExternalFlow] = []
    for f in rows:
        if f.status != "posted" or f.excluded or f.amount_base is None:
            continue
        if f.id in pot_ids:
            continue
        if f.id in internal and not (
            boundary is Boundary.BROKERS_ONLY and f.provider in BROKER_PROVIDERS
        ):
            continue
        if f.flow_type in NON_CASH_TYPES or f.flow_type in {"dividend", "interest"}:
            continue
        if boundary is Boundary.BROKERS_ONLY and f.provider not in (
            BROKER_PROVIDERS | {"manual"}
        ):
            continue
        amount = f.amount_base
        if boundary is Boundary.CONSOLIDATED and f.provider in BANK_PROVIDERS:
            # Bank legs keep their natural sign: salary +, card spend -,
            # unmatched broker funding -, unmatched broker withdrawal +.
            signed = amount
        elif f.flow_type == "deposit":
            signed = abs(amount)
        elif f.flow_type == "withdrawal":
            signed = -abs(amount)
        elif f.flow_type == "transfer":
            signed = amount
        else:
            continue
        if signed == 0:
            continue
        out.append(ExternalFlow(f.day, signed, f.id, f.provider, f.flow_type))
    out.sort(key=lambda e: (e.day, e.provider, e.flow_id))
    return tuple(out)


def net_external(flows: Iterable[ExternalFlow]) -> Decimal:
    return sum((f.amount_gbp for f in flows), Decimal(0))


def xirr(
    cash_flows: Sequence[tuple[date, Decimal]], *, guess: float = 0.1
) -> float | None:
    from alpholio.backtest.metrics import xirr as annual_return

    rate = annual_return(cash_flows, guess=guess)
    return float(rate) if rate is not None else None


# --------------------------------------------------------------------------- #
# Alpholio SQLite ledger integration
# --------------------------------------------------------------------------- #

WINDOW_DAYS = 2
DEFAULT_MAX_LAG_BUSINESS_DAYS = 3
MATCH_TYPES = MATCHABLE_TYPES


class TransferError(ValueError):
    pass


def _parse_occurred_at(value: str | datetime) -> datetime:
    if isinstance(value, datetime):
        return value
    return datetime.fromisoformat(value)


def _coerce_boundary(boundary: Boundary | str) -> Boundary:
    if isinstance(boundary, Boundary):
        return boundary
    try:
        return Boundary(boundary)
    except ValueError as exc:
        raise TransferError(f'Unknown portfolio boundary: {boundary!r}') from exc


def ledger_flow_from_row(row: Mapping[str, object], *, flow_id: str | None = None) -> LedgerFlow:
    """Convert a ledger dict row (from alpholio.ledger.cash_flows) to LedgerFlow."""
    raw_id = flow_id
    if raw_id is None:
        rid = row.get("id")
        if rid is not None:
            raw_id = str(rid)
        else:
            raw_id = f"{row.get('provider')}:{row.get('label')}:{row.get('external_id')}"
    currency = str(row.get("currency") or BASE)
    amount_base = _dec(row.get("amount_base"))
    amount = _dec(row.get("amount"))
    if amount is None:
        amount = amount_base if amount_base is not None else Decimal(0)
    raw_meta = row.get("metadata")
    metadata = dict(raw_meta) if isinstance(raw_meta, Mapping) else {}
    return LedgerFlow(
        id=raw_id,
        provider=str(row.get("provider") or ""),
        label=str(row.get("label") or ""),
        occurred_at=_parse_occurred_at(row["occurred_at"]),  # type: ignore[arg-type]
        amount=amount,
        currency=currency,
        amount_base=amount_base,
        flow_type=str(row.get("flow_type") or "other"),
        kind=str(row.get("kind") or ""),
        status=str(row.get("status") or "posted"),
        description=row.get("description") if isinstance(row.get("description"), str) else None,
        counterparty=row.get("counterparty") if isinstance(row.get("counterparty"), str) else None,
        reference=row.get("reference") if isinstance(row.get("reference"), str) else None,
        scheme=row.get("scheme") if isinstance(row.get("scheme"), str) else None,
        category=row.get("category") if isinstance(row.get("category"), str) else None,
        metadata=metadata,
        fee_base=_dec(row.get("fee_base")),
        excluded=bool(row.get("excluded", False)),
    )


def ensure_cashflow_ids(db):
    db.execute("""
        INSERT OR IGNORE INTO cashflow_ids(account, external_id)
        SELECT e.account, e.external_id FROM events e
    """)


def _legacy_pair_id(outflow: Mapping[str, object], inflow: Mapping[str, object]) -> str:
    left, right = sorted((outflow, inflow), key=lambda item: item.get("id") or 0)
    return f"{left.get('id')}-{right.get('id')}"


def match_pairs(
    flows,
    *,
    window_days: int = WINDOW_DAYS,
    exact_only: bool = False,
    overrides: Overrides | None = None,
    config: MatchConfig | None = None,
):
    """Pair opposite-signed amounts across accounts using global 1-to-1 bipartite matching.

    Uses London business-day settlement rules (skipping weekends and England & Wales
    bank holidays) and Jonker-Volgenant minimum-cost assignment so identical same-day
    transfers never strand each other. Returns dicts backwards-compatible with earlier
    callers plus confidence/score/applied/reasons metadata.
    """
    cfg = config or MatchConfig(max_lag_business_days=window_days)
    row_by_id: dict[str, Mapping[str, object]] = {}
    ledger_flows: list[LedgerFlow] = []
    for idx, flow in enumerate(flows):
        if flow.get("transfer_pair_id"):
            continue
        if _dec(flow.get("amount_base")) is None and _dec(flow.get("amount")) is None:
            continue
        key = f"row:{idx}"
        row_by_id[key] = flow
        ledger_flows.append(ledger_flow_from_row(flow, flow_id=key))

    result = deduplicate(ledger_flows, overrides=overrides, config=cfg)
    pairs = []
    for m in result.matches:
        if exact_only and not m.applied:
            continue
        outflow = row_by_id[m.outflow_id]
        inflow = row_by_id[m.inflow_id]
        pairs.append(dict(
            transfer_pair_id=_legacy_pair_id(outflow, inflow),
            amount=number(m.amount_gbp),
            outflow=outflow,
            inflow=inflow,
            days=abs(m.lag_business_days),
            lag_business_days=m.lag_business_days,
            confidence=m.tier.value,
            score=m.score,
            applied=m.applied,
            reasons=m.reasons,
        ))
    return pairs


def _default_exclusions(
    outflow: Mapping[str, object],
    inflow: Mapping[str, object],
    boundary: Boundary,
) -> tuple[int, int]:
    """Return (outflow_exclude, inflow_exclude) for a matched pair under boundary."""
    if boundary is Boundary.CONSOLIDATED:
        return (1, 1)
    out_prov = str(outflow.get("provider") or "")
    in_prov = str(inflow.get("provider") or "")
    if out_prov in BANK_PROVIDERS and in_prov in BROKER_PROVIDERS:
        return (1, 0)
    if out_prov in BROKER_PROVIDERS and in_prov in BANK_PROVIDERS:
        return (0, 1)
    return (1, 0)


def detect_transfers(
    db,
    *,
    window_days: int | None = None,
    boundary: Boundary | str = Boundary.BROKERS_ONLY,
    overrides: Overrides | None = None,
    config: MatchConfig | None = None,
):
    """Persist verified internal-transfer pairs. Existing user exclude toggles stay locked.

    Only exact_match (and explicit manual_match) pairs are persisted automatically;
    probable_match pairs are counted in review_pairs for explicit user confirmation.
    """
    from alpholio.ledger import cash_flows

    boundary_enum = _coerce_boundary(boundary)
    cfg = config or MatchConfig(
        max_lag_business_days=(
            DEFAULT_MAX_LAG_BUSINESS_DAYS if window_days is None else window_days
        )
    )
    ensure_cashflow_ids(db)
    flows = cash_flows(db, annotate=False)
    all_pairs = match_pairs(flows, overrides=overrides, config=cfg)
    applied_pairs = [p for p in all_pairs if p["applied"]]
    review_pairs = [p for p in all_pairs if not p["applied"]]
    updated = 0
    with db:
        for pair in applied_pairs:
            pair_id = pair["transfer_pair_id"]
            out_excl, in_excl = _default_exclusions(
                pair["outflow"], pair["inflow"], boundary_enum
            )
            for side, default_exclude in (
                (pair["outflow"], out_excl),
                (pair["inflow"], in_excl),
            ):
                account = db.execute(
                    "SELECT id FROM accounts WHERE provider=? AND label=?",
                    (side["provider"], side["label"]),
                ).fetchone()
                if not account:
                    continue
                identity = (account[0], side["external_id"])
                row = db.execute(
                    "SELECT excluded, exclude_locked, transfer_pair_id FROM event_details "
                    "WHERE account=? AND external_id=?",
                    identity,
                ).fetchone()
                if row is None:
                    db.execute(
                        "INSERT INTO event_details(account,external_id,status,excluded,"
                        "transfer_pair_id,internal_transfer,exclude_locked) "
                        "VALUES(?,?,?,?,?,?,?)",
                        (*identity, "posted", default_exclude, pair_id, 1, 0),
                    )
                    updated += 1
                    continue
                excluded, locked, existing_pair = row
                if existing_pair:
                    continue
                next_excluded = excluded if locked else default_exclude
                db.execute(
                    "UPDATE event_details SET internal_transfer=1, transfer_pair_id=?, "
                    "excluded=? WHERE account=? AND external_id=?",
                    (pair_id, next_excluded, *identity),
                )
                updated += 1
        # Honour explicit flags already stored on the row.
        db.execute(
            "UPDATE event_details SET internal_transfer=1 "
            "WHERE flow_type='internal_transfer' OR internal_transfer=1"
        )
        db.execute(
            "UPDATE event_details SET excluded=1 "
            "WHERE excluded=0 AND exclude_locked=0 AND flow_type='internal_transfer' "
            "AND internal_transfer=1 AND transfer_pair_id IS NULL"
        )
    return dict(
        ok=True,
        pairs=len(applied_pairs),
        review_pairs=len(review_pairs),
        updated=updated,
        window_days=cfg.max_lag_business_days,
        boundary=boundary_enum.value,
    )


def annotate_ledger(db, *, boundary: Boundary | str = Boundary.BROKERS_ONLY):
    """Ensure ids exist and unmatched opposite flows are paired."""
    ensure_cashflow_ids(db)
    detect_transfers(db, boundary=boundary)
    return True
