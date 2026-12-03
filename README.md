# 撤展开工单服务（FastAPI + SQLite · 单场撤展 + 排车调度）

一副支架可能托着几件展品。本服务为**单场撤展**提供支架-展品承托台账与开工单能力：
按件登记已就位展品及其**各自能独立承托它**的支架（任一副即可承重，互为冗余），
落地件承托列表可留空；只给原位件发单；并发领单按入账时状态核对，
保证同一件不会有两张在办单、在场件不会失去最后一个支架；
工人凭当前单号报拆完，或确认件仍在原位后撤单（恢复支架资格、旧单回报退回）；
`/api/checklist` 开拆清单在单份已入账快照上列出可领单的件，并标注拆每副支架会让哪些件失托。

**撤展排车（2026-12 新增）**：调度员为去同一库房的展品排车——每场登记至多 **3 辆车**及各自
**固定载重上限**（正整数千克）；一张排车单填至多 **16 个件号 + 实称重量**（正整数千克）；
算单沿用同一份已入账状态，只把**已报拆完且未装车**的件分给**尚未确认**的车，
用精确回溯求出**载重内能带走最多件**的排车单，并逐条说明其余件为何没排上；
装车口凭**排车单号 + 车号**对整车确认（同单同车重报取原结果；车或任一件已被别的单确认
则 409 冲突、整车退回；同单其他无冲突车仍可分别确认）。全部排车数据落在同一 SQLite 卷，
容器重启后仍可查询与确认。

- 技术栈：FastAPI 0.165 + Pydantic v2 + 标准库 `sqlite3`（WAL）+ Uvicorn
- 演示文档：启动后打开 **http://localhost:8000/docs**（另有内置中文控制台 http://localhost:8000/ ，含排车面板）
- 编排：`docker compose up --build` 即可启动，SQLite 文件挂载在宿主机 `./data/teardown.db`

---

## 1. 快速开始

### 方式 A：Docker Compose（交付方式）

```bash
docker compose up --build
# 服务：http://localhost:8000
# Swagger：http://localhost:8000/docs
# 中文演示控制台：http://localhost:8000/
# 健康检查：http://localhost:8000/healthz
```

容器首次启动会自动写入演示场景（`SEED_DEMO=true`）：

| 件 | 名称 | 承托支架（各自独立） | 说明 |
|---|---|---|---|
| P-01 | 青铜鼎 | S-A、S-B | 双支架冗余 |
| P-02 | 青瓷莲瓶 | **仅 S-A** | 清单中 S-A 被标红：拆 S-A 会让 P-02 失去最后支架 |
| P-03 | 石雕坐佛 | S-C、S-D | 双支架冗余 |
| P-04 | 铸铜落地雕塑 | （空，落地件） | 可直接领单 |
| P-05 | 漆木盘 | S-B、S-C | 双支架冗余 |

排车调度演示数据（同一次种子写入，幂等）：

| 车号 | 名称 | 固定载重上限 |
|---|---|---|
| T-01 | 一号主力车 | 2000 kg |
| T-02 | 二号中车 | 1200 kg |
| T-03 | 三号小车 | 800 kg |

另有 **D-01…D-09 共 9 件已通过工单流程报拆完**的排车候选件（青铜大鼎耳、青瓷莲瓶拆件、
石雕佛头、铸铜落地座、漆木盘包装件、织锦卷轴、铜鹤灯、樟木箱、铜镜架），各带一张
`completed` 工单与审计记录；实称重量在排车请求中填写（下文 curl 给出一组可直接复现的重量）。

数据库文件位于 `./data/teardown.db`（含 `-wal/-shm`）。清空并重建演示数据：

```bash
curl -X POST http://localhost:8000/api/admin/reset -H 'Content-Type: application/json' -d '{"confirm": true}'
```

在容器内跑两组自测（脚本仅用 Python 标准库）：

