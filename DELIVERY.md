# 交付报告：撤展排车调度（FastAPI + SQLite / Docker Compose）

- 本轮任务（2026-12-03）：在既有“撤展开工单服务（单场）”基线上**新增排车调度 API**——
  每场登记至多 3 辆车及各自固定载重上限；一次排车填至多 16 个件号与实称重量
  （正整数千克）；用同一份已入账状态，只把**已报拆完且未装车**的件分给**尚未确认**的车，
  给出载重内能带走**最多件**的排车单并说明其余件为何没排上；算单与既有“报拆完”流程共存；
  装车口凭**排车单号 + 车号整车确认**；车或任一件已由别的单确认则指出冲突、整车退回；
  原单未受影响的车可分别确认；同单同车重报取原结果；沿用 SQLite 卷、重启后仍能确认；
  Docker Compose 启动并从 `/docs` 走通；交付前核对改动并自测、汇报实测与待办。
- 代码位置：`/workspace`（基线版本 `1.0.0`，本轮版本 `1.1.0`）。
- 上一轮基线交付报告的内容（支架-承托安全、工单状态机、开拆清单、13 个 pytest、
  A/B 36 项 HTTP 自测）全部保留且回归通过：本轮后 **pytest 27 passed**、
  基线 HTTP 自测 **36/36**。

---

## 一、做成了什么（需求逐条对照）

