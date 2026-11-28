"""Pure settlement-domain logic.

The simulator is deliberately dependency-free so the rules can be tested in
isolation from FastAPI.  All amounts are integer cents and all share counts are
integer shares.  One options contract always covers 100 shares.

Split-tier optimization
-----------------------
The same option combination may be entered under several scenario orders as
different tiers (for example one order books a 4-lot long call while another
books the same call as a 3-lot plus a 1-lot tier).  Two orders with identical
opening cash/shares and identical per-batch aggregates of

  * short-assignment vs. long side,
  * call vs. put,
  * strike price,
  * total contracts / cumulative accepted / cumulative rejected lots,

face exactly the same optimization problem.  The expensive part of the trial
calculation -- the Pareto fronts of both settlement batches and the full
two-batch combination search -- is therefore performed once per *grouped*
condition and cached process-wide (at most :data:`GROUP_CACHE_SIZE` entries).

A cache hit still re-runs the order-specific work: the tied group-level plans
are split back into the order's own original tiers using each tier's feasible
lot range, and ties are adjudicated in the order's own input order.  The
returned per-tier lots, per-batch balances and share-shortfall diagnostics are
therefore identical to an independent, un-cached trial calculation.
"""

from __future__ import annotations

import threading
from collections import OrderedDict
from dataclasses import dataclass
from typing import Iterable, Mapping, Sequence

SHARES_PER_CONTRACT = 100
MAX_LEGS = 12
MAX_LONG_CONTRACTS = 20
BATCHES = (1, 2)

#: Maximum number of grouped trial-condition search results kept in the
#: process-wide LRU cache.
GROUP_CACHE_SIZE = 8

SHORT_ASSIGNMENT = "short_assignment"
LONG = "long"
CALL = "call"
PUT = "put"


class DomainError(ValueError):
    """Raised when data violates a settlement rule."""


class ReportOnShortError(DomainError):
    """A long-side counter report was sent for a short-assignment tier."""


class UnknownLegError(DomainError):
    """A report refers to a leg that does not belong to the scenario."""


class CumulativeReportError(DomainError):
    """Cumulative counters decreased, overflowed, or were duplicated."""


@dataclass(frozen=True)
class Leg:
    """One option tier in the scenario.

    ``accepted_lots`` and ``rejected_lots`` are cumulative counter reports and
    are only meaningful for long tiers.  Short assignments have no reports.
    """

    leg_id: str
    kind: str
    option_type: str
    strike_cents: int
    contracts: int
    batch: int
    accepted_lots: int = 0
    rejected_lots: int = 0

    @property
    def is_long(self) -> bool:
        return self.kind == LONG

    @property
    def is_short(self) -> bool:
        return self.kind == SHORT_ASSIGNMENT

    @property
    def exercisable_lots(self) -> int:
        """Lots still selectable for a long tier (excluding accepted/rejected)."""

        if not self.is_long:
            return 0
        return self.contracts - self.accepted_lots - self.rejected_lots

    def validate(self) -> None:
        if self.kind not in (SHORT_ASSIGNMENT, LONG):
            raise DomainError(
                f"leg {self.leg_id}: kind must be short_assignment or long"
            )
        if self.option_type not in (CALL, PUT):
            raise DomainError(f"leg {self.leg_id}: option_type must be call or put")
        if self.strike_cents < 0:
            raise DomainError(f"leg {self.leg_id}: strike_cents must be >= 0")
        if self.contracts < 1:
            raise DomainError(f"leg {self.leg_id}: contracts must be >= 1")
        if self.batch not in BATCHES:
            raise DomainError(f"leg {self.leg_id}: batch must be 1 or 2")
        if self.accepted_lots < 0 or self.rejected_lots < 0:
            raise DomainError(f"leg {self.leg_id}: lots must be non-negative")
        if self.is_short and (self.accepted_lots or self.rejected_lots):
            raise DomainError(
                f"leg {self.leg_id}: short assignments do not take long reports"
            )
        if self.is_long and self.accepted_lots + self.rejected_lots > self.contracts:
            raise DomainError(
                f"leg {self.leg_id}: accepted + rejected lots exceed contracts"
            )


