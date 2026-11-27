"""集中流动性单池流水回放引擎。

设计要点
========
1. 每个 token 维护一棵基于价格档（tick）坐标压缩的 Fenwick 树，
   以差分数组方式存全局 fee growth：手续费入账只做一次区间更新 O(log T)，
   不扫描任何仓位；另有一棵整数 Fenwick 树维护各档活跃流动性。
2. 仓位只保存开仓/上次结算时的 fee growth 快照与未领汇总，
   结算时按 ``L * (当前区间 fee growth - 快照)`` 精确补记，全程 Fraction。
3. 仓位区间为左闭右开 ``[tick_lower, tick_upper)``。
4. 减仓到零不删除仓位，未领额保留；转让只换持有人，未领额随仓位交接。
5. 领取只付整数部分（向下取整），最小单位以下的零头留在仓位上。
"""

from __future__ import annotations

from bisect import bisect_left, bisect_right
from dataclasses import dataclass, field
from fractions import Fraction
import math
from decimal import Decimal
from typing import Any

TOKENS = (0, 1)
TOKEN_NAMES = {0: "token0", 1: "token1"}

LOWER_PRICE_KEYS = (
    "sqrt_price_lower",
    "sqrtPriceLower",
    "lower_sqrt_price",
    "lowerSqrtPrice",
    "price_lower",
    "priceLower",
    "lower_price",
    "lowerPrice",
    "sqrt_lower",
    "p_lower",
    "pl",
    "lower",
    "low",
)
UPPER_PRICE_KEYS = (
    "sqrt_price_upper",
    "sqrtPriceUpper",
    "upper_sqrt_price",
    "upperSqrtPrice",
    "price_upper",
    "priceUpper",
    "upper_price",
    "upperPrice",
    "sqrt_upper",
    "p_upper",
    "pu",
    "upper",
    "high",
)
NESTED_PRICE_KEYS = (
    "sqrt_price_range",
    "price_range",
    "sqrt_price_boundaries",
    "price_boundaries",
    "boundaries",
    "sqrt_prices",
    "prices",
    "boundary_prices",
    "sqrt_price",
)
INITIAL_PRICE_KEYS = (
    "initial_sqrt_price",
    "initialSqrtPrice",
    "sqrt_price_initial",
    "sqrtPriceInitial",
    "initial_price",
    "initialPrice",
    "start_sqrt_price",
    "startSqrtPrice",
    "start_price",
    "startPrice",
    "sqrt_price",
    "sqrtPrice",
    "current_sqrt_price",
    "currentSqrtPrice",
    "price",
)
LIMIT_PRICE_KEYS = (
    "sqrt_price_limit",
    "sqrtPriceLimit",
    "limit_sqrt_price",
    "limitSqrtPrice",
    "limit_price",
    "limitPrice",
    "price_limit",
    "priceLimit",
    "sqrt_limit",
    "sqrtLimit",
    "limit",
)
BUDGET_KEYS = (
    "budget",
    "token0_budget",
    "token0Budget",
    "amount_in",
    "amountIn",
    "amount0_in",
    "amount0In",
    "input_amount",
    "inputAmount",
    "amount0",
)
MIN_OUT_KEYS = (
    "min_amount_out",
    "minAmountOut",
    "minimum_amount_out",
    "minimumAmountOut",
    "min_amount1_out",
    "minAmount1Out",
    "amount_out_min",
    "amountOutMin",
    "min_output",
    "minOutput",
    "min_out",
    "minOut",
)
FEE_RATE_KEYS = (
    "fee_rate",
    "feeRate",
    "fee_rate_r",
    "r",
    "fee_fraction",
    "feeFraction",
    "swap_fee_rate",
    "swapFeeRate",
)


class ReplayError(Exception):
    """事件级业务错误，code 会原样返回给调用方。"""

    def __init__(self, code: str, message: str, details: dict[str, Any] | None = None):
        super().__init__(message)
        self.code = code
        self.message = message
        self.details = details or {}


# --------------------------------------------------------------------------- #
# 基础结构
# --------------------------------------------------------------------------- #
class Fenwick:
    """压缩坐标上的 Fenwick 树（差分数组语义）。

    * ``range_add(l, r, v)``：对离散点区间 ``[l, r)`` 累加 v，l/r 必须是压缩边界；
    * ``point_query(x)``：任意整数点 x 上的当前值（差分前缀和，含边界本身）；
    * ``range_sum(l, r)``：仓位区间 ``[l, r)`` 的累积值，l/r 必须是压缩边界。

    树节点可以是 int（流动性树）或 Fraction（fee growth 树）。
    """

    def __init__(self, coords: list[int]):
        self.coords = coords
        self.n = len(coords)
        self._index = {c: i for i, c in enumerate(coords)}
        self.tree: list[Any] = [0] * (self.n + 1)

    def _add(self, boundary_index: int, value: Any) -> None:
        i = boundary_index + 1  # BIT 下标从 1 开始
        while i <= self.n:
            self.tree[i] += value
            i += i & -i

    def range_add(self, left: int, right: int, value: Any) -> None:
        self._add(self._index[left], value)
        self._add(self._index[right], -value)

    def _prefix_by_index(self, k: int) -> Any:
        """前 k 个边界（下标 0..k-1）的差分前缀和。"""
        acc = 0
        i = k
        while i > 0:
            acc += self.tree[i]
            i -= i & -i
        return acc

    def point_query(self, tick: int) -> Any:
        # 差分前缀和：边界点的差分从该点起生效，故取坐标 <= tick 的全部边界
        return self._prefix_by_index(bisect_right(self.coords, tick))

    def range_sum(self, left: int, right: int) -> Any:
        """离散区间 [left, right) 的累积值，两端必须都是压缩边界。

        手续费按压缩段入账，同一段内每单位流动性的 fee growth 为常数，
        逐段取段内常数值累加即可。
        """
        total = 0
        i = self._index[left]
        while self.coords[i] < right:
            total += self.point_query(self.coords[i])
            i += 1
        return total