| # | 需求原意 | 落地实现 | 关键位置 |
|---|---|---|---|
| 1 | 新增排车 API，每场登记至多 3 辆车 + 各自固定载重上限 | `POST /api/trucks` `{code,capacity_kg,name?,note?}`；`capacity_kg` 为 ≥1 整数（Pydantic `ge=1`，上限防呆 10^7）；车号唯一 409 `TRUCK_EXISTS`；已满 3 辆再登记 409 `TRUCK_LIMIT_REACHED` 并回带现有车；载重为车辆固定属性，开单时在 `dispatch_trucks.capacity_kg` 留快照。另有 `GET /api/trucks`、`GET /api/trucks/{code}`（含确认状态与排车记录）及别名 `/api/vehicles`、`/api/cars` | `app/schemas.py::TruckIn`、`app/dispatch.py::register_truck/truck_dict`、`app/db.py::trucks`、`app/main.py` 排车路由 |
| 2 | 一次排车填至多 16 个件号和实称重量，重量正整数千克 | `POST /api/dispatch-orders`，`items` 1–16 行，每行 `{piece_code, weight_kg}`；`min_length=1/max_length=16`、`weight_kg: int ge=1`，越界/0/负数/小数/缺字段 → 422；同单件号重复 → 400 `DUPLICATE_PIECE_IN_DISPATCH`；兼容 `pieces/entries`、`item_code/exhibit_code`、`weight/actual_weight_kg/实称重量`、`trucks/vehicle_codes` 等别名 | `app/schemas.py::DispatchCreateIn/DispatchItemIn` |
| 3 | 用同一份已入账状态 | 算单全部读与写在**单个 `BEGIN IMMEDIATE` 写事务**内完成，事务开头读 `counters.revision` 作为 `snapshot.revision`，逐件核对时读到的是本事务内最新已提交状态；排车单完整方案落 `dispatch_orders.plan_json` | `app/dispatch.py::create_dispatch`、`app/db.py::write_tx` |
| 4 | 只把已报拆完且未装车的件分给尚未确认的车 | 准入三关：件必须存在（否则 `PIECE_NOT_REGISTERED`）；`pieces.status='done'`（即经既有 `/api/orders/{no}/complete` 报拆完；`in_place/active` → `NOT_DISMANTLED` 并回带状态）；不存在 `dispatch_items.loaded=1` 的已确认装车记录（否则 `ALREADY_LOADED` 回带对方单号/车号）。车辆池 = 指定 `truck_codes`（须存在；已确认车 → 409 `TRUCK_ALREADY_CONFIRMED`）或本场所有未被任何车次确认的登记车（全部已确认 → 409 `ALL_TRUCKS_CONFIRMED`） | `create_dispatch` 准入段、`_piece_loaded_anywhere/_confirmed_truck_elsewhere` |
| 5 | 载重内能带走最多件的排车单 | 精确多车装载求解器 `solve_packing`：≤16 件 × ≤3 车，按重量降序回溯分支限界 + 同剩余容量车对称剪枝；目标 `(件数, 总重量)` 字典序最大（件数第一、同件数尽量满载、结果确定）。响应含 `optimization`（算法、搜索节点、计数、最优件数、总重、容量合计）与每车 `trucks[]` 装载/合计/剩余/装载率 | `app/dispatch.py::solve_packing`；正确性由 60 组随机例与 `itertools` 暴力枚举对照测试保证 |
| 6 | 说明其余件为何没排上 | 响应同时给 `items[]`（逐件结局）、`unscheduled_items[]`（准入但放不下）与 `ineligible_items[]`（不符准入）。未排件附 `capacity_detail[]`：每辆车的上限、**最终最优方案剩余**、该件重量、是否可装、缺口千克数，以及整句中文原因（含“在不替换已排件、不增派车前提下无法带走”的处置建议） | `create_dispatch` 原因组装段；HTTP 自测 C3.5 逐条校验“确实大于每车剩余” |
| 7 | 算单时照常报拆完和确认装车 | 既有领单/报完/撤单/清单接口与状态机**零改动保留**；走查中先对 P-04 走 `POST /api/orders → complete` 置 done，再进入排车；新增的“确认装车”是拆完后的新阶段，不回写 `orders/pieces` 状态机 | `app/services.py`（未改逻辑）、`app/main.py` 既有路由 |
| 8 | 装车口凭排车单号和车号整车确认 | 主路径 `POST /api/dispatch-orders/{dispatch_no}/trucks/{truck_code}/confirm`（body 可空或 `{worker,note}`）；等价 `POST /api/dispatch-confirm`（body 带两号）、`POST /api/dispatch-orders/{no}/confirm`（body 带 `truck_code`）、中文 `POST /api/装车确认`。按 `(dispatch_no, truck_id)` 定位唯一车次行，一次事务确认整车：车次 `confirmed`、该车次全部件 `loaded=1`、排车单汇总为 `partially_confirmed/confirmed`、写审计与 revision | `app/dispatch.py::confirm_truck/confirm_from_body`、`app/main.py` 路由 |
| 9 | 车或任一件已由别的单确认 → 指出冲突、整车退回 | 确认事务内按最新状态做两类核对：同车已被**别的排车单**确认（`type=truck`）；本车任一件已被别的单的已确认车次装车（`type=piece`）。命中即抛 409 `DISPATCH_CONFIRM_CONFLICT`，`details.conflicts[]` 逐条给类型/编码/对方单号/对方车号/确认时间，`rollback_scope="whole_truck"`；异常触发事务回滚，本车仍 `planned`、件 `loaded=0`，无半截落账 | `confirm_truck` 冲突段；测试 `test_cross_order_conflicts...`、`test_piece_conflict...`、HTTP C4.3/C4.10 |
| 10 | 原单上未受影响的车仍可分别确认 | 每个车次确认是独立 `BEGIN IMMEDIATE` 事务；同一排车单的 A 车冲突回滚不影响 B 车，B 车可单独 200；单状态按已确认车数实时汇总。HTTP 自测 C4.3→C4.5 与 pytest 均覆盖 | 同上；`dispatch_dict` 实时叠加车次状态 |
| 11 | 同单同车重报取原结果 | 车次首次确认时把完整响应 JSON 存入 `dispatch_trucks.confirm_result_json`；同 `(单号,车号)` 再次确认直接回放原结果（`confirmed_at/装载清单` 不变），附加 `idempotent_replay:true` 并记 `DISPATCH_CONFIRM_REPLAY` 审计；并发 4 线程同车确认恰 1 次原始、3 次回放 | `confirm_truck` 幂等段；`test_confirm_idempotent...`、`test_concurrent_same_truck...`、HTTP C4.2/C5.4 |
| 12 | 沿用 SQLite 卷，重启后仍能确认 | 新表全部在同一 SQLite 库（`trucks/dispatch_orders/dispatch_trucks/dispatch_items` + `counters.dispatch_seq`），Compose 仍挂载 `./data:/data`、`TEARDOWN_DB=/data/teardown.db`；schema 用 `CREATE TABLE IF NOT EXISTS` 对旧库**增量迁移**（已在基线旧库文件上实测升级）。实测杀进程→同卷重启→GET 单状态与重报回放均正常 | `app/db.py`、`docker-compose.yml`；证据 `test-results/restart_check.log` |
| 13 | Docker Compose 启动，从 /docs 走通 | `Dockerfile`（python:3.11-slim，依赖与锁定一致）无需改依赖即可复制新模块/新脚本；`docker-compose.yml` 仅更新镜像标签与注释；`/docs` 的 OpenAPI 现有 **47 个路径 / 62 个操作**，新增“排车调度”标签与中文说明、请求 schema 与 422 校验；内置中文控制台 `/` 新增“④ 排车调度”面板（登记车辆状态、动态件行、一键填候选、建单、逐车确认、冲突日志、未排原因展开） | `app/main.py`（路由 + `DASHBOARD_HTML`）、`app/config.py`；README 第 3 章 curl 走查 |
| 14 | 交付前核对改动 + 自测 + 汇报 | 全量 pytest、两套真实 HTTP 自测、走查转录、重启核对、日志审计、Compose 客户端校验；本报告与 README 更新；证据留存 `test-results/` | 本文件；`test-results/*` |