@dataclass(frozen=True)
class BatchBalance:
    batch: int
    cash_delta_cents: int
    shares_delta: int
    ending_cash_cents: int
    ending_shares: int


@dataclass(frozen=True)
class LegPlan:
    leg_id: str
    settled_lots: int
    additional_exercise_lots: int


@dataclass(frozen=True)
class SettlementResult:
    feasible: bool
    reason: str | None
    message: str
    minimum_top_up_cents: int | None
    opening_cash_cents: int
    opening_shares: int
    funded_cash_cents: int | None
    total_additional_exercise_lots: int
    leg_plans: tuple[LegPlan, ...]
    batches: tuple[BatchBalance, ...]
    final_cash_cents: int | None
    final_shares: int | None
    # Only populated when infeasible: the best reachable ending share balance
    # per batch, so the caller can see which batch shortfall is unfixable.
    best_case_ending_shares: tuple[int, ...] | None = None


def _cash_delta(leg: Leg, settled_lots: int) -> int:
    """Signed cash flow: positive means cash comes in for this leg."""

    if settled_lots == 0:
        return 0
    notional = leg.strike_cents * SHARES_PER_CONTRACT * settled_lots
    if leg.is_short:
        # Assigned short: a call delivers shares and receives cash; a put
        # receives shares and pays cash.
        return notional if leg.option_type == CALL else -notional
    # Long exercise: a call pays cash and receives shares; a put delivers
    # shares and receives cash.
    return -notional if leg.option_type == CALL else notional


def _shares_delta(leg: Leg, settled_lots: int) -> int:
    """Signed share flow: positive means shares come in for this leg."""

    if settled_lots == 0:
        return 0
    shares = SHARES_PER_CONTRACT * settled_lots
    if leg.is_short:
        return -shares if leg.option_type == CALL else shares
    return shares if leg.is_long and leg.option_type == CALL else -shares


def _selection_for(leg: Leg, long_selection: Mapping[str, int]) -> int:
    return long_selection[leg.leg_id] if leg.is_long else leg.contracts


@dataclass(frozen=True)
class _BatchOption:
    """One non-dominated long-side choice for one batch (leg- or group-level)."""

    cash_delta: int
    shares_delta: int
    lots: int
    selection: tuple[tuple[str, int], ...]


