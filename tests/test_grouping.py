"""Tests for split-tier grouping, the shared search cache and report summaries."""

from __future__ import annotations

import itertools
import random

import pytest

from app import domain
from app.domain import (
    GROUP_CACHE_SIZE,
    Leg,
    TrialCache,
    calculate,
    reset_trial_cache,
    result_summary,
    trial_cache_stats,
)


def leg(
    leg_id: str,
    kind: str,
    option_type: str,
    strike_cents: int,
    contracts: int,
    batch: int,
    accepted: int = 0,
    rejected: int = 0,
) -> Leg:
    return Leg(
        leg_id=leg_id,
        kind=kind,
        option_type=option_type,
        strike_cents=strike_cents,
        contracts=contracts,
        batch=batch,
        accepted_lots=accepted,
        rejected_lots=rejected,
    )


def plan_map(result):
    return {plan.leg_id: plan for plan in result.leg_plans}


# ---------------------------------------------------------------------------
# Explicit split-tier equivalence
# ---------------------------------------------------------------------------


def test_split_tier_order_matches_single_tier_order_outputs():
    # Order A: one 4-lot long call.  Order B: the same call split into a 3-lot
    # and a 1-lot tier, identical opening cash/shares and short assignment.
    short = lambda: leg("S1", "short_assignment", "call", 4800, 2, 1)
    order_a = [short(), leg("L1", "long", "call", 4500, 4, 1)]
    order_b = [
        short(),
        leg("L1a", "long", "call", 4500, 3, 1),
        leg("L1b", "long", "call", 4500, 1, 1),
    ]

    reset_trial_cache()
    result_a = calculate(300_000, 0, order_a)
    result_b = calculate(300_000, 0, order_b)

    assert result_a.feasible and result_b.feasible
    assert result_b.minimum_top_up_cents == result_a.minimum_top_up_cents
    assert (
        result_b.total_additional_exercise_lots
        == result_a.total_additional_exercise_lots
    )
    # Two lots are needed to cover the assignment; the lexicographically
    # smallest feasible vector in input order is (1, 1) because the second
    # tier can hold at most one lot.
    plans_b = plan_map(result_b)
    assert plans_b["L1a"].settled_lots == 1
    assert plans_b["L1b"].settled_lots == 1
    assert plans_b["L1a"].additional_exercise_lots == 1
    assert plans_b["L1b"].additional_exercise_lots == 1
    # Per-batch balances must be identical to the independent trial.
    assert [b.ending_cash_cents for b in result_b.batches] == [
        b.ending_cash_cents for b in result_a.batches
    ]
    assert [b.ending_shares for b in result_b.batches] == [
        b.ending_shares for b in result_a.batches
    ]
    assert result_b.final_cash_cents == result_a.final_cash_cents
    assert result_b.final_shares == result_a.final_shares


def test_split_tier_with_partial_counters_matches_equivalent_single_tier():
    # Aggregated counters must match: order A has one tier 1 accepted / 1
    # rejected out of 4; order B spreads the same counters over two tiers.
    order_a = [
        leg("S1", "short_assignment", "call", 4800, 2, 1),
        leg("L1", "long", "call", 4500, 4, 1, accepted=1, rejected=1),
    ]
    order_b = [
        leg("S1", "short_assignment", "call", 4800, 2, 1),
        leg("L1a", "long", "call", 4500, 3, 1, accepted=1, rejected=1),
        leg("L1b", "long", "call", 4500, 1, 1, accepted=0, rejected=0),
    ]

    result_a = calculate(300_000, 0, order_a, use_cache=False)
    result_b = calculate(300_000, 0, order_b, use_cache=False)

    plans_a = plan_map(result_a)
    plans_b = plan_map(result_b)
    assert plans_a["L1"].settled_lots == 2
    assert plans_b["L1a"].settled_lots + plans_b["L1b"].settled_lots == 2
    assert result_b.minimum_top_up_cents == result_a.minimum_top_up_cents
    assert (
        result_b.total_additional_exercise_lots
        == result_a.total_additional_exercise_lots
    )
    assert [b.ending_shares for b in result_b.batches] == [
        b.ending_shares for b in result_a.batches
    ]