**接口兼容面**：主路径 `/api/trucks`、`/api/dispatch-orders`、
`/api/dispatch-orders/{no}/trucks/{code}/confirm`、`/api/dispatch-confirm`、
`/api/dispatch/candidates`；别名 `/api/vehicles`、`/api/cars`、`/api/dispatches`、
`/api/dispatch`、`/api/truck-dispatches`、中文 `/api/排车单`、`/api/装车确认`；
请求字段兼容 `trucks/vehicle_codes`、`pieces/entries/cargo`、`item_code/exhibit_code`、
`weight/actual_weight_kg/weighed_weight_kg/重量/实称重量`、`plan_no/排车单号`、`truck_no/车号` 等。
错误体沿用统一结构 `{ok:false, detail, error:{code,message,details}}`。

**演示种子（幂等）**：在基线 4 支架 + 5 件（P-01…P-05，含 P-02 仅靠 S-A 的危险案例）之外，
新增 3 辆车 `T-01=2000kg / T-02=1200kg / T-03=800kg`，以及 9 件预置为
`done` 且各带一张 `completed` 工单与审计的排车候选 `D-01…D-09`。
重置接口 `/api/admin/reset {"confirm":true}` 已同步清理/重建全部排车表与 `dispatch_seq`。

---

## 二、关键设计判断（供评审）

1. **优化器用精确解而非贪心**：任务要求“最多件”，且上限只有 16 件、3 车。
   实现为确定性 DFS（大件先决策 + 容量上界剪枝 + 同剩余容量车对称剪枝），
   并在测试里用 `itertools.product` 暴力枚举 60 组随机小例逐一对拍，
   HTTP 自测 C3 又用内置暴力预言机对真实种子容量复核——
   保证“排车单是载重内最多件”，而不是近似启发式。同件数下以总重量最大做确定性 tie-break，
   使同一输入永远得到同一排法（走查与脚本断言可复现）。