def _pareto_batch_options(batch_legs: Sequence[Leg]) -> list[_BatchOption]:
    """Enumerate and Pareto-prune the long choices of one batch (exact).

    Short tiers are fixed and folded into the aggregates.  Among states with
    the same share delta and lot count, only the one with the most cash is
    kept (ties broken lexicographically in input order).  A state that settles
    strictly fewer lots or brings strictly more cash, while being no worse on
    the other axes, dominates another for every objective, so it is pruned too.

    With at most 20 long contracts the raw branching is at most ``3**10``; the
    incremental DP and the pruned front keep this small.
    """

    fixed_cash = 0
    fixed_shares = 0
    long_legs: list[Leg] = []
    for leg in batch_legs:
        if leg.is_short:
            fixed_cash += _cash_delta(leg, leg.contracts)
            fixed_shares += _shares_delta(leg, leg.contracts)
        else:
            long_legs.append(leg)

    ranges = [
        list(range(leg.accepted_lots, leg.contracts - leg.rejected_lots + 1))
        for leg in long_legs
    ]

    # Incremental DP over legs.  A state is keyed by (share delta, lot count);
    # for a fixed key, more cash always dominates.  Equal-cash states keep the
    # lexicographically smallest per-leg selection tuple, which is both stable
    # and matches the documented tie-break order.
    states: dict[tuple[int, int], _BatchOption] = {
        (0, 0): _BatchOption(
            cash_delta=0, shares_delta=0, lots=0, selection=()
        )
    }
    for leg, choices in zip(long_legs, ranges):
        nxt: dict[tuple[int, int], _BatchOption] = {}
        for option in states.values():
            for lots in choices:
                shares = option.shares_delta + _shares_delta(leg, lots)
                cash = option.cash_delta + _cash_delta(leg, lots)
                total_lots = option.lots + lots
                candidate = _BatchOption(
                    cash_delta=cash,
                    shares_delta=shares,
                    lots=total_lots,
                    selection=option.selection + ((leg.leg_id, lots),),
                )
                key = (shares, total_lots)
                existing = nxt.get(key)
                if existing is None or (
                    -candidate.cash_delta,
                    candidate.selection,
                ) < (
                    -existing.cash_delta,
                    existing.selection,
                ):
                    nxt[key] = candidate
        states = nxt

    options = [
        _BatchOption(
            cash_delta=fixed_cash + option.cash_delta,
            shares_delta=fixed_shares + option.shares_delta,
            lots=option.lots,
            selection=option.selection,
        )
        for option in states.values()
    ]

    # 3-D Pareto sweep: drop a state if another settles strictly fewer lots or
    # brings strictly more cash, while being no worse on the other two axes.
    # States tied on lots and cash are both kept so the final lexicographic
    # tie-break still sees every candidate.
    kept: list[_BatchOption] = []
    for option in options:
        dominated = False
        for other in options:
            if other is option:
                continue
            if (
                other.lots <= option.lots
                and other.shares_delta >= option.shares_delta
                and other.cash_delta >= option.cash_delta
                and (
                    other.lots < option.lots
                    or other.cash_delta > option.cash_delta
                )
            ):
                dominated = True
                break
        if not dominated:
            kept.append(option)
    kept.sort(key=lambda item: (item.lots, -item.shares_delta, -item.cash_delta))
    return kept


# ---------------------------------------------------------------------------
# Grouping: tiers with the same (batch, kind, option type, strike) are merged
# for the shared search, while keeping every original tier for local splits.
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class _Group:
    """Aggregated tiers sharing batch/side/type/strike, with original members.

    ``members`` keeps the scenario's original tiers in their input order as
    ``(leg_id, contracts, accepted_lots, rejected_lots)`` tuples.
    """

    batch: int
    kind: str
    option_type: str
    strike_cents: int
    contracts: int
    accepted_lots: int
    rejected_lots: int
    members: tuple[tuple[str, int, int, int], ...]

    @property
    def group_id(self) -> str:
        return f"{self.batch}|{self.kind}|{self.option_type}|{self.strike_cents}"

    def as_leg(self) -> Leg:
        """Synthetic leg carrying the group aggregates through the batch DP."""

        return Leg(
            leg_id=self.group_id,
            kind=self.kind,
            option_type=self.option_type,
            strike_cents=self.strike_cents,
            contracts=self.contracts,
            batch=self.batch,
            accepted_lots=self.accepted_lots,
            rejected_lots=self.rejected_lots,
        )


def _aggregate_groups(legs: Sequence[Leg]) -> tuple[_Group, ...]:
    """Collapse tiers into search groups, preserving first-seen input order."""

    accum: dict[tuple, dict] = {}
    order: list[tuple] = []
    for leg in legs:
        key = (leg.batch, leg.kind, leg.option_type, leg.strike_cents)
        bucket = accum.get(key)
        if bucket is None:
            bucket = {"contracts": 0, "accepted": 0, "rejected": 0, "members": []}
            accum[key] = bucket
            order.append(key)
        bucket["contracts"] += leg.contracts
        bucket["accepted"] += leg.accepted_lots
        bucket["rejected"] += leg.rejected_lots
        bucket["members"].append(
            (leg.leg_id, leg.contracts, leg.accepted_lots, leg.rejected_lots)
        )

    return tuple(
        _Group(
            batch=key[0],
            kind=key[1],
            option_type=key[2],
            strike_cents=key[3],
            contracts=accum[key]["contracts"],
            accepted_lots=accum[key]["accepted"],
            rejected_lots=accum[key]["rejected"],
            members=tuple(accum[key]["members"]),
        )
        for key in order
    )


