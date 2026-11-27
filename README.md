# 集中流动性单池手续费回放服务

做市商转让集中流动性（Uniswap V3 风格）仓位时，需要核清每笔手续费还剩多少、
归谁领取。本服务用 FastAPI 从**空池**按序回放一段单池合成流水，精确复现
开仓、增减整数流动性、转让、领取、按价格档（tick）拆好的单币手续费，以及
token0 预算换 token1 的有理数平方根价格限价试算全过程。

## 业务规则

1. **整数最小单位记账**：流动性与手续费金额都是非负整数；手续费以最小单位整数入账。
2. **按在档流动性比例精确分摊**：某 tick 入账一笔手续费时，按当时所有覆盖该 tick
   的仓位流动性占比分配。全程使用 `Fraction` 精确分数，无浮点误差。
3. **左闭右开区间**：仓位覆盖 `[tick_lower, tick_upper)`，tick 等于 `tick_upper`
   时该仓不参与分摊。
4. **入账不扫仓位**：手续费只对全局 fee growth 做一次 Fenwick 树区间更新（O(log T)），
   各仓在被触碰或出报表时才按 `L × (区间 fee growth 增量)` 惰性结算到汇总，
   不存在逐仓扫描。
5. **减仓到零保留未领额**：`modify` 到 0 或 `close` 只撤流动性，仓位记录与未领手续费
   原样保留；之后重新加流动性不追溯撤仓期间的旧账。
6. **转让随仓交接**：`transfer` 只更换持有人，未领额整体交给新持有人，原持有人再领取
   会被拒绝。
7. **领取只付整数部分**：仅当前持有人可领取，实付为未领额向下取整的整数部分，
   最小单位以下的零头（分数部分）留在仓位继续累积。
8. **拒绝不变更状态**：任何被拒绝的事件（非持有人、仓位不存在、该档无流动性等）
   都不会改动余额，响应中携带拒绝原因。
9. **限价换币全程有理数**：初始价、仓位边界价、限价和费率 `r` 都可写成分数字符串、
   小数或 `{numerator, denominator}`；降价换币按非零仓位边界分段，边界向下时使用
   下方一档流动性。换币手续费是 token0，并进入既有未领/领取账目。

## 事件类型

`POST /api/v1/replay` 的 `events` 按时间顺序逐条处理：

| type | 必填字段 | 说明 |
|---|---|---|
| `open` | `position_id`, `owner`, `tick_lower`, `tick_upper`, `liquidity` | 开仓，流动性须为正整数，`tick_lower < tick_upper` |
| `modify` | `position_id`, `liquidity` | 调整为指定整数流动性（可增减，可为 0） |
| `close` | `position_id` | 流动性撤到 0，仓位与未领额保留 |
| `transfer` | `position_id`, `new_owner` | 更换持有人，未领额随仓交接 |
| `claim` | `position_id`, `owner`, `token` | 持有人领取该 token 手续费的整数部分 |
| `fee` | `tick`, `token`, `amount` | 在某 tick 入账一笔单币手续费（token 取 `0`/`1`） |
| `initialize` | `sqrt_price` 或 `initial_sqrt_price` | 设置池的初始有理数平方根价格 |
| `swap` | `budget`, `min_amount_out`, `fee_rate`/`r`, `sqrt_price_limit` | token0 整数预算降价换 token1；可带有理数价格边界仓位 |

开仓仍支持原 `tick_lower`/`tick_upper`；要参与换币，可另给
`sqrt_price_lower`/`sqrt_price_upper`（也接受 `price_lower`/`price_upper`、
`lower_sqrt_price`/`upper_sqrt_price` 等别名）。初始价也可以放在请求顶层
`initial_sqrt_price`，这样可省略 `initialize` 事件。

拒绝错误码：`INVALID_EVENT`、`UNKNOWN_EVENT_TYPE`、`POSITION_EXISTS`、
`POSITION_NOT_FOUND`、`NOT_HOLDER`、`NO_LIQUIDITY`、`PRICE_NOT_INITIALIZED`、
`ZERO_AMOUNT_OUT`、`INSUFFICIENT_AMOUNT_OUT`。

未领额以精确分数返回，例如 `"20/3"`，同时给出 `numerator`、`denominator`
与 `integer_floor`（可领取的整数部分）。

## 限价换币（token0 → token1）

`swap` 事件在当前池价上只向降价方向试算。这里的价格 `p` 是有理数平方根价格，
例如 `2`、`"1/2"`、`"997/1000"` 或
`{"numerator": 997, "denominator": 1000}`。

对一个流动性为 `L` 的价格段，从旧价 `p_old` 降到新价 `p_new < p_old`：

```text
token1 兑出量       y = L × (p_old - p_new)
token0 精确净投入   x = L × (1/p_new - 1/p_old)
整数净投入          net = ceil(x)
手续费              fee = ceil(net × r / (1-r))
本段落预算占用      net + fee
```

`budget` 是包含手续费的非负整数。系统逐段判断整段成本是否可由剩余预算支付；
不能支付整段时，求最大的整数 `n`，使

```text
n + ceil(n × r/(1-r)) <= remaining_budget
```

并令 `1/p_new = 1/p_old + n/L`，从而在该段内尽可能降价。停止原因
`stop_reason` 为：

- `limit`：到达 `sqrt_price_limit`；
- `gap`：到达当前非零仓位边界后，下方一档没有流动性；
- `budget`：剩余预算不足以再增加一个整数净投入及对应手续费。

降价分段只使用当时 `liquidity > 0` 仓位的边界。价格恰好位于边界并继续向下时，
使用边界**下方一档**的 `L`。成交结果包含精确 `amount_out`、`net_amount_in`、
`fee_amount`、`remaining_budget`、`sqrt_price_after`/`final_sqrt_price` 和逐段
`segments`；下一笔 `swap` 自动从该终价继续。

