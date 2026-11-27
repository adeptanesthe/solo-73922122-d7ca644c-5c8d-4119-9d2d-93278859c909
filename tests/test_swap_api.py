"""限价换币 API 序列化与调用示例测试。"""

from __future__ import annotations

from fastapi.testclient import TestClient

from app.main import app

client = TestClient(app)


def test_swap_endpoint_serializes_fractions_and_claims():
    payload = {
        "initial_sqrt_price": {"numerator": 2, "denominator": 1},
        "events": [
            {"type": "open", "position_id": "A", "owner": "alice",
             "sqrt_price_lower": "1/1", "sqrt_price_upper": "3/1",
             "liquidity": 100},
            {"type": "open", "position_id": "B", "owner": "bob",
             "sqrt_price_lower": {"numerator": 1, "denominator": 2},
             "sqrt_price_upper": {"numerator": 1, "denominator": 1},
             "liquidity": 40},
            {"type": "swap", "budget": 200, "min_amount_out": 120,
             "fee_rate": 0.1, "sqrt_price_limit": "1/2"},
            {"type": "claim", "position_id": "A", "owner": "alice", "token": 0},
            {"type": "claim", "position_id": "B", "owner": "bob", "token": 0},
        ],
    }
    resp = client.post("/api/v1/replay", json=payload)
    assert resp.status_code == 200
    body = resp.json()

    swap = body["results"][2]
    assert swap["status"] == "accepted"
    assert swap["amount_out"] == 120
    assert swap["net_amount_in"] == 90
    assert swap["fee_amount"] == 11
    assert swap["remaining_budget"] == 99
    assert swap["final_sqrt_price"] == "1/2"
    assert swap["final_sqrt_price_view"]["fraction"] == "1/2"
    assert body["results"][3]["amount_paid"] == 6
    assert body["results"][4]["amount_paid"] == 5


def test_swap_slippage_rejection_is_http_200_but_event_rejected_and_atomic():
    payload = {
        "events": [
            {"type": "initialize", "sqrt_price": "2"},
            {"type": "open", "position_id": "A", "owner": "a",
             "sqrt_price_lower": "1", "sqrt_price_upper": "3",
             "liquidity": 100},
            {"type": "swap", "budget": 53, "min_amount_out": 97,
             "fee_rate": "1/10", "sqrt_price_limit": "1"},
        ]
    }
    resp = client.post("/api/v1/replay", json=payload)
    assert resp.status_code == 200
    body = resp.json()
    failed = body["results"][2]
    assert failed["status"] == "rejected"
    assert failed["error_code"] == "INSUFFICIENT_AMOUNT_OUT"
    assert failed["amount_out"] == "9400/97"
    assert failed["amount_out_exact"]["numerator"] == 9400
    assert body["sqrt_price"] == 2
    assert body["summary"]["charged_total"]["token0"] == 0


def test_swap_example_file_is_valid_and_successful():
    import json
    from pathlib import Path

    example_path = (
        Path(__file__).resolve().parents[1] / "examples" / "swap_events.json"
    )
    payload = json.loads(example_path.read_text(encoding="utf-8"))
    resp = client.post("/api/v1/replay", json=payload)
    assert resp.status_code == 200
    body = resp.json()
    assert body["rejected_count"] == 0
    swaps = [r for r in body["results"] if r["event"]["type"] == "swap"]
    assert [s["amount_out"] for s in swaps] == [120, 5]
    assert body["summary"]["paid_total"]["token0"] == 16