def _condition_key(
    opening_cash_cents: int,
    opening_shares: int,
    groups: Sequence[_Group],
) -> tuple:
    """Hashable identity of a grouped trial condition (order independent)."""

    return (
        opening_cash_cents,
        opening_shares,
        tuple(
            sorted(
                (
                    group.batch,
                    group.kind,
                    group.option_type,
                    group.strike_cents,
                    group.contracts,
                    group.accepted_lots,
                    group.rejected_lots,
                )
                for group in groups
            )
        ),
    )


@dataclass(frozen=True)
class _GroupSearch:
    """Reusable result of the full two-batch search for one grouped condition.

    ``candidates`` holds every group-level selection attaining the best
    (top-up, additional lots, closing cash) triple; per-order lexicographic
    tie-breaking happens outside the cache.
    """

    feasible: bool
    best_objective: tuple[int, int, int] | None
    candidates: tuple[tuple[tuple[str, int], ...], ...]
    fronts: tuple[tuple[_BatchOption, ...], tuple[_BatchOption, ...]]
    accepted_total: int
    best_case_ending_shares: tuple[int, ...] | None


def _run_group_search(
    opening_cash_cents: int,
    opening_shares: int,
    groups: Sequence[_Group],
) -> _GroupSearch:
    """Full Pareto + two-batch combination search on grouped synthetic legs."""

    synthetic_legs = [group.as_leg() for group in groups]
    fronts: dict[int, list[_BatchOption]] = {}
    for batch in BATCHES:
        fronts[batch] = _pareto_batch_options(
            [leg for leg in synthetic_legs if leg.batch == batch]
        )

    accepted_total = sum(group.accepted_lots for group in groups if group.kind == LONG)

    best_objective: tuple[int, int, int] | None = None
    candidates: list[tuple[tuple[str, int], ...]] = []

    for option1 in fronts[1]:
        shares1 = opening_shares + option1.shares_delta
        if shares1 < 0:
            continue
        cash1 = opening_cash_cents + option1.cash_delta
        for option2 in fronts[2]:
            shares2 = shares1 + option2.shares_delta
            if shares2 < 0:
                continue
            cash2 = cash1 + option2.cash_delta
            top_up = max(0, -min(opening_cash_cents, cash1, cash2))
            objective = (
                top_up,
                option1.lots + option2.lots - accepted_total,
                -cash2,
            )
            selection = option1.selection + option2.selection
            if best_objective is None or objective < best_objective:
                best_objective = objective
                candidates = [selection]
            elif objective == best_objective:
                candidates.append(selection)

    if best_objective is None:
        best1 = max(
            opening_shares + option.shares_delta for option in fronts[1]
        )
        best2 = max(best1 + option.shares_delta for option in fronts[2])
        return _GroupSearch(
            feasible=False,
            best_objective=None,
            candidates=(),
            fronts=(tuple(fronts[1]), tuple(fronts[2])),
            accepted_total=accepted_total,
            best_case_ending_shares=(best1, best2),
        )

    return _GroupSearch(
        feasible=True,
        best_objective=best_objective,
        candidates=tuple(candidates),
        fronts=(tuple(fronts[1]), tuple(fronts[2])),
        accepted_total=accepted_total,
        best_case_ending_shares=None,
    )


