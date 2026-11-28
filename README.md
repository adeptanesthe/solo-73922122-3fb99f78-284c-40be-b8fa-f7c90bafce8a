# 期权到期轧差试算 API

离线试算单只股票的期权到期交收。按柜台最新累计回报，求：

1. 最少期初补款；
2. 各档追加行权手数（空头指派 / 已受理手数必须交收，被拒手数不可再选）；
3. 两个交收批次结束后的现金、持股余额。

金额一律整数分，每手 100 股。

## 业务规则

- 一单一只股票；期初可用现金、期初持股均非负。
- 至多 12 档期权，每档是 `short_assignment`（空头已被指派）或 `long`（可行权多头）。
- 每档标注看涨 / 看跌、行权价（分）、手数、交收批次（1 或 2）。
- 多头合计手数 ≤ 20。
- 两个批次按 1 → 2 依次轧差；每批结束时现金和持股都必须 ≥ 0。批内顺序不影响结果。
- 柜台按档上报“累计受理手数 / 累计拒绝手数”：
  - 两个计数都只增不减；
  - 两者之和 ≤ 该档手数；
  - 空头指派档不接受多头回报；
  - 一次提交多档时整批原子生效，任一档非法则全部不落库。
- 已受理手数必须交收；被拒手数不能再选；其余手数可整手部分行权。
- 补款只补现金，无法补券。若任何行权选择都无法让每批期末持股非负，返回无解
  （`minimum_top_up_cents = null`，`reason = "share_shortfall"`，并给出
  `best_case_ending_shares` 说明各批最好能到多少股）。此时柜台回报历史仍可查询。

求解目标按优先级：补款最少 → 追加行权手数最少 → 期末现金最多 → 按输入档位顺序的
字典序最小方案。求解按批次先做 Pareto 剪枝再合并，输入上限（12 档 / 20 手多头）下
实测约 2 ms，且与穷举结果做了随机对拍。

### 拆档录入与分组共用搜索

同一组合的期权可能在不同试算单里拆成不同档位录入（例如一张单录 4 手看涨多头，
另一张单录成 3 手 + 1 手两档）。两张单期初钱券相同，且按「交收批次、空头指派/
多头、看涨/看跌、行权价」汇总后的总手数、累计受理与累计拒绝也相同时，两单面对
的是同一个优化问题：

- 昂贵的两批 Pareto 前沿与完整组合搜索只做一次，结果按试算条件放进进程内 LRU
  缓存（**最多 8 组**，线程安全）；命中时直接跳过完整搜索。
- 命中后仍按**本单各原档**的可行手数区间 `[累计受理, 手数 - 累计拒绝]` 把组级
  方案拆回各档，并按本单输入顺序做字典序并列裁决，因此逐档手数、逐批余额与
  缺券诊断与独立试算完全一致。
- 柜台回报仍按原档登记，用本单更新后的条件试算；每次回报当时的补款或无解摘要
  写入本单回报历史（`GET /scenarios/{id}/reports` 的 `summary` 字段）。
- 缓存命中/未命中统计可通过 `app.domain.trial_cache_stats()` 查看
  （`hits` / `misses` / `size`），`reset_trial_cache()` 可清空。

## 运行

### Docker Compose

```bash
docker compose up --build
```

服务监听 `http://localhost:8000`（可用 `PORT` 环境变量改宿主端口）。

### 本地

```bash
python3 -m venv .venv && . .venv/bin/activate
pip install -r requirements-dev.txt
uvicorn app.main:app --reload
pytest -q
```

## 在 /docs 演示

打开 `http://localhost:8000/docs`。

### 演示一：标准建单 + 柜台回报

1. `POST /demo/scenarios`（**ops** 分组）→ Try it out → Execute，建一张演示单，
   响应里的 `scenario_id` 可用。
2. `POST /scenarios/{scenario_id}/reports` → Try it out，填入：

   ```json
   {"reports": [
     {"leg_id": "L1", "accepted_lots": 1, "rejected_lots": 1},
     {"leg_id": "L2", "rejected_lots": 1}
   ]}
   ```

   执行后响应里的 `evaluation` 即为重算结果：`minimum_top_up_cents`、
   `leg_plans`（各档追加行权手数）、`batches`（逐批余额）。
3. 再把 `L1` 的累计拒绝改成 3 执行一次，即可看到“补钱也缺券”的无解结果；
   `GET /scenarios/{scenario_id}/reports` 仍返回完整回报历史，每条记录的
   `summary` 是当时的补款或无解摘要。

### 演示二：同一组合两种拆档 + 其中一单收到回报

用 `POST /scenarios` 分别建两张期初钱券完全相同的单。单 A 把多头录成一档：

```json
{
  "opening_cash_cents": 300000,
  "opening_shares": 0,
  "legs": [
    {"leg_id": "S1", "kind": "short_assignment", "option_type": "call",
     "strike_cents": 4800, "contracts": 2, "batch": 1},
    {"leg_id": "L1", "kind": "long", "option_type": "call",
     "strike_cents": 4500, "contracts": 4, "batch": 1}
  ]
}
```

单 B 把同一档 4 手多头拆成 3 手 + 1 手两档（汇总手数/受理/拒绝一致）：

```json
{
  "opening_cash_cents": 300000,
  "opening_shares": 0,
  "legs": [
    {"leg_id": "S1", "kind": "short_assignment", "option_type": "call",
     "strike_cents": 4800, "contracts": 2, "batch": 1},
    {"leg_id": "L1a", "kind": "long", "option_type": "call",
     "strike_cents": 4500, "contracts": 3, "batch": 1},
    {"leg_id": "L1b", "kind": "long", "option_type": "call",
     "strike_cents": 4500, "contracts": 1, "batch": 1}
  ]
}
```

对比两单响应：`minimum_top_up_cents`、`total_additional_exercise_lots`、
`batches` 完全相同；单 B 的 `leg_plans` 按其原档 `L1a`/`L1b` 和输入顺序给出
逐档手数。第二单建单时分组条件命中缓存，跳过完整两批搜索（可用
`trial_cache_stats()` 的 `hits` 验证）。

再对单 B 提交回报 `POST /scenarios/{单B id}/reports`：

```json
{"reports": [{"leg_id": "L1a", "accepted_lots": 1, "rejected_lots": 1}]}
```

回报按原档登记并用更新后的条件重算；`GET /scenarios/{单B id}/reports` 的
`summary` 记录了当时的补款摘要。

也可以直接 `POST /scenarios` 录入自定义场景（请求体示例已内置在 Swagger UI）。

## 接口一览

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| POST | `/scenarios` | 建单并首次试算 |
| GET | `/scenarios` | 列出试算单 |
| GET | `/scenarios/{id}` | 按最新回报重算 |
| POST | `/scenarios/{id}/reports` | 提交累计受理/拒绝回报并重算 |
| GET | `/scenarios/{id}/reports` | 回报历史（含每次回报后的试算摘要） |
| DELETE | `/scenarios/{id}` | 删除试算单（演示用） |
| POST | `/demo/scenarios` | 建演示单 |
| GET | `/health` | 健康检查 |

错误约定：`422` 输入结构/业务上限不合法；`403` 对空头档回报；`404` 单号或档位不存在；
`409` 累计计数减少、合计超手数、同批重复档位。

## 存储

内存存储、进程内线程安全，重启即清空；适合离线试算与演示，不用于生产持久化。