def test_split_infeasible_orders_share_diagnostics():
    order_a = [
        leg("S1", "short_assignment", "call", 5000, 2, 1),
        leg("L1", "long", "call", 5000, 2, 1, rejected=2),
    ]
    order_b = [
        leg("S1", "short_assignment", "call", 5000, 2, 1),
        leg("L1a", "long", "call", 5000, 1, 1, rejected=1),
        leg("L1b", "long", "call", 5000, 1, 1, rejected=1),
    ]
    result_a = calculate(0, 0, order_a, use_cache=False)
    result_b = calculate(0, 0, order_b, use_cache=False)
    assert not result_a.feasible and not result_b.feasible
    assert result_b.best_case_ending_shares == result_a.best_case_ending_shares
    assert result_b.reason == "share_shortfall"


# ---------------------------------------------------------------------------
# Cache: hits skip the full two-batch search
# ---------------------------------------------------------------------------


def test_cache_hit_skips_full_search_and_misses_run_it(monkeypatch):
    cache = TrialCache()
    calls = {"n": 0}
    original = domain._run_group_search

    def counting_search(cash, shares, groups):
        calls["n"] += 1
        return original(cash, shares, groups)

    monkeypatch.setattr(domain, "_run_group_search", counting_search)

    legs_a = [
        leg("S1", "short_assignment", "call", 4800, 2, 1),
        leg("L1", "long", "call", 4500, 4, 1),
    ]
    legs_b = [
        leg("S1", "short_assignment", "call", 4800, 2, 1),
        leg("L1a", "long", "call", 4500, 3, 1),
        leg("L1b", "long", "call", 4500, 1, 1),
    ]

    calculate(300_000, 0, legs_a, cache=cache)
    assert calls["n"] == 1
    assert cache.stats()["misses"] == 1 and cache.stats()["hits"] == 0

    # Equivalent grouped condition -> full search skipped.
    calculate(300_000, 0, legs_b, cache=cache)
    assert calls["n"] == 1
    assert cache.stats()["hits"] == 1

    # Different opening cash is a different grouped condition.
    calculate(299_999, 0, legs_a, cache=cache)
    assert calls["n"] == 2
    assert cache.stats()["misses"] == 2

    # Bypassing the cache always runs the full search.
    calculate(300_000, 0, legs_a, use_cache=False)
    assert calls["n"] == 3


def test_cache_key_is_order_independent(monkeypatch):
    cache = TrialCache()
    calls = {"n": 0}
    original = domain._run_group_search

    def counting_search(cash, shares, groups):
        calls["n"] += 1
        return original(cash, shares, groups)

    monkeypatch.setattr(domain, "_run_group_search", counting_search)

    legs_one_order = [
        leg("L1", "long", "call", 4500, 2, 1),
        leg("S1", "short_assignment", "put", 4700, 1, 2),
    ]
    legs_reversed = [
        leg("S1", "short_assignment", "put", 4700, 1, 2),
        leg("L1", "long", "call", 4500, 2, 1),
    ]
    calculate(0, 100, legs_one_order, cache=cache)
    calculate(0, 100, legs_reversed, cache=cache)
    assert calls["n"] == 1
    assert cache.stats()["hits"] == 1