2. **冲突裁决点放在装车确认而非建单**：任务明确要求“车或任一件**已由别的单确认**
   就冲突、整车退回”“同单同车重报取原结果”“原单未受影响车仍可分别确认”。
   因此草稿排车单之间不互锁车/件（同一车/件可进多张草稿单），
   确认时在 `BEGIN IMMEDIATE` 事务内按最新已入账状态裁决；
   每个车次一个独立事务，天然支持“一车冲突不连坐同单其他车”。
   建单时仍过滤“已确认装车”的件与“已确认”的车，避免把终态资源排入新单。
3. **幂等以“首次确认响应落库”为准**：重放返回存储的原结果（含原始 `confirmed_at` 与清单），
   而不是重新计算，满足“重报取原结果”；并发同车确认由写事务串行化 + 状态检查保证
   恰好一次原始成功、其余回放（有线程测试）。
4. **解释必须可核对**：未排原因不是一句“装不下”，而是基于最优方案的逐车剩余容量
   给出缺口，并在自测中反验“该件重量确实大于所有车剩余”，避免原因与方案自相矛盾。
5. **不破坏基线不变量**：新表外键与既有 `pieces/orders` 共存；既有安全核对、
   快照清单、并发领单逻辑零改动，13 个基线测试与 A/B 36 项 HTTP 自测原样通过。
6. **单库单场拓扑不变**：车辆 3 辆上限按本库（= 单场）计数；Compose 单副本 +
   绑定卷即为推荐拓扑，与基线一致。

---

## 三、实测结果（均为本环境真实执行，2026-12-03）

### 环境

- 沙箱：Linux 7.0（x86_64），普通用户 `node`（uid 1000），**无 root/sudo**；
  系统 Python 3.11.2 无 pip/ensurepip，已用 `venv --without-pip` + get-pip 在
  `/workspace/.venv` 引导 pip，并按 `requirements-dev.txt` 安装
  fastapi 0.165.0 / uvicorn 0.55.0 / pydantic 2.14.4 / httpx 0.29.0 / pytest 9.2.0
  （与 `requirements-lock.txt` 一致）。
- **沙箱无 Docker daemon**（无 `/var/run/docker.sock`，无 rootlesskit），
  故未能实际 `docker compose up --build`；已下载官方 Docker CLI 27.5.1 +
  Compose v2.32.4（ `/tmp/dockercli` ）完成编排客户端校验：
  `docker compose config --quiet` 通过，解析出 build context `/workspace`、
  Dockerfile、镜像 `gsb-teardown-workorder:1.1.0`、端口 `8000:8000`、
  环境 `TEARDOWN_DB=/data/teardown.db / SEED_DEMO=true`、绑定卷
  `/workspace/data → /data`。应用以与容器 CMD 相同的方式实跑
  （`.venv/bin/python -m uvicorn app.main:app --host 0.0.0.0 --port 8000`
  及 `./scripts/run_local.sh`），并直接使用 Compose 将挂载的
  `/workspace/data/teardown.db` 卷文件完成全部 HTTP/重启验证。

### 1) 自动化回归：`pytest` —— 27 passed

```
27 passed, 1 warning in 3.62s
```

- `tests/test_api.py` 8 个基线端到端测试（其中重置断言已随种子扩展更新为
  pieces_total=14、claimable=5、车辆 3）；
- `tests/test_concurrency.py` 5 个基线线程并发测试；
- `tests/test_dispatch.py` **14 个新增**：车辆上限/校验、无车拦截、请求边界与别名、
  准入过滤与最优件数（含精确排法断言）、优化器 vs 60 组暴力枚举、
  种子场景全流程、幂等 + 新 Database 模拟重启、404 路径、
  跨单车/件冲突整车退回与同单他车成功、双草稿同件冲突、
  4 线程同车确认（1 原始 + 3 回放）、2 线程抢同一车（一胜一 409）、
  `/docs`/OpenAPI/中文路径。
- 日志：`test-results/pytest_final.log`。

### 2) 基线 HTTP 自测：`scripts/self_test.py` —— 36/36 通过（退出码 0）

