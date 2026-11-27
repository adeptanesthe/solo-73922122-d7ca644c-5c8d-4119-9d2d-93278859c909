"""限价换币与换币手续费入账的精确语义测试。"""

from __future__ import annotations

from fractions import Fraction

from app.engine import PoolReplayEngine


def run(events, initial_sqrt_price=None):
    return PoolReplayEngine(
        events, initial_sqrt_price=initial_sqrt_price
    ).replay()


def swap_result(result, seq=None):
    rows = [
        r for r in result["results"]
        if r.get("event", {}).get("type") in {"swap", "limit_swap"}
    ]
    if seq is not None:
        return next(r for r in rows if r["seq"] == seq)
    return rows[-1]


def position(result, pid):
    return next(p for p in result["final_positions"] if p["position_id"] == pid)


def test_multi_tier_swap_uses_liquidity_below_boundary_and_claims_fees():
    result = run([
        {"type": "initialize", "sqrt_price": "2/1"},
        {"type": "open", "position_id": "A", "owner": "alice",
         "sqrt_price_lower": "1/1", "sqrt_price_upper": "3/1",
         "liquidity": 100},
        {"type": "open", "position_id": "B", "owner": "bob",
         "sqrt_price_lower": "1/2", "sqrt_price_upper": "1/1",
         "liquidity": 40},
        {"type": "swap", "budget": 101, "min_amount_out": 120,
         "fee_rate": "1/10", "sqrt_price_limit": "1/2"},
        {"type": "claim", "position_id": "A", "owner": "alice", "token": 0},
        {"type": "claim", "position_id": "B", "owner": "bob", "token": 0},
    ])

    assert result["rejected_count"] == 0
    swap = result["results"][3]
    assert swap["amount_out"] == Fraction(120)
    assert swap["net_amount_in"] == 90
    assert swap["fee_amount"] == 11
    assert swap["remaining_budget"] == 0
    assert swap["final_sqrt_price"] == Fraction(1, 2)
    assert swap["stop_reason"] == "limit"

    assert [(s["liquidity"], s["net_amount_in"], s["fee_amount"])
            for s in swap["segments"]] == [(100, 50, 6), (40, 40, 5)]
    assert result["results"][4]["amount_paid"] == 6
    assert result["results"][5]["amount_paid"] == 5
    assert result["summary"]["charged_total"]["token0"] == 11
    assert result["summary"]["paid_total"]["token0"] == 11


def test_next_swap_starts_from_terminal_price():
    result = run([
        {"type": "initialize", "sqrt_price": 2},
        {"type": "open", "position_id": "A", "owner": "a",
         "sqrt_price_lower": 1, "sqrt_price_upper": 3, "liquidity": 100},
        {"type": "open", "position_id": "B", "owner": "b",
         "sqrt_price_lower": Fraction(1, 2), "sqrt_price_upper": 1,
         "liquidity": 40},
        {"type": "open", "position_id": "C", "owner": "c",
         "sqrt_price_lower": Fraction(1, 4), "sqrt_price_upper": Fraction(1, 2),
         "liquidity": 20},
        {"type": "swap", "budget": 200, "min_amount_out": 120,
         "fee_rate": Fraction(1, 10), "sqrt_price_limit": Fraction(1, 2)},
        {"type": "swap", "budget": 50, "min_amount_out": 5,
         "fee_rate": Fraction(1, 10), "sqrt_price_limit": Fraction(1, 4)},
    ])

    second = swap_result(result)
    assert second["sqrt_price_before"] == Fraction(1, 2)
    assert second["amount_out"] == 5
    assert second["net_amount_in"] == 40
    assert second["fee_amount"] == 5
    assert second["remaining_budget"] == 5
    assert second["final_sqrt_price"] == Fraction(1, 4)


def test_partial_segment_uses_max_affordable_integer_net_input():
    result = run([
        {"type": "initialize", "sqrt_price": 2},
        {"type": "open", "position_id": "A", "owner": "a",
         "sqrt_price_lower": 1, "sqrt_price_upper": 3, "liquidity": 100},
        {"type": "swap", "budget": 53, "min_amount_out": 96,
         "fee_rate": Fraction(1, 10), "sqrt_price_limit": 1},
    ])
    swap = swap_result(result)
    assert swap["status"] == "accepted"
    # max n with n + ceil(n/9) <= 53 is n=47; ceil(47/9)=6.
    assert swap["net_amount_in"] == 47
    assert swap["fee_amount"] == 6
    assert swap["remaining_budget"] == 0
    assert swap["sqrt_price_after"] == Fraction(100, 97)
    assert swap["amount_out"] == Fraction(9400, 97)
    assert swap["stop_reason"] == "budget"