def test_lru_cache_evicts_after_eight_conditions(monkeypatch):
    cache = TrialCache()
    assert GROUP_CACHE_SIZE == 8

    def make_legs(seed: int):
        return [leg(f"L{seed}", "long", "call", 4000 + seed, 1, 1)]

    for seed in range(9):
        calculate(seed * 1000, 0, make_legs(seed), cache=cache)
    stats = cache.stats()
    assert stats["size"] == 8
    assert stats["misses"] == 9

    # The oldest condition (seed 0) was evicted; requesting it is a miss again.
    calculate(0, 0, make_legs(0), cache=cache)
    assert cache.stats()["misses"] == 10
    # The most recent condition (seed 8) is still resident.
    calculate(8 * 1000, 0, make_legs(8), cache=cache)
    assert cache.stats()["hits"] == 1


def test_process_wide_cache_stats_and_reset():
    reset_trial_cache()
    stats = trial_cache_stats()
    assert stats["size"] == 0 and stats["hits"] == 0 and stats["misses"] == 0
    legs = [leg("L1", "long", "call", 4500, 1, 1)]
    calculate(0, 0, legs)
    calculate(0, 0, legs)
    stats = trial_cache_stats()
    assert stats["hits"] == 1 and stats["misses"] == 1 and stats["size"] == 1
    reset_trial_cache()
    assert trial_cache_stats()["size"] == 0


# ---------------------------------------------------------------------------
# Exhaustive differential testing against an independent brute-force solver
# ---------------------------------------------------------------------------


def _brute_force(opening_cash, opening_shares, legs):
    """Independent reference: enumerate every per-tier long selection."""

    long_legs = [leg for leg in legs if leg.is_long]
    choices = [
        list(range(leg.accepted_lots, leg.contracts - leg.rejected_lots + 1))
        for leg in long_legs
    ]
    accepted_total = sum(leg.accepted_lots for leg in long_legs)

    best = None
    for vector in itertools.product(*choices):
        selection = {leg.leg_id: lots for leg, lots in zip(long_legs, vector)}
        cash = opening_cash
        shares = opening_shares
        balances = []
        for batch in (1, 2):
            batch_cash = batch_shares = 0
            for item in legs:
                if item.batch != batch:
                    continue
                lots = selection[item.leg_id] if item.is_long else item.contracts
                batch_cash += domain._cash_delta(item, lots)
                batch_shares += domain._shares_delta(item, lots)
            cash += batch_cash
            shares += batch_shares
            balances.append((cash, shares))
        if any(ending_shares < 0 for _, ending_shares in balances):
            continue
        cash1, _ = balances[0]
        cash2, _ = balances[1]
        top_up = max(0, -min(opening_cash, cash1, cash2))
        # Ending balances are stated on the funded cash (opening + top-up).
        balances = [(cash + top_up, shares) for cash, shares in balances]
        cash1, _ = balances[0]
        cash2, _ = balances[1]
        key = (
            top_up,
            sum(vector) - accepted_total,
            -cash2,
            tuple(vector),
        )
        if best is None or key < best[0]:
            best = (key, dict(selection), top_up, balances, cash2, shares)
    return best


def _random_legs(rng):
    legs = []
    long_contracts = 0
    kinds = ["short_assignment", "long", "long"]
    for index in range(rng.randint(1, 10)):
        kind = rng.choice(kinds)
        option_type = rng.choice(["call", "put"])
        batch = rng.choice([1, 2])
        strike = rng.choice([1000, 4000, 4500, 5000, 9000])
        if kind == "long":
            contracts = rng.randint(1, 4)
            if long_contracts + contracts > 20:
                kind = "short_assignment"
                contracts = rng.randint(1, 3)
            else:
                long_contracts += contracts
        else:
            contracts = rng.randint(1, 3)
        accepted = rejected = 0
        if kind == "long":
            accepted = rng.randint(0, contracts)
            rejected = rng.randint(0, contracts - accepted)
        legs.append(
            leg(f"L{index}", kind, option_type, strike, contracts, batch,
                accepted, rejected)
        )
    return legs


