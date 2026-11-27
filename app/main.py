"""FastAPI 入口：空池顺序回放单池合成流水。"""

from __future__ import annotations

import json
from fractions import Fraction
from typing import Any

from fastapi import FastAPI
from fastapi.responses import JSONResponse

from .engine import INITIAL_PRICE_KEYS, PoolReplayEngine
from .models import HealthResponse, ReplayRequest

app = FastAPI(
    title="集中流动性仓位手续费回放与限价换币服务",
    version="1.1.0",
    description=(
        "从空池按序回放单池事件（开仓 / 增减整数流动性 / 转让 / 领取 / "
        "按价格档拆好的单币手续费 / token0→token1 限价换币），"
        "手续费按各在档仓位流动性比例精确分摊，全程有理数计算。"
    ),
)


class ExactJSONResponse(JSONResponse):
    """Fraction 的紧凑 JSON 编码：整数分数输出 int，否则输出精确 'n/d'。"""

    media_type = "application/json"

    def render(self, content: Any) -> bytes:
        return json.dumps(
            content,
            ensure_ascii=False,
            allow_nan=False,
            separators=(",", ":"),
            default=self._json_default,
        ).encode("utf-8")

    @staticmethod
    def _json_default(obj: Any) -> Any:
        if isinstance(obj, Fraction):
            if obj.denominator == 1:
                return obj.numerator
            return str(obj)
        raise TypeError(f"Object of type {type(obj).__name__} is not JSON serializable")


@app.get("/health", response_model=HealthResponse, tags=["meta"])
def health() -> HealthResponse:
    return HealthResponse(status="ok")


def _initial_price_from_request(request: ReplayRequest) -> Any:
    extra = request.model_extra or {}
    for key in INITIAL_PRICE_KEYS:
        value = getattr(request, key, None)
        if value is None:
            value = extra.get(key)
        if value is not None:
            return value
    # 常见 camelCase 别名
    for key in ("initialSqrtPrice", "sqrtPrice", "initialPrice"):
        if key in extra and extra[key] is not None:
            return extra[key]
    return None


@app.post(
    "/api/v1/replay",
    response_class=ExactJSONResponse,
    tags=["pool"],
)
def replay(request: ReplayRequest) -> ExactJSONResponse:
    """对整段流水做一次性回放，返回逐条事件结果与期末仓位。"""
    extra = request.model_extra or {}
    options: dict[str, Any] = {}
    for key in ("fee_rate", "r", "default_fee_rate"):
        value = extra.get(key)
        if value is not None:
            options[key] = value
    engine = PoolReplayEngine(
        request.events,
        initial_sqrt_price=_initial_price_from_request(request),
        **options,
    )
    return ExactJSONResponse(engine.replay())