def test_minimum_output_failure_reverts_price_and_fee_account():
    events = [
        {"type": "initialize", "sqrt_price": "2"},
        {"type": "open", "position_id": "A", "owner": "a",
         "sqrt_price_lower": "1", "sqrt_price_upper": "3", "liquidity": 100},
        {"type": "swap", "budget": 53, "min_amount_out": 97,
         "fee_rate": "1/10", "sqrt_price_limit": "1"},
    ]
    result = run(events)
    failed = result["results"][2]
    assert failed["status"] == "rejected"
    assert failed["error_code"] == "INSUFFICIENT_AMOUNT_OUT"
    assert failed["amount_out"] == Fraction(9400, 97)
    assert result["sqrt_price"] == Fraction(2)
    assert result["summary"]["charged_total"]["token0"] == 0
    assert position(result, "A")["unclaimed"]["token0"]["fraction"] == "0"

    # 拒绝后下一笔仍从初始价开始
    retry = run(events + [{
        "type": "swap", "budget": 56, "min_amount_out": 100,
        "fee_rate": "1/10", "sqrt_price_limit": "1",
    }])
    ok = retry["results"][3]
    assert ok["status"] == "accepted"
    assert ok["amount_out"] == 100
    assert ok["final_sqrt_price"] == 1


def test_zero_output_reports_budget_or_gap_reason_and_changes_nothing():
    result = run([
        {"type": "initialize", "sqrt_price": 1},
        {"type": "open", "position_id": "A", "owner": "a",
         "sqrt_price_lower": Fraction(1, 2), "sqrt_price_upper": 1,
         "liquidity": 1},
        {"type": "swap", "budget": 1, "min_amount_out": 0,
         "fee_rate": Fraction(999, 1000),
         "sqrt_price_limit": Fraction(1, 2)},
    ])
    failed = result["results"][2]
    assert failed["status"] == "rejected"
    assert failed["error_code"] == "ZERO_AMOUNT_OUT"
    assert failed["stop_reason"] == "budget"
    assert result["sqrt_price"] == 1
    assert result["summary"]["charged_total"]["token0"] == 0


def test_swap_stops_at_liquidity_gap():
    result = run([
        {"type": "initialize", "sqrt_price": 2},
        {"type": "open", "position_id": "A", "owner": "a",
         "sqrt_price_lower": 1, "sqrt_price_upper": 3, "liquidity": 100},
        {"type": "swap", "budget": 1000, "min_amount_out": 100,
         "fee_rate": 0, "sqrt_price_limit": Fraction(1, 10)},
    ])
    swap = swap_result(result)
    assert swap["status"] == "accepted"
    assert swap["amount_out"] == 100
    assert swap["net_amount_in"] == 50
    assert swap["remaining_budget"] == 950
    assert swap["final_sqrt_price"] == 1
    assert swap["stop_reason"] == "gap"


def test_zero_liquidity_position_boundaries_do_not_split_swap():
    result = run([
        {"type": "initialize", "sqrt_price": 2},
        {"type": "open", "position_id": "A", "owner": "a",
         "sqrt_price_lower": 1, "sqrt_price_upper": 3, "liquidity": 100},
        {"type": "open", "position_id": "Z", "owner": "z",
         "sqrt_price_lower": "3/2", "sqrt_price_upper": "8/5",
         "liquidity": 5},
        {"type": "modify", "position_id": "Z", "liquidity": 0},
        {"type": "swap", "budget": 1000, "min_amount_out": 100,
         "fee_rate": 0, "sqrt_price_limit": 1},
    ])
    swap = swap_result(result)
    assert len(swap["segments"]) == 1
    assert swap["segments"][0]["tier_lower"] == 1
    assert swap["segments"][0]["tier_upper"] == 3


def test_swap_fee_is_proportionally_shared_and_conserved():
    result = run([
        {"type": "initialize", "sqrt_price": 2},
        {"type": "open", "position_id": "A", "owner": "a",
         "sqrt_price_lower": 1, "sqrt_price_upper": 3, "liquidity": 1},
        {"type": "open", "position_id": "B", "owner": "b",
         "sqrt_price_lower": 1, "sqrt_price_upper": 3, "liquidity": 2},
        {"type": "swap", "budget": 100, "min_amount_out": 3,
         "fee_rate": "1/10", "sqrt_price_limit": 1},
    ])
    swap = swap_result(result)
    assert swap["fee_amount"] == 1
    assert Fraction(position(result, "A")["unclaimed"]["token0"]["fraction"]) == Fraction(1, 3)
    assert Fraction(position(result, "B")["unclaimed"]["token0"]["fraction"]) == Fraction(2, 3)
    unclaimed = sum(
        Fraction(p["unclaimed"]["token0"]["fraction"])
        for p in result["final_positions"]
    )
    assert result["summary"]["charged_total"]["token0"] == 1
    assert unclaimed == 1


def test_top_level_initial_price_is_supported():
    result = run([
        {"type": "open", "position_id": "A", "owner": "a",
         "sqrt_price_lower": 1, "sqrt_price_upper": 3, "liquidity": 10},
        {"type": "swap", "budget": 100, "min_amount_out": 10,
         "fee_rate": 0, "sqrt_price_limit": 1},
    ], initial_sqrt_price=2)
    assert swap_result(result)["status"] == "accepted"
    assert result["final_sqrt_price"] == 1


def test_full_request_body_can_be_passed_to_engine():
    body = {
        "initial_sqrt_price": "2",
        "events": [
            {"type": "open", "position_id": "A", "owner": "a",
             "sqrt_price_lower": 1, "sqrt_price_upper": 3, "liquidity": 10},
            {"type": "swap", "budget": 100, "min_amount_out": 10,
             "fee_rate": 0, "sqrt_price_limit": 1},
        ],
    }
    result = PoolReplayEngine(body).replay()
    assert result["accepted_count"] == 2
    assert result["final_sqrt_price"] == 1