def test_grouped_cached_calculation_matches_brute_force():
    rng = random.Random(20261128)
    reset_trial_cache()
    for case in range(400):
        legs = _random_legs(rng)
        opening_cash = rng.choice([0, 10_000, 300_000, 5_000_000])
        opening_shares = rng.choice([0, 100, 500])

        cached = calculate(opening_cash, opening_shares, legs)
        fresh = calculate(opening_cash, opening_shares, legs, use_cache=False)
        reference = _brute_force(opening_cash, opening_shares, legs)

        if reference is None:
            assert not cached.feasible and not fresh.feasible
            assert cached.reason == "share_shortfall"
            assert cached.best_case_ending_shares == fresh.best_case_ending_shares
            continue

        _, ref_selection, ref_top_up, ref_balances, _, _ = reference
        for result in (cached, fresh):
            assert result.feasible
            assert result.minimum_top_up_cents == ref_top_up
            plans = plan_map(result)
            for leg_id, lots in ref_selection.items():
                assert plans[leg_id].settled_lots == lots
            assert [b.ending_cash_cents for b in result.batches] == [
                cash for cash, _ in ref_balances
            ]
            assert [b.ending_shares for b in result.batches] == [
                shares for _, shares in ref_balances
            ]


def test_split_orders_match_brute_force_under_random_splits():
    rng = random.Random(77)
    for _ in range(150):
        base_legs = _random_legs(rng)
        opening_cash = rng.choice([0, 50_000, 1_000_000])
        opening_shares = rng.choice([0, 200])

        # Re-book every long tier as two tiers with the same aggregates.
        split_legs = []
        counter = 0
        for item in base_legs:
            if item.is_short or item.contracts == 1:
                split_legs.append(item)
                continue
            cut = rng.randint(1, item.contracts - 1)
            # Distribute the cumulative counters so every split tier stays
            # within its own contract count.
            rej1 = rng.randint(0, min(item.rejected_lots, cut))
            acc1 = rng.randint(
                0, min(item.accepted_lots, cut - rej1)
            )
            rej2 = item.rejected_lots - rej1
            acc2 = item.accepted_lots - acc1
            if acc2 + rej2 > item.contracts - cut:
                continue
            split_legs.append(
                leg(
                    f"{item.leg_id}a",
                    item.kind,
                    item.option_type,
                    item.strike_cents,
                    cut,
                    item.batch,
                    acc1,
                    rej1,
                )
            )
            split_legs.append(
                leg(
                    f"{item.leg_id}b",
                    item.kind,
                    item.option_type,
                    item.strike_cents,
                    item.contracts - cut,
                    item.batch,
                    acc2,
                    rej2,
                )
            )
            counter += 1
        if counter == 0 or len(split_legs) > 12:
            continue

        result = calculate(opening_cash, opening_shares, split_legs)
        reference = _brute_force(opening_cash, opening_shares, split_legs)
        if reference is None:
            assert not result.feasible
            continue
        _, ref_selection, ref_top_up, ref_balances, _, _ = reference
        assert result.minimum_top_up_cents == ref_top_up
        plans = plan_map(result)
        for leg_id, lots in ref_selection.items():
            assert plans[leg_id].settled_lots == lots
        assert [b.ending_shares for b in result.batches] == [
            shares for _, shares in ref_balances
        ]


# ---------------------------------------------------------------------------
# Report-time summaries
# ---------------------------------------------------------------------------


def test_result_summary_covers_feasible_and_shortfall():
    feasible = calculate(
        0,
        0,
        [
            leg("S1", "short_assignment", "call", 5000, 1, 1),
            leg("L1", "long", "call", 5200, 1, 1),
        ],
        use_cache=False,
    )
    text = result_summary(feasible)
    assert "可行" in text and "20000" in text

    infeasible = calculate(
        0,
        0,
        [leg("S1", "short_assignment", "call", 5000, 1, 1)],
        use_cache=False,
    )
    text = result_summary(infeasible)
    assert "无解" in text and "share_shortfall" in text and "-100" in text