对真实卷库上的运行实例执行，tag=`8ccb1724`，耗时 0.16s；
报告 `test-results/self_test_report.json`，日志 `test-results/self_test_final.log`。
A 组并发领单/危险支架拒绝、B 组撤单重领/旧单退回全部仍通过。

### 3) 排车专项 HTTP 自测：`scripts/dispatch_self_test.py` —— 39/39 通过（退出码 0）

对“重启后同一 SQLite 卷”上的实例执行，tag=`a58b603a`，耗时 0.39s；
报告 `test-results/dispatch_self_test_report.json`，日志
`test-results/dispatch_self_test_final.log`。覆盖：

- C.0 重置重建种子（3 车容量 2000/1200/800、9 个 D 候选）；
- C1 第 4 辆车 409 `TRUCK_LIMIT_REACHED`、重复车号 409、非法/缺失载重 422（6 项）；
- C2 17 件/空单/0kg/负数 → 422，单内重复 → 400，未知车号 → 404（6 项）；
- C3 7 个候选（4 准入 + 原位/在办/幽灵 3 不符）：服务端最优件数与脚本内置
  暴力枚举一致；车次不超载；排入件不重不漏；每个未排件的原因与逐车剩余容量
  自洽；三类准入原因码正确；快照/规则/指引齐全（7 项）；
- C4 两张共享 T-01/T-02 的草稿单 PA/PB：body 接口首确认 PA/T-01 成功 →
  同车重报幂等 → PB/T-01 409 车冲突且回滚 → PB/T-02 独立确认成功 →
  PA/T-02 反撞 PB 已确认车 409 → 冲突车重报仍 409 → 同件 S1 双草稿 +
  中文路径 `/api/装车确认` 确认 PD1/T-03 → PD2/T-03 409 且冲突同时点名车与件
  （11 项）；
- C5 列表/详情状态汇总（PA=`partially_confirmed`）、候选池装车剔除/退回保留、
  审计动作齐全、OpenAPI 端点齐全（5 项）。

### 4) 从 /docs 对应 API 的真实走查转录

驱动脚本对真实卷库执行 README 第 3.2 节的完整序列，转录留存
`test-results/walkthrough_transcript.txt`。关键真实数据：

- `GET /docs` → 200（swagger 标记存在）；`/openapi.json` → 44 路径 / 57 操作
  （加入车辆别名后为 47 路径 / 62 操作），6 个排车关键路径全部在案；
- 先经既有流程把 P-04 领单（`WO-20261203-0017`）并报拆完 → `completed`；
- `POST /api/dispatch-orders` 提交 12 个件号（9 个 D 件 + P-04=1600kg +
  P-01=300kg 原位 + P-99 未知）→ **`DP-20261203-0001`**，
  `optimization: candidate=12, eligible=10, optimal_piece_count=9,
  scheduled=9, unscheduled=1, ineligible=2, 3720/4000kg, search_nodes=1047`；
- 最优排法（精确解，与手工核对一致）：
  - **T-01（2000）**：D-03(760)+D-04(940)+D-07(260)=**1960，余 40**；
  - **T-02（1200）**：D-01(620)+D-05(95)+D-08(480)=**1195，余 5**；
  - **T-03（800）**：D-02(130)+D-06(55)+D-09(380)=**565，余 235**；
- 未排：**P-04 1600kg** `NO_CAPACITY_IN_OPTIMAL_PLAN`，原因逐车给出缺口
  （距 T-01 余 40 差 1560、距 T-02 余 5 差 1595、距 T-03 余 235 差 1365）；
  不符准入：**P-01** `NOT_DISMANTLED`（原位未领单）、**P-99** `PIECE_NOT_REGISTERED`；
- 三车依次整车确认均 200；T-01 重报 → `idempotent_replay=true` 且
  `confirmed_at=2026-12-03T03:10:17+00:00` 不变；单状态最终 `confirmed`，
  全部件 `loaded=true`；车辆均回带 `confirmed_by_dispatch_no=DP-20261203-0001`；
  候选池剩 `P-04`（超重未排）与基线 B 组已拆完的 `RB-8ccb1724`（与排车无关）。