@dataclass
class Position:
    position_id: str
    owner: str
    tick_lower: int | None
    tick_upper: int | None
    liquidity: int
    # 两个 token 各自的区间内 fee growth 快照与未领手续费（精确分数）
    fee_growth_last: list[Fraction]
    unclaimed: list[Fraction]
    # 限价换币使用的有理数平方根价格边界；旧 tick 流水可以不提供
    price_lower: Fraction | None = None
    price_upper: Fraction | None = None
    price_fee_growth_last: list[Fraction] = field(
        default_factory=lambda: [Fraction(0), Fraction(0)]
    )


# --------------------------------------------------------------------------- #
# 参数校验
# --------------------------------------------------------------------------- #
def _require_int(value: Any, name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise ReplayError("INVALID_EVENT", f"{name} 必须是整数")
    return value


def _require_str(value: Any, name: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ReplayError("INVALID_EVENT", f"{name} 必须是非空字符串")
    return value


def _require_token(value: Any) -> int:
    token = _require_int(value, "token")
    if token not in TOKENS:
        raise ReplayError("INVALID_EVENT", "token 只能是 0 或 1")
    return token


def fraction_view(value: Fraction) -> dict[str, Any]:
    return {
        "fraction": str(value),
        "numerator": value.numerator,
        "denominator": value.denominator,
        "integer_floor": value.numerator // value.denominator,
    }


def ceil_fraction(value: Fraction) -> int:
    """对非负 Fraction 向上取整，全程不经过 float。"""
    if value <= 0:
        return 0
    return (value.numerator + value.denominator - 1) // value.denominator


def parse_fraction(value: Any, name: str, *, positive: bool = False) -> Fraction:
    """把字符串/整数/``{numerator, denominator}`` 等输入解析成精确 Fraction。"""
    parsed: Fraction | None = None

    if isinstance(value, Fraction):
        parsed = value
    elif isinstance(value, bool):
        raise ReplayError("INVALID_EVENT", f"{name} 不能是布尔值")
    elif isinstance(value, int):
        parsed = Fraction(value)
    elif isinstance(value, float):
        if not math.isfinite(value):
            raise ReplayError("INVALID_EVENT", f"{name} 必须是有限有理数")
        # str(float) 给出 JSON 小数的最短十进制表示，避免二进制尾数进入分数
        parsed = Fraction(str(value))
    elif isinstance(value, str):
        text = value.strip()
        if not text:
            raise ReplayError("INVALID_EVENT", f"{name} 不能为空字符串")
        try:
            if text.endswith("%"):
                parsed = Fraction(text[:-1].strip()) / 100
            else:
                parsed = Fraction(text)
        except (ValueError, ZeroDivisionError) as exc:
            raise ReplayError("INVALID_EVENT", f"{name} 不是合法有理数: {text}") from exc
    elif isinstance(value, dict):
        if value.get("fraction") is not None:
            return parse_fraction(value["fraction"], name, positive=positive)
        numerator = _first_value(value, ("numerator", "num", "n"))
        denominator = _first_value(value, ("denominator", "den", "d", "q"))
        if numerator is None or denominator is None:
            raise ReplayError(
                "INVALID_EVENT",
                f"{name} 对象必须包含 numerator/denominator（或 num/den）",
            )
        n = _require_int(numerator, f"{name}.numerator")
        d = _require_int(denominator, f"{name}.denominator")
        if d <= 0:
            raise ReplayError("INVALID_EVENT", f"{name} 分母必须为正整数")
        parsed = Fraction(n, d)
    elif isinstance(value, Decimal):
        if not value.is_finite():
            raise ReplayError("INVALID_EVENT", f"{name} 必须是有限有理数")
        parsed = Fraction(value)
    elif isinstance(value, (list, tuple)) and len(value) == 2:
        n = _require_int(value[0], f"{name}[0]")
        d = _require_int(value[1], f"{name}[1]")
        if d <= 0:
            raise ReplayError("INVALID_EVENT", f"{name} 分母必须为正整数")
        parsed = Fraction(n, d)
    elif hasattr(value, "numerator") and hasattr(value, "denominator"):
        try:
            parsed = Fraction(value.numerator, value.denominator)
        except (TypeError, ValueError, ZeroDivisionError) as exc:
            raise ReplayError("INVALID_EVENT", f"{name} 不是合法有理数") from exc
    else:
        raise ReplayError("INVALID_EVENT", f"{name} 必须是有理数、字符串或 [分子, 分母]")

    if positive and parsed <= 0:
        raise ReplayError("INVALID_EVENT", f"{name} 必须大于 0")
    return parsed


def _first_value(data: dict[str, Any], keys: tuple[str, ...]) -> Any:
    for key in keys:
        if key in data and data[key] is not None:
            return data[key]
    return None


def _lookup_named_or_nested(
    ev: dict[str, Any], keys: tuple[str, ...], nested_names: tuple[str, ...] = ()
) -> Any:
    value = _first_value(ev, keys)
    if value is not None:
        return value
    for nested_name in nested_names:
        nested = ev.get(nested_name)
        if isinstance(nested, dict):
            value = _first_value(nested, keys)
            if value is not None:
                return value
        elif isinstance(nested, (list, tuple)) and len(nested) == 2:
            # 边界对会在 _extract_price_pair 中整体处理
            continue
    return None


def _extract_price_pair(
    ev: dict[str, Any],
) -> tuple[Any, Any] | None:
    low = _first_value(ev, LOWER_PRICE_KEYS)
    high = _first_value(ev, UPPER_PRICE_KEYS)
    if low is not None and high is not None:
        return low, high

    for nested_name in NESTED_PRICE_KEYS:
        nested = ev.get(nested_name)
        if isinstance(nested, dict):
            low = _first_value(nested, ("lower", "low", "lower_price", "numerator_lower"))
            high = _first_value(nested, ("upper", "high", "upper_price", "numerator_upper"))
            if low is None:
                low = _first_value(nested, LOWER_PRICE_KEYS)
            if high is None:
                high = _first_value(nested, UPPER_PRICE_KEYS)
            if low is not None and high is not None:
                return low, high
        elif isinstance(nested, (list, tuple)) and len(nested) == 2:
            return nested[0], nested[1]
    return None


def _extract_rational_tick_pair(ev: dict[str, Any]) -> tuple[Any, Any] | None:
    """兼容把有理数价格直接放在 tick_lower/tick_upper 字段上的调用。

    整数仍保持原 tick 语义；只有字符串、Fraction、小数或 rational 对象才按
    sqrt price 边界处理，避免把旧整数 tick 误当成价格。
    """
    low = ev.get("tick_lower")
    high = ev.get("tick_upper")
    if low is None or high is None:
        return None
    low_is_int = isinstance(low, int) and not isinstance(low, bool)
    high_is_int = isinstance(high, int) and not isinstance(high, bool)
    if low_is_int and high_is_int:
        return None
    return low, high


def _fee_cost(net_amount: int, fee_rate: Fraction) -> int:
    """整数净投入对应的向上取整手续费与总预算占用。"""
    fee = ceil_fraction(
        Fraction(net_amount) * fee_rate / (Fraction(1) - fee_rate)
    )
    return net_amount + fee


def _max_affordable_net(budget: int, fee_rate: Fraction) -> int:
    """求满足 n + ceil(n*r/(1-r)) <= budget 的最大非负整数 n。"""
    lo, hi = 0, budget  # 手续费非负，因此 n 不可能超过 budget
    while lo < hi:
        mid = (lo + hi + 1) // 2
        if _fee_cost(mid, fee_rate) <= budget:
            lo = mid
        else:
            hi = mid - 1
    return lo


# --------------------------------------------------------------------------- #
# 回放引擎
# --------------------------------------------------------------------------- #
class PoolReplayEngine:
    def __init__(
        self,
        events: list[dict[str, Any]] | dict[str, Any],
        initial_sqrt_price: Any = None,
        **options: Any,
    ):
        # 便利兼容：允许直接把 {"initial_sqrt_price": ..., "events": [...]}
        # 的完整请求体传给引擎。
        if isinstance(events, dict) and isinstance(events.get("events"), list):
            payload = events
            if initial_sqrt_price is None:
                initial_sqrt_price = payload.get("initial_sqrt_price")
                if initial_sqrt_price is None:
                    for key in INITIAL_PRICE_KEYS:
                        if payload.get(key) is not None:
                            initial_sqrt_price = payload[key]
                            break
            for key in ("fee_rate", "r", "default_fee_rate"):
                if key in payload and key not in options:
                    options[key] = payload[key]
            events = payload["events"]

        self.raw_events = events
        # 预扫描所有开仓边界做坐标压缩，保证 BIT 在回放前尺寸已知
        coords: set[int] = set()
        price_coords: set[Fraction] = set()
        for ev in events if isinstance(events, list) else []:
            if isinstance(ev, dict) and ev.get("type") == "open":
                tl, tu = ev.get("tick_lower"), ev.get("tick_upper")
                if isinstance(tl, int) and not isinstance(tl, bool):
                    coords.add(tl)
                if isinstance(tu, int) and not isinstance(tu, bool):
                    coords.add(tu)

                pair = _extract_price_pair(ev)
                if pair is None:
                    pair = _extract_rational_tick_pair(ev)
                if pair is not None:
                    try:
                        pl = parse_fraction(pair[0], "sqrt_price_lower", positive=True)
                        pu = parse_fraction(pair[1], "sqrt_price_upper", positive=True)
                    except ReplayError:
                        # 非法事件会在 handler 中按事件错误处理；预扫描先跳过
                        continue
                    if pl < pu:
                        price_coords.update((pl, pu))
        self.coords = sorted(coords)
        self.price_coords = sorted(price_coords)

        self.bit_fee = [Fenwick(self.coords) for _ in TOKENS]
        self.bit_liq = Fenwick(self.coords)
        # 换币价格坐标是独立的有理数坐标，避免和旧整数 tick 坐标混用
        self.bit_price_fee = [Fenwick(self.price_coords) for _ in TOKENS]
        self.bit_price_liq = Fenwick(self.price_coords)
        self.positions: dict[str, Position] = {}

        self.charged_total = [0, 0]  # 已入账手续费总额（整数最小单位）
        self.paid_total = [0, 0]     # 已实领总额

        if initial_sqrt_price is None:
            initial_sqrt_price = _first_value(options, INITIAL_PRICE_KEYS)
        self.sqrt_price: Fraction | None = None
        self.config_error: ReplayError | None = None
        self.default_fee_rate_value = options.get(
            "fee_rate", options.get("r", options.get("default_fee_rate"))
        )
        if initial_sqrt_price is not None:
            try:
                self.sqrt_price = parse_fraction(
                    initial_sqrt_price, "initial_sqrt_price", positive=True
                )
            except ReplayError as exc:
                self.config_error = exc

    # ----------------------------- 内部工具 ----------------------------- #
    def _growth_inside(self, tl: int | None, tu: int | None, token: int) -> Fraction:
        """仓位 tick 区间 [tl, tu) 内累积的每单位流动性手续费。"""
        if tl is None or tu is None:
            return Fraction(0)
        return self.bit_fee[token].range_sum(tl, tu)

    def _price_growth_inside(
        self, pl: Fraction | None, pu: Fraction | None, token: int
    ) -> Fraction:
        """仓位有理数平方根价格区间内累积的每单位流动性换币手续费。"""
        if pl is None or pu is None:
            return Fraction(0)
        return self.bit_price_fee[token].range_sum(pl, pu)

    def _get_position(self, position_id: Any) -> Position:
        pid = _require_str(position_id, "position_id")
        pos = self.positions.get(pid)
        if pos is None:
            raise ReplayError("POSITION_NOT_FOUND", f"仓位 {pid} 不存在")
        return pos

    def _settle(self, pos: Position) -> None:
        """把自上次快照以来的 tick + 换币 fee growth 精确补记到汇总。"""
        for token in TOKENS:
            tick_growth = self._growth_inside(
                pos.tick_lower, pos.tick_upper, token
            )
            price_growth = self._price_growth_inside(
                pos.price_lower, pos.price_upper, token
            )
            growth = tick_growth + price_growth
            if pos.liquidity > 0:
                pos.unclaimed[token] += pos.liquidity * (
                    growth - pos.fee_growth_last[token]
                )
            # fee_growth_last 保存合并快照；price_fee_growth_last 仅作价格账视图
            pos.fee_growth_last[token] = growth
            pos.price_fee_growth_last[token] = price_growth

    def _position_view(self, pid: str) -> dict[str, Any]:
        p = self.positions[pid]
        # 输出前做幂等结算，把尚未触发的区间 fee growth 补记进汇总
        self._settle(p)
        return {
            "position_id": p.position_id,
            "owner": p.owner,
            "tick_lower": p.tick_lower,
            "tick_upper": p.tick_upper,
            "sqrt_price_lower": p.price_lower,
            "sqrt_price_upper": p.price_upper,
            "sqrt_price_lower_view": (
                fraction_view(p.price_lower) if p.price_lower is not None else None
            ),
            "sqrt_price_upper_view": (
                fraction_view(p.price_upper) if p.price_upper is not None else None
            ),
            "liquidity": p.liquidity,
            "unclaimed": {
                TOKEN_NAMES[t]: fraction_view(p.unclaimed[t]) for t in TOKENS
            },
            "fee_growth_inside_last": {
                TOKEN_NAMES[t]: str(p.fee_growth_last[t]) for t in TOKENS
            },
            "price_fee_growth_inside_last": {
                TOKEN_NAMES[t]: str(p.price_fee_growth_last[t]) for t in TOKENS
            },
        }

    # ----------------------------- 事件处理 ----------------------------- #
    def _handle_open(self, ev: dict[str, Any]) -> dict[str, Any]:
        pid = _require_str(ev.get("position_id"), "position_id")
        if pid in self.positions:
            raise ReplayError("POSITION_EXISTS", f"仓位 {pid} 已存在")
        owner = _require_str(ev.get("owner"), "owner")

        has_ticks = "tick_lower" in ev or "tick_upper" in ev
        tl = tu = None
        rational_tick_pair = _extract_rational_tick_pair(ev)
        if has_ticks and rational_tick_pair is None:
            tl = _require_int(ev.get("tick_lower"), "tick_lower")
            tu = _require_int(ev.get("tick_upper"), "tick_upper")
            if tl >= tu:
                raise ReplayError("INVALID_EVENT", "需要 tick_lower < tick_upper（左闭右开）")

        pl = pu = None
        pair = _extract_price_pair(ev)
        if pair is None and rational_tick_pair is not None:
            pair = rational_tick_pair
        if pair is not None:
            pl = parse_fraction(pair[0], "sqrt_price_lower", positive=True)
            pu = parse_fraction(pair[1], "sqrt_price_upper", positive=True)
            if pl >= pu:
                raise ReplayError(
                    "INVALID_EVENT",
                    "需要 sqrt_price_lower < sqrt_price_upper（左闭右开）",
                )

        if tl is None and pl is None:
            raise ReplayError(
                "INVALID_EVENT",
                "开仓必须提供 tick_lower/tick_upper，或有理数 sqrt_price 边界",
            )

        liquidity = _require_int(ev.get("liquidity"), "liquidity")
        if liquidity <= 0:
            raise ReplayError("INVALID_EVENT", "开仓流动性必须为正整数")

        if tl is not None:
            self.bit_liq.range_add(tl, tu, liquidity)
        if pl is not None:
            self.bit_price_liq.range_add(pl, pu, liquidity)
        snapshot = [
            self._growth_inside(tl, tu, token)
            + self._price_growth_inside(pl, pu, token)
            for token in TOKENS
        ]
        price_snapshot = [
            self._price_growth_inside(pl, pu, token) for token in TOKENS
        ]
        self.positions[pid] = Position(
            position_id=pid,
            owner=owner,
            tick_lower=tl,
            tick_upper=tu,
            liquidity=liquidity,
            fee_growth_last=snapshot,
            unclaimed=[Fraction(0), Fraction(0)],
            price_lower=pl,
            price_upper=pu,
            price_fee_growth_last=price_snapshot,
        )
        return {"position": self._position_view(pid)}

    def _handle_modify(self, ev: dict[str, Any]) -> dict[str, Any]:
        pos = self._get_position(ev.get("position_id"))
        new_liq = _require_int(ev.get("liquidity"), "liquidity")
        if new_liq < 0:
            raise ReplayError("INVALID_EVENT", "流动性不能为负")
        self._settle(pos)  # 先按旧流动性结清已产生的手续费
        delta = new_liq - pos.liquidity
        if delta:
            if pos.tick_lower is not None and pos.tick_upper is not None:
                self.bit_liq.range_add(pos.tick_lower, pos.tick_upper, delta)
            if pos.price_lower is not None and pos.price_upper is not None:
                self.bit_price_liq.range_add(
                    pos.price_lower, pos.price_upper, delta
                )
        pos.liquidity = new_liq
        return {"position": self._position_view(pos.position_id)}

    def _handle_close(self, ev: dict[str, Any]) -> dict[str, Any]:
        pos = self._get_position(ev.get("position_id"))
        self._settle(pos)
        if pos.liquidity > 0:
            if pos.tick_lower is not None and pos.tick_upper is not None:
                self.bit_liq.range_add(
                    pos.tick_lower, pos.tick_upper, -pos.liquidity
                )
            if pos.price_lower is not None and pos.price_upper is not None:
                self.bit_price_liq.range_add(
                    pos.price_lower, pos.price_upper, -pos.liquidity
                )
        pos.liquidity = 0  # 仓位保留，未领额不动
        return {"position": self._position_view(pos.position_id)}

    def _handle_transfer(self, ev: dict[str, Any]) -> dict[str, Any]:
        pos = self._get_position(ev.get("position_id"))
        new_owner = _require_str(ev.get("new_owner"), "new_owner")
        self._settle(pos)
        old_owner = pos.owner
        pos.owner = new_owner  # 未领额随仓位整体交接
        return {
            "position_id": pos.position_id,
            "previous_owner": old_owner,
            "position": self._position_view(pos.position_id),
        }

    def _handle_claim(self, ev: dict[str, Any]) -> dict[str, Any]:
        pos = self._get_position(ev.get("position_id"))
        claimant = _require_str(ev.get("owner"), "owner")
        if claimant != pos.owner:
            raise ReplayError(
                "NOT_HOLDER",
                f"{claimant} 不是仓位 {pos.position_id} 的当前持有人（持有人为 {pos.owner}）",
            )
        token = _require_token(ev.get("token"))

        self._settle(pos)
        total = pos.unclaimed[token]
        payable = total.numerator // total.denominator  # 向下取整的整数部分
        pos.unclaimed[token] = total - payable          # 零头保留在仓位
        self.paid_total[token] += payable
        return {
            "position_id": pos.position_id,
            "owner": claimant,
            "token": token,
            "amount_paid": payable,
            "remaining_unclaimed": fraction_view(pos.unclaimed[token]),
        }

    def _handle_initialize(self, ev: dict[str, Any]) -> dict[str, Any]:
        value = _lookup_named_or_nested(
            ev, INITIAL_PRICE_KEYS, ("pool", "price_state", "sqrt_price_state")
        )
        if value is None:
            raise ReplayError(
                "INVALID_EVENT", "initialize 事件必须提供 initial_sqrt_price/sqrt_price"
            )
        price = parse_fraction(value, "sqrt_price", positive=True)
        self.sqrt_price = price
        self.config_error = None
        return {
            "sqrt_price": price,
            "initial_sqrt_price": price,
            "sqrt_price_after": price,
            "final_sqrt_price": price,
        }

    def _quote_limit_swap(
        self,
        current: Fraction,
        budget: int,
        min_amount_out: Fraction,
        fee_rate: Fraction,
        limit_price: Fraction | None,
    ) -> dict[str, Any]:
        """只试算、不提交状态的降价换币核心。"""
        active_coords = sorted({
            boundary
            for pos in self.positions.values()
            if pos.liquidity > 0
            and pos.price_lower is not None
            and pos.price_upper is not None
            for boundary in (pos.price_lower, pos.price_upper)
        })

        price_before = current
        total_out = Fraction(0)
        total_net = 0
        total_fee = 0
        remaining = budget
        segments: list[dict[str, Any]] = []
        stop_reason = "gap"

        # 最多经过所有当前非零仓位边界；partial 段会立即结束
        for _iteration in range(len(active_coords) + 2):
            tier_index = bisect_left(active_coords, current) - 1
            if tier_index < 0 or tier_index + 1 >= len(active_coords):
                stop_reason = "gap"
                break

            tier_lower = active_coords[tier_index]
            tier_upper = active_coords[tier_index + 1]
            liquidity = self.bit_price_liq.point_query(tier_lower)
            if not isinstance(liquidity, int) or liquidity <= 0:
                stop_reason = "gap"
                break

            if limit_price is None:
                target_price = tier_lower
            else:
                target_price = max(tier_lower, limit_price)
            if target_price >= current:
                stop_reason = "limit"
                break

            inverse_current = Fraction(1, 1) / current
            inverse_target = Fraction(1, 1) / target_price
            raw_net = Fraction(liquidity) * (inverse_target - inverse_current)
            full_net = ceil_fraction(raw_net)
            full_fee = ceil_fraction(
                Fraction(full_net) * fee_rate / (Fraction(1) - fee_rate)
            )
            full_cost = full_net + full_fee

            if full_cost <= remaining:
                segment_out = Fraction(liquidity) * (current - target_price)
                segments.append({
                    "tier_lower": tier_lower,
                    "tier_upper": tier_upper,
                    "liquidity": liquidity,
                    "price_old": current,
                    "price_new": target_price,
                    "amount_out": segment_out,
                    "raw_net_amount_in": raw_net,
                    "net_amount_in": full_net,
                    "fee_amount": full_fee,
                    "budget_cost": full_cost,
                    "complete_tier": target_price == tier_lower,
                })
                total_out += segment_out
                total_net += full_net
                total_fee += full_fee
                remaining -= full_cost
                current = target_price

                if limit_price is not None and current == limit_price:
                    stop_reason = "limit"
                    break
                # 已到仓位下边界：继续循环。恰在边界时，下一次会取“下方一档”。
                continue

            affordable_net = _max_affordable_net(remaining, fee_rate)
            if affordable_net <= 0:
                stop_reason = "budget"
                break

            # 令精确净投入恰好为最大可负担整数 n：
            # n = L * (1/new - 1/old)，故 1/new = 1/old + n/L。
            new_inverse = inverse_current + Fraction(affordable_net, liquidity)
            new_price = Fraction(1, 1) / new_inverse
            segment_out = Fraction(liquidity) * (current - new_price)
            segment_fee = ceil_fraction(
                Fraction(affordable_net) * fee_rate / (Fraction(1) - fee_rate)
            )
            segment_cost = affordable_net + segment_fee

            segments.append({
                "tier_lower": tier_lower,
                "tier_upper": tier_upper,
                "liquidity": liquidity,
                "price_old": current,
                "price_new": new_price,
                "amount_out": segment_out,
                "raw_net_amount_in": Fraction(affordable_net),
                "net_amount_in": affordable_net,
                "fee_amount": segment_fee,
                "budget_cost": segment_cost,
                "complete_tier": False,
            })
            total_out += segment_out
            total_net += affordable_net
            total_fee += segment_fee
            remaining -= segment_cost
            current = new_price
            stop_reason = "budget"
            break
        else:  # pragma: no cover - 边界数有限，循环必有出口
            stop_reason = "boundary_limit"

        return {
            "filled": total_out > 0 and total_out >= min_amount_out,
            "amount_out": total_out,
            "amount_out_exact": fraction_view(total_out),
            "amount_out_view": fraction_view(total_out),
            "amount_out_floor": total_out.numerator // total_out.denominator,
            "amount_out_integer": total_out.numerator // total_out.denominator,
            "amount1_out": total_out,
            "token1_amount_out": total_out,
            "min_amount_out": min_amount_out,
            "net_amount_in": total_net,
            "net_input": total_net,
            "amount_in_net": total_net,
            "amount0_in_net": total_net,
            "total_net_amount_in": total_net,
            "gross_amount_in": total_net + total_fee,
            "amount0_in": total_net + total_fee,
            "fee_amount": total_fee,
            "total_fee": total_fee,
            "fee": total_fee,
            "fee_token0": total_fee,
            "fee_amount_token0": total_fee,
            "budget": budget,
            "budget_used": budget - remaining,
            "spent_budget": total_net + total_fee,
            "remaining_budget": remaining,
            "unused_budget": remaining,
            "budget_remaining": remaining,
            "unspent_budget": remaining,
            "remaining_amount_in": remaining,
            "sqrt_price_before": price_before,
            "sqrt_price_before_view": fraction_view(price_before),
            "sqrt_price_after": current,
            "sqrt_price_after_view": fraction_view(current),
            "final_sqrt_price": current,
            "final_sqrt_price_view": fraction_view(current),
            "final_price_view": fraction_view(current),
            "sqrt_price_final": current,
            "final_price": current,
            "stop_reason": stop_reason,
            "stopped_by": stop_reason,
            "stopped_reason": stop_reason,
            "segments": segments,
        }

    def _handle_swap(self, ev: dict[str, Any]) -> dict[str, Any]:
        if self.config_error is not None:
            raise self.config_error

        token_in = ev.get("token_in", ev.get("from_token", 0))
        token_in = _require_int(token_in, "token_in")
        if token_in != 0:
            raise ReplayError(
                "INVALID_EVENT",
                "当前仅支持 token0 预算换出 token1（降价 / zeroForOne）",
            )

        budget_value = _first_value(ev, BUDGET_KEYS)
        budget = _require_int(budget_value, "budget")
        if budget < 0:
            raise ReplayError("INVALID_EVENT", "budget 必须是非负整数")

        min_value = _first_value(ev, MIN_OUT_KEYS)
        if min_value is None:
            min_amount_out = Fraction(0)
        else:
            min_amount_out = parse_fraction(
                min_value, "min_amount_out", positive=False
            )
            if min_amount_out < 0:
                raise ReplayError("INVALID_EVENT", "min_amount_out 不能为负")

        fee_rate_value = _first_value(ev, FEE_RATE_KEYS)
        if fee_rate_value is None and ev.get("fee_rate_bps") is not None:
            bps = _require_int(ev.get("fee_rate_bps"), "fee_rate_bps")
            fee_rate = Fraction(bps, 10_000)
        else:
            if fee_rate_value is None:
                fee_rate_value = self.default_fee_rate_value
            if fee_rate_value is None and ev.get("fee_rate_bps") is None:
                raise ReplayError("INVALID_EVENT", "swap 事件必须提供 fee_rate/r")
            if fee_rate_value is None:
                bps = _require_int(ev.get("fee_rate_bps"), "fee_rate_bps")
                fee_rate = Fraction(bps, 10_000)
            else:
                fee_rate = parse_fraction(fee_rate_value, "fee_rate")
        if not (0 <= fee_rate < 1):
            raise ReplayError("INVALID_EVENT", "fee_rate 必须满足 0 <= r < 1")

        limit_value = _first_value(ev, LIMIT_PRICE_KEYS)
        limit_price = None
        if limit_value is not None:
            limit_price = parse_fraction(
                limit_value, "sqrt_price_limit", positive=True
            )

        current = self.sqrt_price
        if current is None:
            override = _first_value(ev, (
                "sqrt_price",
                "current_sqrt_price",
                "initial_sqrt_price",
                "sqrt_price_before",
            ))
            if override is None:
                raise ReplayError(
                    "PRICE_NOT_INITIALIZED",
                    "回放尚未设置初始 sqrt_price；请在请求顶层提供 "
                    "initial_sqrt_price，或先发送 initialize 事件",
                )
            current = parse_fraction(override, "sqrt_price", positive=True)

        if limit_price is not None and limit_price >= current:
            # 对降价 zeroForOne 而言，限价不在当前价下方：没有可成交区间。
            quote = self._quote_limit_swap(
                current, budget, min_amount_out, fee_rate, current
            )
            quote["stop_reason"] = "limit"
            quote["stopped_by"] = "limit"
            quote["reason_detail"] = "limit_price_not_below_current_price"
            self._raise_swap_not_filled(quote)

        quote = self._quote_limit_swap(
            current, budget, min_amount_out, fee_rate, limit_price
        )
        if not quote["filled"]:
            if quote["amount_out"] == 0:
                if not any(
                    p.liquidity > 0 and p.price_lower is not None
                    for p in self.positions.values()
                ):
                    quote["reason_detail"] = "no_active_price_liquidity"
                elif quote["stop_reason"] == "budget":
                    quote["reason_detail"] = "budget_too_small_for_integer_input_or_fee"
                elif quote["stop_reason"] == "limit":
                    quote["reason_detail"] = "limit_reached_before_positive_fill"
                else:
                    quote["reason_detail"] = "liquidity_gap"
            else:
                quote["reason_detail"] = "amount_out_below_minimum"
            self._raise_swap_not_filled(quote)

        # 成交后才提交终价和每段整数手续费；低于最低量时上面已整体抛出。
        self.sqrt_price = quote["sqrt_price_after"]
        total_fee = quote["fee_amount"]
        self.charged_total[0] += total_fee
        for segment in quote["segments"]:
            liquidity = segment["liquidity"]
            self.bit_price_fee[0].range_add(
                segment["tier_lower"],
                segment["tier_upper"],
                Fraction(segment["fee_amount"], liquidity),
            )

        quote.update({
            "status_detail": "filled",
            "token_in": 0,
            "token_out": 1,
            "fee_token": 0,
        })
        return quote

    @staticmethod
    def _raise_swap_not_filled(quote: dict[str, Any]) -> None:
        amount_out = quote["amount_out"]
        if amount_out == 0:
            code = "ZERO_AMOUNT_OUT"
            message = "限价换币未能产生兑出量，池价与手续费账目未改变"
        else:
            code = "INSUFFICIENT_AMOUNT_OUT"
            message = (
                f"兑出量 {amount_out} 低于最低要求 {quote['min_amount_out']}，"
                "本次换币不成交，池价与手续费账目未改变"
            )
        raise ReplayError(code, message, details=quote)

    def _handle_fee(self, ev: dict[str, Any]) -> dict[str, Any]:
        tick = _require_int(ev.get("tick"), "tick")
        token = _require_token(ev.get("token"))
        amount = _require_int(ev.get("amount"), "amount")
        if amount < 0:
            raise ReplayError("INVALID_EVENT", "手续费金额不能为负")

        active_liquidity = self.bit_liq.point_query(tick)
        if active_liquidity <= 0:
            raise ReplayError(
                "NO_LIQUIDITY", f"价格档 {tick} 没有活跃仓位，手续费无法分摊"
            )

        # tick 落在段 [coords[i], coords[i+1])，对该段累加 fee growth
        i = bisect_right(self.coords, tick) - 1
        if i < 0 or i + 1 >= len(self.coords):
            # 理论上不会发生：有流动性就说明 tick 落在某个仓位区间内
            raise ReplayError(
                "NO_LIQUIDITY", f"价格档 {tick} 不在任何已知仓位区间内"
            )
        seg_left, seg_right = self.coords[i], self.coords[i + 1]
        delta_growth = Fraction(amount, active_liquidity)
        self.bit_fee[token].range_add(seg_left, seg_right, delta_growth)
        self.charged_total[token] += amount
        return {
            "tick": tick,
            "token": token,
            "amount": amount,
            "active_liquidity": active_liquidity,
            "fee_growth_delta": str(delta_growth),
        }

    # ------------------------------- 主流程 ------------------------------ #
    def replay(self) -> dict[str, Any]:
        handlers = {
            "open": self._handle_open,
            "modify": self._handle_modify,
            "close": self._handle_close,
            "transfer": self._handle_transfer,
            "claim": self._handle_claim,
            "fee": self._handle_fee,
            "swap": self._handle_swap,
            "limit_swap": self._handle_swap,
            "limit-swap": self._handle_swap,
            "limitSwap": self._handle_swap,
            "swap_limit": self._handle_swap,
            "swapLimit": self._handle_swap,
            "initialize": self._handle_initialize,
            "initialize_pool": self._handle_initialize,
            "init": self._handle_initialize,
            "init_pool": self._handle_initialize,
            "set_price": self._handle_initialize,
            "price": self._handle_initialize,
        }
        raw = self.raw_events if isinstance(self.raw_events, list) else []
        results: list[dict[str, Any]] = []

        for seq, ev in enumerate(raw):
            try:
                if not isinstance(ev, dict):
                    raise ReplayError("INVALID_EVENT", "事件必须是 JSON 对象")
                event_type = ev.get("type")
                handler = handlers.get(event_type)
                if handler is None:
                    raise ReplayError(
                        "UNKNOWN_EVENT_TYPE",
                        f"未知事件类型 {event_type!r}，"
                        f"支持：{sorted(handlers)}",
                    )
                data = handler(ev)
                results.append(
                    {"seq": seq, "status": "accepted", "event": ev, **data}
                )
            except ReplayError as exc:
                # 拒绝时不做任何状态改动，余额照旧；details 可携带试算结果/原因
                error_result = {
                    "seq": seq,
                    "status": "rejected",
                    "event": ev if isinstance(ev, dict) else {"raw": str(ev)},
                    "error_code": exc.code,
                    "error": exc.message,
                    "reason": exc.code,
                }
                if exc.details:
                    error_result.update(exc.details)
                results.append(error_result)

        return {
            "event_count": len(raw),
            "accepted_count": sum(1 for r in results if r["status"] == "accepted"),
            "rejected_count": sum(1 for r in results if r["status"] == "rejected"),
            "sqrt_price": self.sqrt_price,
            "final_sqrt_price": self.sqrt_price,
            "pool_state": {"sqrt_price": self.sqrt_price},
            "config_error": (
                {
                    "error_code": self.config_error.code,
                    "error": self.config_error.message,
                }
                if self.config_error is not None
                else None
            ),
            "results": results,
            "final_positions": [
                self._position_view(pid) for pid in sorted(self.positions)
            ],
            "summary": self._summary(),
        }

    def _summary(self) -> dict[str, Any]:
        unclaimed_sum = [
            sum((p.unclaimed[t] for p in self.positions.values()), Fraction(0))
            for t in TOKENS
        ]
        return {
            "charged_total": {TOKEN_NAMES[t]: self.charged_total[t] for t in TOKENS},
            "paid_total": {TOKEN_NAMES[t]: self.paid_total[t] for t in TOKENS},
            "unclaimed_total": {
                TOKEN_NAMES[t]: fraction_view(unclaimed_sum[t]) for t in TOKENS
            },
            "positions_count": len(self.positions),
            "active_positions": sum(
                1 for p in self.positions.values() if p.liquidity > 0
            ),
        }