def _lex_min_group_split(
    total_lots: int,
    members: Sequence[tuple[str, int, int, int]],
) -> dict[str, int]:
    """Split a long group's settled lots across its original tiers.

    Each member tier may settle lots in ``[accepted, contracts - rejected]``.
    The returned allocation is the lexicographically smallest vector in the
    members' input order (earliest tiers take as few lots as possible while
    later tiers keep enough capacity), exactly matching the tie-break an
    independent per-tier search would produce.
    """

    ranges = [
        (leg_id, accepted, contracts - rejected)
        for leg_id, contracts, accepted, rejected in members
    ]
    allocation: dict[str, int] = {}
    remaining = total_lots
    for index, (leg_id, lower, upper) in enumerate(ranges):
        later_capacity = sum(hi for _, _, hi in ranges[index + 1 :])
        take = max(lower, remaining - later_capacity)
        allocation[leg_id] = take
        remaining -= take
    assert remaining == 0
    return allocation


def _resolve_for_order(
    legs: Sequence[Leg],
    groups: Sequence[_Group],
    search: _GroupSearch,
) -> dict[str, int]:
    """Pick and expand the order-specific best per-tier long selection.

    Every cached candidate is optimal on the shared objectives; the order's
    own feasible tier ranges and input order decide which one wins.
    """

    group_by_id = {group.group_id: group for group in groups}
    long_order = [leg.leg_id for leg in legs if leg.is_long]

    best_vector: tuple[int, ...] | None = None
    best_selection: dict[str, int] | None = None
    for candidate in search.candidates:
        selection: dict[str, int] = {}
        for group_id, group_total in candidate:
            group = group_by_id[group_id]
            # Only long groups appear in selections; short assignments are
            # fixed and folded into the batch aggregates.
            selection.update(_lex_min_group_split(group_total, group.members))
        vector = tuple(selection[leg_id] for leg_id in long_order)
        if best_vector is None or vector < best_vector:
            best_vector = vector
            best_selection = selection

    assert best_selection is not None
    return best_selection


def _build_result(
    opening_cash_cents: int,
    opening_shares: int,
    legs: Sequence[Leg],
    long_selection: Mapping[str, int],
    top_up: int,
) -> SettlementResult:
    """Materialize per-leg plans and per-batch balances for a selection."""

    cash = opening_cash_cents + top_up
    shares = opening_shares
    batches: list[BatchBalance] = []

    for batch in BATCHES:
        batch_cash = 0
        batch_shares = 0
        for leg in legs:
            if leg.batch != batch:
                continue
            lots = _selection_for(leg, long_selection)
            batch_cash += _cash_delta(leg, lots)
            batch_shares += _shares_delta(leg, lots)
        cash += batch_cash
        shares += batch_shares
        batches.append(
            BatchBalance(
                batch=batch,
                cash_delta_cents=batch_cash,
                shares_delta=batch_shares,
                ending_cash_cents=cash,
                ending_shares=shares,
            )
        )

    leg_plans = tuple(
        LegPlan(
            leg_id=leg.leg_id,
            settled_lots=_selection_for(leg, long_selection),
            additional_exercise_lots=(
                _selection_for(leg, long_selection) - leg.accepted_lots
                if leg.is_long
                else 0
            ),
        )
        for leg in legs
    )

    return SettlementResult(
        feasible=True,
        reason=None,
        message="Feasible settlement plan found.",
        minimum_top_up_cents=top_up,
        opening_cash_cents=opening_cash_cents,
        opening_shares=opening_shares,
        funded_cash_cents=opening_cash_cents + top_up,
        total_additional_exercise_lots=sum(
            plan.additional_exercise_lots for plan in leg_plans
        ),
        leg_plans=leg_plans,
        batches=tuple(batches),
        final_cash_cents=cash,
        final_shares=shares,
    )