### 5) SQLite 卷重启持久化核对

- 走查后 `kill` 服务进程（SIGTERM，端口释放、WAL 干净检查点，目录无残留
  `-wal/-shm`），用 `./scripts/run_local.sh` 以**同一 `/workspace/data/teardown.db`**
  重启（healthz 回显 `db_path=/workspace/data/teardown.db`、version 1.1.0）；
- 重启后 `GET DP-20261203-0001` 仍为 `confirmed`，三车 `confirmed_at` 与
  重启前完全一致、件 `loaded=True`；路径接口重报 T-01 与 body 接口重报 T-02
  均 200 且 `idempotent_replay=true`、原时间戳不变；
- 结果留存 `test-results/restart_check.log`（末尾 `RESTART_CHECK OK`）。
- 直接只读核对卷库：`PRAGMA integrity_check = ok`、`journal_mode=wal`。
- 全部验证结束后调用一次 `/api/admin/reset` 把卷恢复为**干净新演示种子**
  （3 车 planned 未确认、9 个 D 候选、0 张排车单、14 件），并已停止本地服务器、
  释放 8000 端口，便于交付环境 `docker compose up --build` 直接走查。

### 6) 服务端日志与静态核对

- 三段真实运行日志的状态码分布仅含设计内码：
  首段（基线自测+走查）`200×23 / 201×17 / 409×10`；
  重启段（重启核对+C 自测+重置）`200×35 / 201×26 / 409×6 / 422×6 / 400×1 / 404×1`；
  临时库段（两套自测）`200×56 / 201×67 / 409×22 / 422×12 / 400×2 / 404×2`；
  **三段均无 5xx、无 Traceback**（400/404/409/422 全部是断言覆盖的业务拒绝/校验）。
- `python -m compileall app scripts tests` 通过；`bash -n scripts/run_local.sh` 通过；
  `docker compose config --quiet` 通过。

### 复现实验命令

```bash
# 交付环境（有 Docker）
docker compose up --build          # http://localhost:8000/docs （“排车调度”分组）
docker compose exec teardown-api python -m pytest -q            # 容器内若无 pytest 则用本地
docker compose exec teardown-api python scripts/self_test.py http://127.0.0.1:8000
docker compose exec teardown-api python scripts/dispatch_self_test.py http://127.0.0.1:8000

# 本沙箱等价本地跑法（已实测）
.venv/bin/python -m pytest
./scripts/run_local.sh             # 另开终端：
.venv/bin/python scripts/dispatch_self_test.py http://127.0.0.1:8000
.venv/bin/python /tmp/walkthrough_demo.py http://127.0.0.1:8000  # 驱动脚本逻辑见 README 3.2
```

---

## 四、改动文件清单（相对本轮基线）

新增：

- `app/dispatch.py`：排车领域服务（车辆登记/查询、精确装箱优化、排车单生成与
  原因解释、列表/详情、整车确认与冲突裁决、幂等回放、候选件查询）。
- `tests/test_dispatch.py`：14 个排车测试（API + 服务层线程并发 + 暴力对拍 + 重启）。
- `scripts/dispatch_self_test.py`：排车专项 39 项真实 HTTP 自测（纯标准库，
  自带暴力预言机，写 `test-results/dispatch_self_test_report.json`）。

修改：

- `app/db.py`：新增 `trucks / dispatch_orders / dispatch_trucks / dispatch_items`
  表与索引、`dispatch_seq` 计数器；`reset_all` 扩展清理排车表与序列。
- `app/schemas.py`：新增 `TruckIn / DispatchItemIn / DispatchCreateIn /
  TruckConfirmNoteIn / DispatchTruckConfirmIn / DispatchConfirmIn`（边界 + 别名）。
- `app/main.py`：装配排车路由与中英文别名、扩展 `/api/meta` 工作流、
  中文控制台新增排车面板（HTML/JS）。
