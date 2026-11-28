"""End-to-end API tests for split-tier grouping, cache reuse and summaries."""

from __future__ import annotations

from fastapi.testclient import TestClient

from app import domain
from app.main import app, get_store


def _client() -> TestClient:
    app.dependency_overrides[get_store] = get_store
    get_store().clear()
    domain.reset_trial_cache()
    return TestClient(app)


def _split_payloads() -> tuple[dict, dict]:
    # Same option combination booked two ways:
    # order A keeps the long call in one 4-lot tier; order B splits it into
    # a 3-lot and a 1-lot tier with identical aggregates.
    order_a = {
        "opening_cash_cents": 300000,
        "opening_shares": 0,
        "legs": [
            {
                "leg_id": "S1",
                "kind": "short_assignment",
                "option_type": "call",
                "strike_cents": 4800,
                "contracts": 2,
                "batch": 1,
            },
            {
                "leg_id": "L1",
                "kind": "long",
                "option_type": "call",
                "strike_cents": 4500,
                "contracts": 4,
                "batch": 1,
            },
        ],
    }
    order_b = {
        "opening_cash_cents": 300000,
        "opening_shares": 0,
        "legs": [
            {
                "leg_id": "S1",
                "kind": "short_assignment",
                "option_type": "call",
                "strike_cents": 4800,
                "contracts": 2,
                "batch": 1,
            },
            {
                "leg_id": "L1a",
                "kind": "long",
                "option_type": "call",
                "strike_cents": 4500,
                "contracts": 3,
                "batch": 1,
            },
            {
                "leg_id": "L1b",
                "kind": "long",
                "option_type": "call",
                "strike_cents": 4500,
                "contracts": 1,
                "batch": 1,
            },
        ],
    }
    return order_a, order_b


def test_two_split_bookings_share_the_grouped_search():
    with _client() as client:
        order_a, order_b = _split_payloads()
        created_a = client.post("/scenarios", json=order_a)
        assert created_a.status_code == 201, created_a.text
        stats_after_first = domain.trial_cache_stats()
        # One new grouped condition searched; response re-evaluation hits it.
        assert stats_after_first["misses"] == 1
        assert stats_after_first["hits"] == 1

        created_b = client.post("/scenarios", json=order_b)
        assert created_b.status_code == 201, created_b.text
        stats_after_second = domain.trial_cache_stats()
        # No new condition was searched; response serialization re-evaluates
        # the same scenarios, which also lands on the cache.
        assert stats_after_second["misses"] == 1
        assert stats_after_second["hits"] >= 1

        eval_a = created_a.json()["evaluation"]
        eval_b = created_b.json()["evaluation"]
        assert eval_a["minimum_top_up_cents"] == eval_b["minimum_top_up_cents"]
        assert (
            eval_a["total_additional_exercise_lots"]
            == eval_b["total_additional_exercise_lots"]
        )
        assert eval_a["batches"] == eval_b["batches"]
        assert eval_a["final_cash_cents"] == eval_b["final_cash_cents"]

        # Per-tier allocation follows order B's own tiers and input order.
        plans_b = {item["leg_id"]: item for item in eval_b["leg_plans"]}
        assert plans_b["L1a"]["settled_lots"] == 1
        assert plans_b["L1b"]["settled_lots"] == 1


def test_report_on_one_split_order_recalculates_and_records_summary():
    with _client() as client:
        _, order_b = _split_payloads()
        created = client.post("/scenarios", json=order_b).json()
        scenario_id = created["scenario_id"]

        reported = client.post(
            f"/scenarios/{scenario_id}/reports",
            json={
                "reports": [
                    {"leg_id": "L1a", "accepted_lots": 1, "rejected_lots": 1},
                ]
            },
        )
        assert reported.status_code == 200, reported.text
        evaluation = reported.json()["evaluation"]
        assert evaluation["feasible"] is True
        plans = {item["leg_id"]: item for item in evaluation["leg_plans"]}
        # 1 accepted lot settles for sure; two total lots still needed, so
        # one additional lot is picked, lexicographically earliest feasible.
        assert plans["L1a"]["settled_lots"] == 1
        assert plans["L1b"]["settled_lots"] == 1
        assert plans["L1b"]["additional_exercise_lots"] == 1

        history = client.get(f"/scenarios/{scenario_id}/reports").json()
        assert len(history["reports"]) == 1
        record = history["reports"][0]
        assert record["leg_id"] == "L1a"
        assert record["accepted_lots"] == 1
        assert record["rejected_lots"] == 1
        assert record["feasible"] is True
        assert record["minimum_top_up_cents"] == evaluation["minimum_top_up_cents"]
        assert "可行" in record["summary"]
        assert str(evaluation["minimum_top_up_cents"]) in record["summary"]

        # Driving the order into share shortfall records a no-solution summary:
        # L1a can then settle only its single accepted lot and L1b is fully
        # rejected, so one assigned short lot can no longer be covered.
        infeasible = client.post(
            f"/scenarios/{scenario_id}/reports",
            json={"reports": [
                {"leg_id": "L1a", "rejected_lots": 2},
                {"leg_id": "L1b", "rejected_lots": 1},
            ]},
        )
        assert infeasible.status_code == 200
        assert infeasible.json()["evaluation"]["feasible"] is False
        history = client.get(f"/scenarios/{scenario_id}/reports").json()
        last = history["reports"][-1]
        assert last["feasible"] is False
        assert last["minimum_top_up_cents"] is None
        assert "无解" in last["summary"]
        assert "share_shortfall" in last["summary"]