每段整数手续费 `fee` 会计入 token0 的现有手续费账目，并按该段各仓流动性比例
进入仓位的 `unclaimed.token0`，持有人仍用原 `claim` 事件领取。若 `amount_out`
为零，或精确兑出量低于 `min_amount_out`，该 `swap` 事件以
`ZERO_AMOUNT_OUT` / `INSUFFICIENT_AMOUNT_OUT` 拒绝；终价和手续费账均保持交易前
状态，响应中仍附带试算值与具体原因。

JSON 中整数分数直接输出为整数，非整数分数紧凑输出为 `"分子/分母"`；
`amount_out_exact`、`final_sqrt_price_view` 等字段始终提供
`{fraction,numerator,denominator,integer_floor}` 视图。

### 换币调用示例

```bash
curl -s -X POST http://localhost:8000/api/v1/replay \
  -H 'Content-Type: application/json' \
  --data @examples/swap_events.json
```

该示例的第一笔交换从 `2` 降到 `1/2`，依次使用 `L=100` 和边界下方 `L=40`：

```text
amount_out=120, net_amount_in=90, fee_amount=11,
remaining_budget=99, final_sqrt_price=1/2
```

第二笔自动从 `1/2` 开始，使用再下方一档 `L=20`，成交 `5` 个 token1、
净投入 `40`、手续费 `5`、未用预算 `5`，终价 `1/4`。三仓随后分别领取
`6`、`5`、`5` 个 token0 手续费。

最低兑出量不足的内联示例（试算为 `9400/97 ≈ 96.907`，低于 `97`，因此拒绝且不入账）：

```bash
curl -s -X POST http://localhost:8000/api/v1/replay \
  -H 'Content-Type: application/json' \
  -d '{
    "events": [
      {"type": "initialize", "sqrt_price": "2"},
      {"type": "open", "position_id": "A", "owner": "alice",
       "sqrt_price_lower": "1", "sqrt_price_upper": "3", "liquidity": 100},
      {"type": "swap", "budget": 53, "min_amount_out": 97,
       "fee_rate": "1/10", "sqrt_price_limit": "1"}
    ]
  }'
```

## 快速开始（Docker Compose）

```bash
docker compose up --build
# 服务监听 http://localhost:8000，交互式文档：/docs
```

## 直接运行（无 Docker 时）

```bash
python3 -m pip install -r requirements.txt
python3 -m uvicorn app.main:app --host 0.0.0.0 --port 8000
```

## API 调用示例

健康检查：

```bash
curl http://localhost:8000/health
# {"status":"ok"}
```

回放示例流水（文件见 `examples/sample_events.json`）：

```bash
curl -s -X POST http://localhost:8000/api/v1/replay \
  -H 'Content-Type: application/json' \
  --data @examples/sample_events.json
```

内联最小示例——两个同档仓位按 1:2 分摊 10 个最小单位，各自只能领取整数部分：

```bash
curl -s -X POST http://localhost:8000/api/v1/replay \
  -H 'Content-Type: application/json' \
  -d '{
    "events": [
      {"type": "open", "position_id": "A", "owner": "alice",
       "tick_lower": 0, "tick_upper": 10, "liquidity": 1},
      {"type": "open", "position_id": "B", "owner": "bob",
       "tick_lower": 0, "tick_upper": 10, "liquidity": 2},
      {"type": "fee", "tick": 5, "token": 0, "amount": 10},
      {"type": "claim", "position_id": "A", "owner": "alice", "token": 0},
      {"type": "claim", "position_id": "B", "owner": "bob", "token": 0}
    ]
  }'
```

返回要点：A 实付 `3`（零头 `1/3` 留存），B 实付 `6`（零头 `2/3` 留存），
`charged_total = paid_total + unclaimed_total` 守恒。

Python 调用：

```python
import requests

resp = requests.post(
    "http://localhost:8000/api/v1/replay",
    json={"events": [...]},
    timeout=10,
)
for item in resp.json()["results"]:
    if item["status"] == "accepted" and item["event"]["type"] == "claim":
        print(item["position_id"], "实付", item["amount_paid"])
    elif item["status"] == "rejected":
        print("拒绝", item["seq"], item["error_code"], item["error"])
```

## 响应结构

- `results[]`：与入参等长、同序。每条含 `seq`、`status`（`accepted`/`rejected`）、
  原 `event`；领取事件含 `amount_paid` 与 `remaining_unclaimed`，
  换币事件含上文列出的精确成交/试算字段，拒绝事件含 `error_code` 与 `error`。
- `sqrt_price` / `final_sqrt_price`：回放结束时的池价；没有初始化时为 `null`。
- `final_positions[]`：各仓位期末持有人、流动性、tick/有理数价格边界与两个 token
  的精确未领额。
- `summary`：入账总额、实领总额、未领总额（分数）及仓位计数。换币手续费计入
  token0 的 `charged_total`。

## 测试

```bash
python3 -m pip install -r requirements.txt -r requirements-dev.txt
python3 -m pytest
```

覆盖：比例精确分摊、左闭右开边界、零头留存与凑整再领、减仓/清仓保留未领额、
转让交接与原持有人拒绝、无流动性拒绝、参数校验、手续费守恒不变量、API 层、
限价换币跨档/边界下方流动性/预算内分段凑整/最低兑出量回滚/空档停止/下一笔沿用
终价/换币手续费按比例可领等。

## 目录结构

```
app/            FastAPI 应用与回放引擎（engine.py 为核心，纯标准库数据结构）
tests/          pytest 自测
examples/       可直接 curl 的示例流水
Dockerfile / docker-compose.yml
```