class TrialCache:
    """Thread-safe LRU cache of grouped trial-condition search results."""

    def __init__(self, max_entries: int = GROUP_CACHE_SIZE) -> None:
        self._lock = threading.Lock()
        self._max_entries = max_entries
        self._data: OrderedDict[tuple, _GroupSearch] = OrderedDict()
        self.hits = 0
        self.misses = 0

    def get(self, key: tuple) -> _GroupSearch | None:
        with self._lock:
            value = self._data.get(key)
            if value is None:
                self.misses += 1
                return None
            self._data.move_to_end(key)
            self.hits += 1
            return value

    def put(self, key: tuple, value: _GroupSearch) -> None:
        with self._lock:
            self._data[key] = value
            self._data.move_to_end(key)
            while len(self._data) > self._max_entries:
                self._data.popitem(last=False)

    def stats(self) -> dict[str, int]:
        with self._lock:
            return {
                "size": len(self._data),
                "max_entries": self._max_entries,
                "hits": self.hits,
                "misses": self.misses,
            }

    def reset(self) -> None:
        with self._lock:
            self._data.clear()
            self.hits = 0
            self.misses = 0


#: Process-wide cache shared by every scenario trial calculation.
_TRIAL_CACHE = TrialCache()


def trial_cache_stats() -> dict[str, int]:
    """Expose LRU utilization (hits/misses/size) for verification and ops."""

    return _TRIAL_CACHE.stats()


def reset_trial_cache() -> None:
    """Clear the process-wide grouped-search cache (tests/demo resets)."""

    _TRIAL_CACHE.reset()


def result_summary(result: SettlementResult) -> str:
    """Human-readable snapshot stored on a scenario's report history.

    Captures the trial outcome *at report time*: either the minimum top-up
    (and additional exercise lots) or the share-shortfall no-solution summary.
    """

    if result.feasible:
        return (
            f"可行：最少期初补款 {result.minimum_top_up_cents} 分，"
            f"追加行权 {result.total_additional_exercise_lots} 手"
        )
    best_case = (
        "、".join(str(value) for value in result.best_case_ending_shares)
        if result.best_case_ending_shares is not None
        else "不可用"
    )
    return f"无解（{result.reason}）：各交收批次最好期末持股为 {best_case} 股"


def calculate(
    opening_cash_cents: int,
    opening_shares: int,
    legs: Sequence[Leg],
    *,
    use_cache: bool = True,
    cache: TrialCache | None = None,
) -> SettlementResult:
    """Find the minimum opening top-up and a per-tier exercise plan.

    Objective, in order:
      1. smallest opening cash top-up (never negative);
      2. fewest additional long exercise lots;
      3. highest closing cash (cheaper exercises first);
      4. lexicographically smallest selection vector in input leg order.

    The returned ``minimum_top_up_cents`` is the smallest extra amount that
    keeps the funded cash non-negative at the *end* of every batch; a batch's
    internal leg order does not matter because only the batch-end balances are
    constrained.  Only the still-exercisable lots are searched: accepted long
    lots and short assignments settle unconditionally, rejected lots are never
    selectable, and the rest may be chosen in whole contracts.

    Tiers sharing batch/side/option-type/strike are grouped before the search.
    Equivalent grouped conditions (including the same totals across differently
    split orders) reuse the cached search and skip the full two-batch scan;
    per-tier lot allocation and lexicographic tie-breaking always remain local
    to this order, so the result is identical to an independent calculation.
    Pass ``use_cache=False`` to force a fresh search.

    Cash can always be topped up, so infeasibility can only come from shares:
    no selection of the still-exercisable long lots keeps the share balance
    non-negative at the end of both batches.  Then
    ``minimum_top_up_cents`` is ``None`` and no plan is returned.
    """

    if opening_cash_cents < 0:
        raise DomainError("opening_cash_cents must be >= 0")
    if opening_shares < 0:
        raise DomainError("opening_shares must be >= 0")
    if len(legs) > MAX_LEGS:
        raise DomainError(f"at most {MAX_LEGS} option legs are allowed")

    ids = [leg.leg_id for leg in legs]
    if len(ids) != len(set(ids)):
        raise DomainError("leg_id values must be unique")
    for leg in legs:
        leg.validate()

    long_legs = [leg for leg in legs if leg.is_long]
    if sum(leg.contracts for leg in long_legs) > MAX_LONG_CONTRACTS:
        raise DomainError(
            f"total long contracts must not exceed {MAX_LONG_CONTRACTS}"
        )

    groups = _aggregate_groups(legs)
    active_cache = cache if cache is not None else (
        _TRIAL_CACHE if use_cache else None
    )
    key = _condition_key(opening_cash_cents, opening_shares, groups)

    search = active_cache.get(key) if active_cache is not None else None
    if search is None:
        # Full Pareto fronts for both batches plus the two-batch combination
        # scan; this is the work skipped when an equivalent group condition is
        # already cached.
        search = _run_group_search(opening_cash_cents, opening_shares, groups)
        if active_cache is not None:
            active_cache.put(key, search)

    if not search.feasible:
        return SettlementResult(
            feasible=False,
            reason="share_shortfall",
            message=(
                "补再多现金也无法解决缺券：不存在任何行权选择能让每个交收批次期末"
                "持股非负。"
            ),
            minimum_top_up_cents=None,
            opening_cash_cents=opening_cash_cents,
            opening_shares=opening_shares,
            funded_cash_cents=None,
            total_additional_exercise_lots=0,
            leg_plans=(),
            batches=(),
            final_cash_cents=None,
            final_shares=None,
            best_case_ending_shares=search.best_case_ending_shares,
        )

    assert search.best_objective is not None
    long_selection = _resolve_for_order(legs, groups, search)
    return _build_result(
        opening_cash_cents,
        opening_shares,
        legs,
        long_selection,
        top_up=search.best_objective[0],
    )