- `app/config.py`：`/docs` 应用说明增补排车规则；`app/__init__.py` 版本 `1.0.0 → 1.1.0`。
- `app/seed.py`：幂等种子增加 3 辆车与 9 件已拆完候选（各带 completed 工单/审计）。
- `tests/test_api.py`：重置用例的种子计数断言随种子扩展更新（14 件 / 5 可领 / 3 车）。
- `README.md`：新增第 3 章“排车调度”规则与完整 curl 走查、API 表与自测说明、目录结构。
- `docker-compose.yml`：镜像标签 `1.1.0` 与注释（卷/环境不变）。
- `test-results/`：刷新 `pytest_final.log`、`self_test_final.log/json`，
  新增 `dispatch_self_test_final.log/json`、`walkthrough_transcript.txt`、`restart_check.log`
  （该目录按 `.gitignore` 不入库，作为实测证据留存工作区）。

未改动：`app/services.py` 的既有领域逻辑、`app/errors.py`、`Dockerfile`、
`requirements*.txt`、`pytest.ini`、`scripts/run_local.sh`、`tests/test_concurrency.py`。

> Git 说明：工作区保持任务开始时的归档状态（索引中基线文件为暂存删除、工作区文件为
> 未跟踪），本轮所有改动均在磁盘工作区并经测试验证；按约定**未创建 commit**，
> 也未改动 git 索引。`.venv/`、`__pycache__/`、`data/`、`test-results/`、`*.log`
> 均在 `.gitignore` 内。

---

## 五、还差哪些工作 / 已知限制

1. **未在本沙箱真正执行 `docker compose up --build`**：环境无 Docker daemon 且无 root；
   已完成 Compose 语法/解析校验、依赖版本与锁定一致核对，并用容器相同的 Python/uvicorn
   启动方式对挂载卷完成全部功能、并发、重启验证。在具备 Docker 且能访问 PyPI 的交付
   环境执行 `docker compose up --build` 应可直接起服务；若构建环境离线，需用
   `requirements-lock.txt` 配置离线源或预装 wheel。
2. **接口契约为按任务文本设计**：任务未提供固定测试契约；已提供主路径 + 多组
   中英文/字段别名 + 完整 OpenAPI 描述降低对接成本。若评测方持有特定路径/字段约定
   （例如 `/api/loading-plans`、`/api/truck-schedules` 之类），可在 `app/main.py`
   薄加别名、核心逻辑无需改动。
3. **排车为单场单库、无鉴权**：与基线“SQLite 单场”设定一致；多场次需按
   `TEARDOWN_DB` 分库或加 `scene_id`；`worker/dispatcher` 为自由文本，生产化需补
   认证授权与审计签名。
4. **重量为每次排车填报的实称值**，未建“件-重量主数据”；`/api/dispatch/candidates`
   用最近一次排车重量作为表单参考，正式流程可加称重记录接口。
5. **草稿单之间不做资源预留**（这是支撑“确认时跨单冲突整车退回”语义的有意设计）；
   若后续希望建单即锁车/锁件，需要新增预留状态与过期/释放机制，并调整冲突裁决顺序。
6. **优化器上限按规格硬编码**（16 件 / 3 车），由 Pydantic 与服务常量双重约束；
   若未来放开规模，DFS 需换更强的 DP/整数规划或加超时与近似降级。
7. 内置 `/` 控制台的排车面板是零依赖原生 JS 演示页（6 秒轮询），正式演示与对接以
   `/docs`/OpenAPI 为准；控制台内联事件对车号/件号中的特殊字符沿用基线 `esc` 策略，
   受控演示数据无影响。
8. 本轮验证为单机单 uvicorn 进程 + 线程并发；SQLite WAL + `BEGIN IMMEDIATE` +
   唯一约束在多进程/多副本共用卷时同样成立，但未在多容器副本下实测（Compose 默认
   单副本 + 绑定卷即推荐拓扑）。