```bash
# 基线两组规定场景（并发领单 / 撤单重领），36 项断言
docker compose exec teardown-api python scripts/self_test.py http://127.0.0.1:8000
# 排车调度专项 39 项断言（车辆上限/边界/优化对照/确认幂等/跨单冲突/重启前链路）；
# 该脚本开头会调用 /api/admin/reset 重建确定性演示场景，可反复执行
docker compose exec teardown-api python scripts/dispatch_self_test.py http://127.0.0.1:8000
```

### 方式 B：本地虚拟环境

```bash
python3 -m venv .venv                 # 若系统 ensurepip 缺失，见下方“环境备注”
.venv/bin/python -m pip install -r requirements-dev.txt
./scripts/run_local.sh                # 等价于 uvicorn app.main:app --host 0.0.0.0 --port 8000
```

> 本仓库构建环境是 Debian 12 + Python 3.11.2，系统无 `pip/venv` 引导时，
> 可用 `python3 -m venv --without-pip .venv` 后用 [get-pip.py](https://bootstrap.pypa.io/get-pip.py)
> 在 venv 内引导 pip，再安装依赖。Docker 构建不受影响（官方 `python:3.11-slim` 自带 pip）。

### 自测与回归

```bash
.venv/bin/python -m pytest                 # 27 个测试：13 个基线回归 + 14 个排车调度
.venv/bin/python scripts/self_test.py      # 基线两组 HTTP 场景（需先启动服务），36 项
.venv/bin/python scripts/dispatch_self_test.py   # 排车专项 HTTP 场景，39 项（会重置演示库）
```

两个 HTTP 自测脚本都会用唯一 tag 自建场景，可反复对任意环境运行；
结构化结果分别写入 `test-results/self_test_report.json` 与
`test-results/dispatch_self_test_report.json`，走查转录见
`test-results/walkthrough_transcript.txt`，重启核对见 `test-results/restart_check.log`。

---

## 2. 业务模型与关键规则

```
stands（支架） 1 ──< piece_stands >── 1 pieces（展品件）
                    关系语义：该支架可“独立”承托该件（集合内任一副单独成立）
pieces 1 ──< orders（工单）
orders.status: active（在办）→ completed（凭当前单号报拆完）
                             ↘ cancelled（确认仍在原位后撤单）
```

- 件状态：`in_place`（原位，可领单）→ `active`（已有在办单）→ `done`（已报拆完离场）；
  撤单后 `active → in_place`。
- **领单核对（事务内按最新入账状态）**：
  1. 件必须存在且为 `in_place`；`active` 返回 409 `PIECE_ALREADY_HAS_ACTIVE_ORDER`
     （响应里带当前单号），`done` 返回 409 `PIECE_DISMANTLED`。
  2. 同一件至多一张 `active` 工单：应用状态检查 + SQLite 部分唯一索引
     `ux_orders_active_piece ON orders(piece_id) WHERE status='active'` 双保险，
     并发双领的落败方得到 409 `DUPLICATE_ACTIVE_ORDER`/`PIECE_ALREADY_HAS_ACTIVE_ORDER`。
  3. 领单可带 `stand_code` 绑定本单先行拆除/占用的支架（必须是该件已登记的承托支架）。
     工单先落账，随后在同一 `BEGIN IMMEDIATE` 事务内对**所有在场件**
     （`status != done`，含在办件自身——“报拆完前它自己仍须有承托”）做安全核对：
     剔除所有在办单已绑定的支架后，每个非落地件仍至少有一副可用支架，
     否则整笔领单回滚并返回 409 `LAST_SUPPORT_LOST`，`details.violations` 点名失托件。
- **报拆完**：`POST /api/orders/{order_no}/complete`。单号必须是当前 `active` 单；
  旧单号、已完工/已撤单的单号一律 409 `ORDER_NOT_ACTIVE`（“旧单回报退回”），
  并在响应中给出该件当前在办单号（如有）。成功后件置 `done`，绑定支架随工单关闭自动释放。
- **撤单**：`POST /api/orders/{order_no}/cancel`（调用即表示“确认该件仍在原位”，
  可带 `confirm_in_place`/`reason`）。成功后件回 `in_place`、支架占用资格恢复，
  可立即重新领单并获得**新单号**；此后旧单号的完工/撤单回报均被拒。
- **开拆清单** `GET /api/checklist`：在单个 SQLite 只读快照事务中完成全部计算，
  响应带 `snapshot.revision` 与模式说明；计算期间发生的领单/完工不会混入同一份清单。
  内容包括：
  - `claimable_pieces`：全部原位可领单件，含每副支架的占用状态、
    以及每个绑定选项的 `safe_to_bind` 推演（绑定它会不会让任何件失托）；
  - `stand_impacts`：逐支架列出直接承托的在场件、`would_lose_support`、
    `would_strand`（拆掉它后失去最后支架的件）与 `danger` 标记和中文 `headline`；
  - `active_orders`、`summary` 计数与规则说明。
- 所有写动作追加到 `audit_events`，`GET /api/audit` 可查单场撤展记录。

> 语义说明：规格中“领单后该件即不再算支架（依赖统计）……但报拆完前它自己仍须有承托”
> 与“拆哪副支架会让哪些件失去承托”的标注，在本实现中落地为
> **领单时对所选支架的占用记账 + 全局最后支架安全核对**：
> 清单的 what-if 推演与领单事务使用同一个安全函数 `safety_violations`，
> 因此“清单上标红的危险绑定”在领单时必然被拒，而撤单会撤销该占用。
> 领单不带 `stand_code` 时只开立件级工单、不占用支架，安全核对仍作为全局不变量守护执行。

---

## 3. 排车调度：车辆登记 → 最优排车单 → 装车口整车确认

```
trucks（车，每场 ≤3，capacity_kg 固定正整数）
  │ 1
  │
  │ N
dispatch_orders（排车单 DP-YYYYMMDD-####）1 ──< dispatch_trucks（单×车车次，整车确认单位）
  │ 1                                              │ 1
  │ N                                              │ N
dispatch_items（≤16 个件号+实称重量；outcome: scheduled/unscheduled/ineligible）
                   └─ piece_id → pieces（只取 status='done' 且未 loaded）
dispatch_trucks.status: planned → confirmed（装车口凭 单号+车号 整笔确认）
```

### 3.1 规则落地（逐条对应任务）

1. **登记车辆**：`POST /api/trucks` `{code, capacity_kg, name?, note?}`；
   `capacity_kg` 必须是 ≥1 的整数（千克）；车号唯一（重复 409 `TRUCK_EXISTS`）；
   本场已有 3 辆车再登记 → 409 `TRUCK_LIMIT_REACHED` 并回带现有车辆。
   载重是车辆的固定属性，开单时在 `dispatch_trucks.capacity_kg` 留快照，不随单改动。
2. **一次排车**：`POST /api/dispatch-orders`，`items` 长度 1–16，每行
   `{piece_code, weight_kg}`，`weight_kg` 为正整数（0/负数/小数/缺失 → 422）；
   同单件号重复 → 400 `DUPLICATE_PIECE_IN_DISPATCH`；可带 `truck_codes` 子集
   （留空 = 本场所有**尚未整车确认**的登记车），指定不存在车号 → 404。
3. **同一份已入账状态 + 准入**：算单在单个 `BEGIN IMMEDIATE` 写事务内重读最新状态；
   逐件判定并在响应 `items`/`ineligible_items` 中给出结局：
   - 件号不存在 → `PIECE_NOT_REGISTERED`；
   - `pieces.status != done`（原位/在办，即还没走既有工单报拆完）→ `NOT_DISMANTLED`；
   - 已被某张已确认车次装车（`dispatch_items.loaded=1`）→ `ALREADY_LOADED`（回带冲突单号/车号）；
   - 其余进入优化。
4. **最多件优化**：`app/dispatch.py::solve_packing` 对 ≤16 件 × ≤3 车做
   “重量降序 + 回溯分支限界 + 同剩余容量车对称剪枝”的**精确**求解，
   目标键 `(已装件数, 总重量)` 取最大（件数第一，同件数尽量装满，结果确定可复现）。
   响应 `optimization` 给出算法、搜索节点数、候选/准入/已排/未排/不符计数与最优件数；
   `trucks[]` 是每车装载清单（件号、重量、合计、剩余、装载率）。
   对每个未排准入件，`unscheduled_items[].capacity_detail` 逐车列出
   上限/方案剩余/该件重量/缺口，并给中文原因（例如“1600kg 超过最优方案中
   T-01 剩余 40kg、T-02 剩余 5kg、T-03 剩余 235kg，缺口分别…”）。
   优化器正确性由 `tests/test_dispatch.py::test_optimizer_matches_bruteforce_random_cases`
   与 60 组随机小例的 `itertools` 暴力枚举对照保证。
5. **装车口整车确认**：`POST /api/dispatch-orders/{dispatch_no}/trucks/{truck_code}/confirm`
   （body 可空或 `{worker,note}`）；等价 body 接口 `POST /api/dispatch-confirm`
   `{dispatch_no, truck_code, worker?}`；另有路径别名
   `POST /api/dispatch-orders/{dispatch_no}/confirm`（body 带 `truck_code`）与中文路径
   `POST /api/装车确认`。
   - 排车单/车号不在单上 → 404 `DISPATCH_NOT_FOUND` / `DISPATCH_TRUCK_NOT_ON_ORDER`（带可确认车号）；
   - **幂等**：同单同车已确认 → 直接返回首次确认结果（`confirm_result_json` 原样回放），
     附加 `idempotent_replay:true`，`confirmed_at` 与装载清单不变，并记一条
     `DISPATCH_CONFIRM_REPLAY` 审计；
   - **跨单冲突整车退回**：确认事务内按最新已入账状态核对——该车已被**别的单**确认
     （`truck` 冲突），或本车任一件已被别的单的已确认车次装车（`piece` 冲突）→
     409 `DISPATCH_CONFIRM_CONFLICT`，`details.conflicts[]` 逐条点名
     （类型、车号/件号、对方单号、对方确认时间），`rollback_scope="whole_truck"`；
     抛错使整个确认事务回滚，本车 `planned`、件 `loaded=0`，不产生任何半截装车；
   - **同单他车独立**：每个车次确认是独立事务；一张单上 A 车冲突被退回不影响 B 车确认，
     排车单状态按已确认车数在 `planned / partially_confirmed / confirmed` 间汇总；
   - 冲突退回的车次再次重报会重新裁决并仍返回同一 409（不会把失败误当成功）。
6. **持久化**：车辆、排车单、车次、逐件行、确认原结果全部在同一 SQLite 卷
   （Compose 挂载 `./data:/data`，`TEARDOWN_DB=/data/teardown.db`）；
   已用“起服务 → 排车确认 → 杀进程 → 同卷重启 → 重报取原结果”实测
   （`test-results/restart_check.log`）。

> 与既有工单流程的关系：排车不替代报拆完——件必须先经
> `POST /api/orders/{order_no}/complete` 置 `done`（本任务要求“算单时照常报拆完”）；
> 排车确认是拆完之后的“装车”新阶段，不改动 `orders`/`pieces` 既有状态机。
> 草稿排车单之间不互锁车/件：同一车或同一件可出现在多张草稿单上，
> 跨单争用在装车确认时按上述冲突规则裁决——这正是“车或任一件已由别的单确认就整车退回”
> 与“原单未受影响车仍可分别确认”能够发生的前提。

### 3.2 排车完整 curl 演示（输出为 2026-12-03 真实走查节选）

```bash
BASE=http://localhost:8000

# 0) 启动后种子已含 T-01/T-02/T-03 与 D-01..D-09（9 件已报拆完）
curl -s $BASE/api/trucks | jq '.trucks[] | {code,capacity_kg,status}'
curl -s $BASE/api/dispatch/candidates | jq '{count, codes:[.pieces[].piece_code]}'

# 1) 既有流程照常：把落地件 P-04 领单并报拆完
WO=$(curl -s -X POST $BASE/api/orders -H 'Content-Type: application/json' \
  -d '{"piece_code":"P-04","worker":"走查"}' | jq -r .order_no)
curl -s -X POST $BASE/api/orders/$WO/complete -H 'Content-Type: application/json' -d '{}' | jq .status

# 2) 一次排车：9 个种子件（给定实称）+ 超重的 P-04(1600kg) + 仍原位的 P-01 + 不存在的 P-99
curl -s -X POST $BASE/api/dispatch-orders -H 'Content-Type: application/json' -d '{
  "warehouse":"库房 A（同一库房）","dispatcher":"撤展调度员",
  "items":[
    {"piece_code":"D-01","weight_kg":620},{"piece_code":"D-02","weight_kg":130},
    {"piece_code":"D-03","weight_kg":760},{"piece_code":"D-04","weight_kg":940},
    {"piece_code":"D-05","weight_kg":95},{"piece_code":"D-06","weight_kg":55},
    {"piece_code":"D-07","weight_kg":260},{"piece_code":"D-08","weight_kg":480},
    {"piece_code":"D-09","weight_kg":380},
    {"piece_code":"P-04","weight_kg":1600},{"piece_code":"P-01","weight_kg":300},
    {"piece_code":"P-99","weight_kg":100}
  ]}' > /tmp/plan.json
NO=$(jq -r .dispatch_no /tmp/plan.json)
jq '{no:.dispatch_no, opt:.optimization}' /tmp/plan.json
# 真实结果：optimal_piece_count=9，3720/4000kg；
#   T-01: D-03+D-04+D-07=1960/2000（余40）
#   T-02: D-01+D-05+D-08=1195/1200（余5）
#   T-03: D-02+D-06+D-09=565/800（余235）
# P-04(1600) 未排上并附逐车缺口；P-01=NOT_DISMANTLED；P-99=PIECE_NOT_REGISTERED
jq '.unscheduled_items[] | {piece_code,reason_code,reason}' /tmp/plan.json
jq '.ineligible_items[] | {piece_code,reason_code}' /tmp/plan.json

# 3) 装车口凭单号+车号整车确认；同单同车重报取原结果
curl -s -X POST $BASE/api/dispatch-orders/$NO/trucks/T-01/confirm \
  -H 'Content-Type: application/json' -d '{"worker":"装车口-甲"}' | jq '{status,loaded_piece_codes,total_weight_kg}'
curl -s -X POST $BASE/api/dispatch-orders/$NO/trucks/T-01/confirm -H 'Content-Type: application/json' -d '{}' \
  | jq '{idempotent_replay,confirmed_at,loaded_piece_codes}'   # idempotent_replay=true 且 confirmed_at 不变
curl -s -X POST $BASE/api/dispatch-orders/$NO/trucks/T-02/confirm -d '{}' | jq .status
curl -s -X POST $BASE/api/dispatch-orders/$NO/trucks/T-03/confirm -d '{}' | jq .status
curl -s $BASE/api/dispatch-orders/$NO | jq '{status,trucks:[.trucks[]|{code:.truck_code,status}]}'
```

跨单冲突（HTTP 自测 C4 已真实覆盖）：两张草稿单共用 T-01，先确认者成功；
后一张单确认 T-01 得到 `409 DISPATCH_CONFIRM_CONFLICT`，`details.conflicts`
点名 `T-01 已由排车单 DP-... 确认`（或某件已由别的单装车），本车整笔退回；
同一单上的 T-02 不受影响、可单独确认；对冲突车重报仍返回同一 409。

---

## 4. API 一览（/docs 有可交互表单与中文说明）

| 方法 | 路径 | 说明 |
|---|---|---|
| GET | `/healthz` | 健康检查（含 SQLite 查询） |
| GET | `/` | 中文演示控制台（领单/报完/撤单/清单自动刷新） |
| GET | `/docs` `/redoc` `/openapi.json` | Swagger / ReDoc / OpenAPI |
| POST | `/api/stands` | 登记支架 `{code,name,note}` |
| GET | `/api/stands`、`/api/stands/{code}` | 支架列表/详情（含承托件数） |
| POST | `/api/pieces` | 按件登记：`{code,name,floor,stand_codes:[...]}`，也支持 `supports:["S-A",{code:"S-B",name:"…"}]`；未知支架编号自动建档 |
| PUT | `/api/pieces/{code}` | 替换式重登记承托集合（在办单期间拒绝） |
| GET | `/api/pieces`、`/api/pieces/{code}` | 件列表（`?status=`）/详情 |
| GET | `/api/checklist` | **开拆清单（单快照）**；别名 `/api/teardown-checklist`、`/api/opening-list`、`/api/开拆清单` |
| POST | `/api/orders` | **领单** `{piece_code|piece_id, stand_code?|stand_id?, worker?, note?}` → 201 工单 |
| GET | `/api/orders` | 工单列表 `?status=&piece_code=` |
| GET | `/api/orders/{order_no}` | 单号详情 |
| POST | `/api/orders/{order_no}/complete` | 凭当前单号报拆完（body 可空或 `{worker,note}`）；别名 `/finish` |
| POST | `/api/orders/{order_no}/cancel` | 确认原位后撤单 `{confirm_in_place?,reason?,worker?}`；别名 `/withdraw` |
| POST | `/api/orders/report-complete`、`/api/orders/report-cancel` | body 带 `order_no` 的回报 |
| GET | `/api/trucks`、`POST /api/trucks`、`GET /api/trucks/{code}` | **排车车辆**：列表 / 登记（≤3 辆，`capacity_kg` 正整数）/ 详情 |
| GET | `/api/dispatch/candidates` | 可排候选件：已报拆完且未装车（附最近实称重量参考）+ 车辆 |
| POST | `/api/dispatch-orders` | **生成排车单** `{warehouse?,dispatcher?,truck_codes?,items:[{piece_code,weight_kg}]}`（1–16 件）→ 201 排车单 |
| GET | `/api/dispatch-orders`、`/api/dispatch-orders/{no}` | 排车单列表（可 `?status=`）/ 详情（装载、逐件原因、确认状态） |
| POST | `/api/dispatch-orders/{no}/trucks/{truck_code}/confirm` | **装车口整车确认**（路径带单号+车号，body 可空 `{worker,note}`）；幂等/冲突整车退回 |
| POST | `/api/dispatch-orders/{no}/confirm` | 同上，车号放 body `{truck_code,worker?,note?}` |
| POST | `/api/dispatch-confirm` | 同上，body `{dispatch_no,truck_code,worker?,note?}` |
| GET/POST | `/api/排车单`、POST `/api/装车确认` | 中文路径别名；车辆另有 `/api/vehicles`、`/api/cars`；排车另有 `/api/dispatches`、`/api/dispatch`、`/api/truck-dispatches` |
| GET | `/api/audit?limit=` | 审计事件流 |
| GET | `/api/state` | 全量台账快照 |
| POST | `/api/demo/seed` | 幂等写入演示场景 |
| POST | `/api/admin/reset?confirm=true` | 清空单场记录并重种子（body `{"confirm":true}` 亦可） |

兼容别名路径：`/api/items`、`/api/exhibits`（件）、`/api/supports`（支架）、
`/api/work-orders`（工单）、`/api/orders/claim`、`/api/claims`。
领单 body 还接受 `item_code/exhibit_code`、`support_code/bracket_code`、
`worker_name/assignee` 等字段别名。

错误响应统一为：

```json
{ "ok": false, "detail": "中文信息",
  "error": { "code": "LAST_SUPPORT_LOST", "message": "…", "details": { "violations": [] } } }
```

常见状态码：`201` 已入账；`400` 参数/引用关系错误（如 `NO_TRUCK_REGISTERED`、
`DUPLICATE_PIECE_IN_DISPATCH`）；`404` 不存在（`TRUCK_NOT_FOUND`、`DISPATCH_NOT_FOUND`、
`DISPATCH_TRUCK_NOT_ON_ORDER`）；`409` 状态冲突（重复在办单、非当前单回报、最后支架风险、
件已拆完、`TRUCK_EXISTS`、`TRUCK_LIMIT_REACHED`、`TRUCK_ALREADY_CONFIRMED`、
`DISPATCH_CONFIRM_CONFLICT` 跨单车/件冲突整车退回）；`422` 校验失败（重量非正整数、超过 16 件等）。

### 一条完整 curl 演示

```bash
BASE=http://localhost:8000

# 1) 看清单：S-A 危险（P-02 只剩它）
curl -s $BASE/api/checklist | jq '.stand_impacts[] | select(.danger)'

# 2) 为 P-01 领单并绑定安全的 S-B（P-01 另有 S-A，P-05 另有 S-C）
curl -s -X POST $BASE/api/orders -H 'Content-Type: application/json' \
  -d '{"piece_code":"P-01","stand_code":"S-B","worker":"甲"}' | jq

# 3) 若改绑 S-A 会被拒（P-02 将失去最后支架）
curl -s -X POST $BASE/api/orders -H 'Content-Type: application/json' \
  -d '{"piece_code":"P-01","stand_code":"S-A"}' | jq

# 4) 撤单（确认仍在原位）→ 支架资格恢复、可重领
NO=$(curl -s $BASE/api/orders?status=active | jq -r '.orders[0].order_no')
curl -s -X POST $BASE/api/orders/$NO/cancel -H 'Content-Type: application/json' \
  -d '{"confirm_in_place":true,"reason":"现场复核仍在原位"}' | jq

# 5) 重领得到新单号；旧单回报被退回
curl -s -X POST $BASE/api/orders -H 'Content-Type: application/json' -d '{"piece_code":"P-01"}' | jq '.order_no'
curl -i -X POST $BASE/api/orders/$NO/complete -H 'Content-Type: application/json' -d '{}'  # 409
```

---

## 5. 并发与一致性实现要点

- 每个请求使用独立 `sqlite3` 连接（同步端点由 FastAPI 线程池调度），
  `timeout/busy_timeout=20s`，`PRAGMA foreign_keys=ON`，库文件 `WAL`。
- 写事务显式 `BEGIN IMMEDIATE`：并发领单在入账点串行化；
  业务核对在事务内重读最新状态（含本事务刚写入的工单），失败即回滚。
- 部分唯一索引兜底“同件一张在办单”；单号由 `counters.order_seq` 在事务内
  原子递增生成 `WO-YYYYMMDD-####`。
- 清单走独立只读连接的单个 `BEGIN` 快照事务，一份响应只对应一个已入账快照，
  并用 `counters.revision` 标注版本。
- 进程内无共享可变状态；多 worker / 多容器副本共用同一 SQLite 文件时，
  写串行化与唯一约束仍然成立（单场场景建议单副本挂载同一数据卷）。

## 6. 环境变量

| 变量 | 默认 | 说明 |
|---|---|---|
| `TEARDOWN_DB` | `./data/teardown.db` | SQLite 文件路径（容器内 `/data/teardown.db`） |
| `SEED_DEMO` | `true` | 全新库启动时写入演示场景 |
| `PORT` | `8000` | 本地 `scripts/run_local.sh` 监听端口（容器内固定 8000） |

## 7. 目录结构

```
app/
  main.py        # FastAPI 装配、全部路由与 / 中文控制台（含排车面板）
  config.py      # 环境配置与 /docs 中文说明
  db.py          # SQLite schema（含 trucks/dispatch_* 表）、WAL、写事务/只读快照上下文
  schemas.py     # Pydantic 模型与字段别名（车辆/排车/确认，边界校验）
  services.py    # 台账核对、状态机、清单计算（核心领域逻辑）
  dispatch.py    # 排车领域：车辆登记、精确装箱优化、排车单、整车确认与冲突裁决
  seed.py        # 幂等演示场景（支架/件 + 3 车 + 9 件已拆完排车候选）
scripts/
  self_test.py            # 基线 A/B 两组真实 HTTP 并发自测（标准库），36 项
  dispatch_self_test.py   # 排车专项 C 组真实 HTTP 自测（标准库），39 项
  run_local.sh            # 本地启动脚本
tests/           # pytest：13 个基线回归 + 14 个排车调度（共 27）
Dockerfile
docker-compose.yml
requirements.txt / requirements-dev.txt / requirements-lock.txt
DELIVERY.md      # 交付报告：功能对照、实测结果、待补项
```
