"""API 请求模型（仅做宽松校验，完整语义校验在引擎内完成并逐条返回）。"""

from __future__ import annotations

from typing import Any

from pydantic import BaseModel, ConfigDict, Field


class ReplayRequest(BaseModel):
    # 保留额外字段，便于调用方使用 initial_price 等常见别名
    model_config = ConfigDict(extra="allow", populate_by_name=True)

    events: list[dict[str, Any]] = Field(
        ..., description="按时间顺序排列的单池事件流"
    )
    initial_sqrt_price: Any = Field(
        default=None,
        description="初始有理数平方根价格；可用字符串 '3/2'、小数或 {numerator, denominator}",
    )
    sqrt_price: Any = None
    initial_price: Any = None


class HealthResponse(BaseModel):
    status: str