def apply_cumulative_reports(
    legs: Sequence[Leg],
    updates: Iterable[tuple[str, int | None, int | None]],
) -> tuple[Leg, ...]:
    """Apply cumulative counter reports atomically.

    ``updates`` contains ``(leg_id, accepted_or_None, rejected_or_None)``.
    Both counters are cumulative, so they may only increase.  Their sum may
    never exceed the tier's contract count.  The function validates every
    update before returning a new immutable leg tuple; callers can therefore
    keep the old snapshot if an exception is raised.
    """

    by_id = {leg.leg_id: leg for leg in legs}
    if len(by_id) != len(legs):
        raise DomainError("leg_id values must be unique")

    seen: set[str] = set()
    replacements: dict[str, Leg] = {}
    for leg_id, accepted, rejected in updates:
        if leg_id in seen:
            raise CumulativeReportError(f"leg {leg_id}: duplicate report entry")
        seen.add(leg_id)
        leg = by_id.get(leg_id)
        if leg is None:
            raise UnknownLegError(f"leg {leg_id}: unknown leg")
        if leg.is_short:
            raise ReportOnShortError(
                f"leg {leg_id}: short assignments do not take long reports"
            )
        if accepted is None and rejected is None:
            raise CumulativeReportError(
                f"leg {leg_id}: report must include at least one counter"
            )
        new_accepted = leg.accepted_lots if accepted is None else accepted
        new_rejected = leg.rejected_lots if rejected is None else rejected
        if new_accepted < 0 or new_rejected < 0:
            raise CumulativeReportError(f"leg {leg_id}: lots must be non-negative")
        if new_accepted < leg.accepted_lots:
            raise CumulativeReportError(
                f"leg {leg_id}: accepted cumulative lots cannot decrease"
            )
        if new_rejected < leg.rejected_lots:
            raise CumulativeReportError(
                f"leg {leg_id}: rejected cumulative lots cannot decrease"
            )
        if new_accepted + new_rejected > leg.contracts:
            raise CumulativeReportError(
                f"leg {leg_id}: accepted + rejected lots exceed contracts"
            )
        replacements[leg_id] = Leg(
            leg_id=leg.leg_id,
            kind=leg.kind,
            option_type=leg.option_type,
            strike_cents=leg.strike_cents,
            contracts=leg.contracts,
            batch=leg.batch,
            accepted_lots=new_accepted,
            rejected_lots=new_rejected,
        )

    return tuple(replacements.get(leg.leg_id, leg) for leg in legs)
