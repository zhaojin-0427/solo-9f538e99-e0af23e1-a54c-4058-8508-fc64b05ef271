"""排车调度（卡车装载优化 + 整车确认）端到端与服务层测试。

覆盖：
- 车辆登记上限（每场 3 辆）、载重正整数校验、车号唯一；
- 排车请求边界（1–16 件、正整数千克、单内件号去重、车号存在性）；
- 准入过滤：只排 done 且未装车的件，其余逐条给原因；
- 优化器精确性（与暴力枚举对照）与端到端最优件数/装载容量；
- 装车口整车确认、同单同车幂等重报、重启后仍可确认；
- 跨单单/件冲突 → 409 整车退回且无部分落账；同单他车仍可分别确认；
- 种子排车场景与 /docs、OpenAPI、中文路径。
"""
from __future__ import annotations

import itertools
import threading
from concurrent.futures import ThreadPoolExecutor

import pytest
from fastapi.testclient import TestClient

from app import dispatch, services
from app.db import Database
from app.errors import APIError
from app.main import create_app
from app.schemas import ClaimIn, DispatchCreateIn, DispatchItemIn, PieceIn, TruckIn


# ---------------------------------------------------------------------------
# fixtures / 辅助
# ---------------------------------------------------------------------------

@pytest.fixture()
def client(tmp_path):
    app = create_app(db_path=str(tmp_path / "dispatch_api.db"), seed_demo_flag=True)
    with TestClient(app) as c:
        yield c


@pytest.fixture()
def blank_client(tmp_path):
    """无种子库：测试自行登记车/件，避免与演示种子的 3 辆车冲突。"""
    app = create_app(db_path=str(tmp_path / "dispatch_blank.db"), seed_demo_flag=False)
    with TestClient(app) as c:
        yield c


@pytest.fixture()
def db(tmp_path):
    database = Database(tmp_path / "dispatch_service.db")
    yield database
    for suffix in ("", "-wal", "-shm"):
        p = tmp_path / f"dispatch_service.db{suffix}"
        p.unlink(missing_ok=True)


def register_truck(c: TestClient, code: str, cap: int, **kw) -> dict:
    r = c.post("/api/trucks", json={"code": code, "capacity_kg": cap, **kw})
    assert r.status_code == 201, r.text
    return r.json()


def make_done_piece(c: TestClient, code: str, floor: bool = True) -> str:
    r = c.post("/api/pieces", json={"code": code, "name": code, "floor": floor})
    assert r.status_code == 201, r.text
    no = c.post("/api/orders", json={"piece_code": code}).json()["order_no"]
    r = c.post(f"/api/orders/{no}/complete", json={"worker": "测试"})
    assert r.status_code == 200, r.text
    return no


def create_plan(c: TestClient, items: list[tuple[str, int]], trucks: list[str] | None = None,
                **extra) -> dict:
    body: dict = {"items": [{"piece_code": code, "weight_kg": w} for code, w in items]}
    if trucks is not None:
        body["truck_codes"] = trucks
    body.update(extra)
    r = c.post("/api/dispatch-orders", json=body)
    assert r.status_code == 201, r.text
    return r.json()


# ---------------------------------------------------------------------------
# 车辆登记
# ---------------------------------------------------------------------------

def test_truck_registration_cap_limit_and_validation(blank_client: TestClient):
    client = blank_client
    for i, cap in enumerate((1000, 800, 500), start=1):
        r = client.post("/api/trucks", json={"code": f"T{i}", "capacity_kg": cap,
                                             "name": f"车{i}"})
        assert r.status_code == 201, r.text
        assert r.json()["capacity_kg"] == cap

    # 第 4 辆被每场至多 3 辆的上限拒绝
    r = client.post("/api/trucks", json={"code": "T4", "capacity_kg": 100})
    assert r.status_code == 409
    assert r.json()["error"]["code"] == "TRUCK_LIMIT_REACHED"
    assert r.json()["error"]["details"]["max_trucks_per_scene"] == 3

    # 车号唯一
    r = client.post("/api/trucks", json={"code": "T1", "capacity_kg": 100})
    assert r.status_code == 409 and r.json()["error"]["code"] == "TRUCK_EXISTS"

    # 载重必须是正整数千克
    for bad in (0, -5, 1.5):
        r = client.post("/api/trucks", json={"code": f"BAD{bad}", "capacity_kg": bad})
        assert r.status_code == 422, f"capacity={bad} -> {r.status_code}"
    r = client.post("/api/trucks", json={"code": "NO-CAP"})
    assert r.status_code == 422

    trucks = client.get("/api/trucks").json()["trucks"]
    assert {t["code"] for t in trucks} == {"T1", "T2", "T3"}
    assert all(t["status"] == "planned" and t["confirmed_by_dispatch_no"] is None for t in trucks)


def test_no_truck_blocks_dispatch(client: TestClient):
    # seed_demo=True 已带 3 辆车；用全新无种子库验证无车场景
    app = create_app(db_path=str(client.app.state.db.path) + ".empty", seed_demo_flag=False)
    with TestClient(app) as c:
        r = c.post("/api/dispatch-orders",
                   json={"items": [{"piece_code": "X", "weight_kg": 1}]})
        assert r.status_code == 400
        assert r.json()["error"]["code"] == "NO_TRUCK_REGISTERED"


# ---------------------------------------------------------------------------
# 请求边界
# ---------------------------------------------------------------------------

def test_dispatch_request_bounds_and_duplicates(client: TestClient):
    # 17 件超限
    r = client.post("/api/dispatch-orders",
                    json={"items": [{"piece_code": f"P{i}", "weight_kg": 1} for i in range(17)]})
    assert r.status_code == 422

    # 空清单 / 重量非正整数
    assert client.post("/api/dispatch-orders", json={"items": []}).status_code == 422
    r = client.post("/api/dispatch-orders",
                   json={"items": [{"piece_code": "P1", "weight_kg": 0}]})
    assert r.status_code == 422
    r = client.post("/api/dispatch-orders",
                    json={"items": [{"piece_code": "P1", "weight_kg": -3}]})
    assert r.status_code == 422

    # 单内件号重复 → 400
    r = client.post("/api/dispatch-orders", json={"items": [
        {"piece_code": "D-01", "weight_kg": 10},
        {"piece_code": "D-01", "weight_kg": 20},
    ]})
    assert r.status_code == 400 and r.json()["error"]["code"] == "DUPLICATE_PIECE_IN_DISPATCH"

    # 指定不存在的车号 → 404
    r = client.post("/api/dispatch-orders",
                    json={"truck_codes": ["NO-SUCH"],
                          "items": [{"piece_code": "D-01", "weight_kg": 10}]})
    assert r.status_code == 404 and r.json()["error"]["code"] == "TRUCK_NOT_FOUND"


def test_alias_fields_accepted(client: TestClient):
    # 别名字段：trucks / pieces / item_code / weight
    r = client.post("/api/dispatch", json={
        "trucks": ["T-01"],
        "dispatcher_name": "调度别名",
        "warehouse_code": "库房B",
        "pieces": [{"item_code": "D-05", "weight": 95}],
    })
    assert r.status_code == 201, r.text
    plan = r.json()
    assert plan["dispatcher"] == "调度别名" and plan["warehouse"] == "库房B"
    assert plan["trucks"][0]["truck_code"] == "T-01"
    assert plan["scheduled_items"][0]["piece_code"] == "D-05"


# ---------------------------------------------------------------------------
# 准入过滤 + 最优装载
# ---------------------------------------------------------------------------

def test_eligibility_filter_and_optimal_count(blank_client: TestClient):
    client = blank_client
    register_truck(client, "TA", 10)
    register_truck(client, "TB", 10)
    ok1 = make_done_piece(client, "OK1")  # 6
    ok2 = make_done_piece(client, "OK2")  # 5
    ok3 = make_done_piece(client, "OK3")  # 5
    heavy = make_done_piece(client, "HEAVY")  # 12 > 每车上限
    # 原位未拆完件
    assert client.post("/api/pieces", json={"code": "NOTDONE", "name": "原位件", "floor": True}).status_code == 201
    # 在办件
    client.post("/api/pieces", json={"code": "ACTIVEP", "name": "在办件", "floor": True})
    client.post("/api/orders", json={"piece_code": "ACTIVEP"})

    plan = create_plan(client, [
        ("OK1", 6), ("OK2", 5), ("OK3", 5), ("HEAVY", 12),
        ("NOTDONE", 2), ("ACTIVEP", 2), ("GHOST", 2),
    ])
    opt = plan["optimization"]
    assert opt["candidate_count"] == 7
    assert opt["eligible_count"] == 4
    assert opt["optimal_piece_count"] == 3
    assert opt["scheduled_count"] == 3
    assert opt["unscheduled_count"] == 1 and opt["ineligible_count"] == 3

    by_code = {t["truck_code"]: t for t in plan["trucks"]}
    assert len(plan["trucks"]) == 2
    # 精确最优之一：OK2+OK3=10 一车，OK1=6 另一车（确定性 tie-break 下大件先选）
    loads = {
        tuple(sorted(i["piece_code"] for i in t["items"])): t
        for t in plan["trucks"]
    }
    assert ("OK2", "OK3") in loads
    pair = loads[("OK2", "OK3")]
    assert pair["total_weight_kg"] == 10 and pair["remaining_kg"] == 0
    assert ("OK1",) in loads and loads[("OK1",)]["remaining_kg"] == 4

    unsched = {u["piece_code"]: u for u in plan["unscheduled_items"]}
    assert set(unsched) == {"HEAVY"}
    reason = unsched["HEAVY"]["reason"]
    assert "12kg" in reason and "剩余" in reason
    detail = unsched["HEAVY"]["capacity_detail"]
    assert all(d["fits"] is False and d["shortfall_kg"] > 0 for d in detail)

    inelig = {i["piece_code"]: i for i in plan["ineligible_items"]}
    assert inelig["NOTDONE"]["reason_code"] == "NOT_DISMANTLED"
    assert "原位" in inelig["NOTDONE"]["reason"]
    assert inelig["ACTIVEP"]["reason_code"] == "NOT_DISMANTLED"
    assert "在办" in inelig["ACTIVEP"]["reason"]
    assert inelig["GHOST"]["reason_code"] == "PIECE_NOT_REGISTERED"

    # 逐件视图结局一致
    outcomes = {i["piece_code"]: i["outcome"] for i in plan["items"]}
    assert outcomes == {
        "OK1": "scheduled", "OK2": "scheduled", "OK3": "scheduled",
        "HEAVY": "unscheduled", "NOTDONE": "ineligible",
        "ACTIVEP": "ineligible", "GHOST": "ineligible",
    }
    # 快照 revision 字段存在且为整数
    assert isinstance(plan["snapshot"]["revision"], int)


def test_optimizer_matches_bruteforce_random_cases():
    import random
    rng = random.Random(20261203)
    for case in range(60):
        n = rng.randint(1, 8)
        k = rng.randint(1, 3)
        items = [{"piece_code": f"I{i}", "weight_kg": rng.randint(1, 12)} for i in range(n)]
        trucks = [{"id": t, "code": f"T{t}", "capacity_kg": rng.randint(3, 20)} for t in range(k)]
        got = dispatch.solve_packing(items, trucks)
        # 暴力：每件可选 不装 / 车0..k-1；逐车校验容量，统计件数
        best = 0
        for choice in itertools.product(range(k + 1), repeat=n):
            loads = [0] * k
            count = 0
            ok = True
            for i, c in enumerate(choice):
                if c == k:
                    continue
                loads[c] += items[i]["weight_kg"]
                count += 1
            if all(loads[t] <= trucks[t]["capacity_kg"] for t in range(k)):
                best = max(best, count)
        assert got["best_count"] == best, (case, items, trucks, got["best_count"], best)
        # 方案本身必须可行
        for t, load in enumerate(got["loads"]):
            assert load["total_weight_kg"] <= trucks[t]["capacity_kg"]
        assert sum(1 for a in got["assign"] if a >= 0) == got["best_count"]


def test_seed_scene_dispatch_full_walkthrough(client: TestClient):
    trucks = client.get("/api/trucks").json()["trucks"]
    assert [t["code"] for t in trucks] == ["T-01", "T-02", "T-03"]
    cand = client.get("/api/dispatch/candidates").json()
    assert cand["count"] == 9 and {p["piece_code"] for p in cand["pieces"]} <= {
        f"D-0{i}" for i in range(1, 10)}

    weights = {"D-01": 620, "D-02": 130, "D-03": 760, "D-04": 940, "D-05": 95,
               "D-06": 55, "D-07": 260, "D-08": 480, "D-09": 380}
    plan = create_plan(client, list(weights.items()), warehouse="库房A", dispatcher="调度员甲")
    assert plan["optimization"]["optimal_piece_count"] == 9
    assert plan["optimization"]["scheduled_count"] == 9
    total_loaded = sum(t["total_weight_kg"] for t in plan["trucks"])
    assert total_loaded == sum(weights.values()) == 3720
    for t in plan["trucks"]:
        assert t["total_weight_kg"] <= t["capacity_kg"]

    no = plan["dispatch_no"]
    # 三车分别整车确认
    for t in plan["trucks"]:
        r = client.post(f"/api/dispatch-orders/{no}/trucks/{t['truck_code']}/confirm",
                        json={"worker": "装车口乙"})
        assert r.status_code == 200, r.text
        body = r.json()
        assert body["status"] == "confirmed" and body["idempotent_replay"] is False
        assert len(body["loaded_piece_codes"]) == t["item_count"]

    detail = client.get(f"/api/dispatch-orders/{no}").json()
    assert detail["status"] == "confirmed"
    assert all(t["status"] == "confirmed" for t in detail["trucks"])
    assert all(all(it["loaded"] for it in t["items"]) for t in detail["trucks"])

    # 候选池清空（9 件均已装车）
    assert client.get("/api/dispatch/candidates").json()["count"] == 0
    # 台账里 P-01..P-05 仍是原位可领（排车不改动既有工单状态机）
    cl = client.get("/api/checklist").json()
    assert cl["summary"]["claimable_pieces"] == 5


# ---------------------------------------------------------------------------
# 确认：幂等 / 重启持久化
# ---------------------------------------------------------------------------

def test_confirm_idempotent_replay_and_restart_persistence(tmp_path):
    db_path = tmp_path / "restart.db"
    app = create_app(db_path=str(db_path), seed_demo_flag=False)
    with TestClient(app) as c:
        register_truck(c, "R1", 100)
        make_done_piece(c, "RP1")
        plan = create_plan(c, [("RP1", 40)], trucks=["R1"])
        no, code = plan["dispatch_no"], "R1"
        r1 = c.post(f"/api/dispatch-orders/{no}/trucks/{code}/confirm", json={"worker": "口班"})
        assert r1.status_code == 200
        first = r1.json()
        assert first["idempotent_replay"] is False and first["confirmed_at"]

        # 同单同车重报 → 原结果
        r2 = c.post(f"/api/dispatch-orders/{no}/trucks/{code}/confirm", json={"worker": "重试"})
        assert r2.status_code == 200
        replay = r2.json()
        assert replay["idempotent_replay"] is True
        assert replay["confirmed_at"] == first["confirmed_at"]
        assert replay["loaded_piece_codes"] == first["loaded_piece_codes"]
        assert replay["item_count"] == first["item_count"]

    # 模拟容器重启：用同一 SQLite 文件新建 Database（无进程内状态）
    db2 = Database(db_path)
    detail = dispatch.get_dispatch(db2, no)
    assert detail["status"] == "confirmed"
    assert detail["trucks"][0]["status"] == "confirmed"
    # 重启后重报仍取原结果
    again = dispatch.confirm_truck(db2, no, code, worker="重启后重报")
    assert again["idempotent_replay"] is True
    assert again["confirmed_at"] == first["confirmed_at"]
    # 重启后仍可走 body 别名接口确认别的车（这里只有一车；验证查询与审计）
    events = services.list_audit(db2, limit=50)
    actions = [e["action"] for e in events]
    assert "DISPATCH_TRUCK_CONFIRMED" in actions
    assert actions.count("DISPATCH_CONFIRM_REPLAY") >= 2


def test_confirm_unknown_dispatch_and_truck(client: TestClient):
    r = client.post("/api/dispatch-orders/DP-NOPE/trucks/T-01/confirm", json={})
    assert r.status_code == 404 and r.json()["error"]["code"] == "DISPATCH_NOT_FOUND"

    plan = create_plan(client, [("D-05", 95)], trucks=["T-01"])
    no = plan["dispatch_no"]
    r = client.post(f"/api/dispatch-orders/{no}/trucks/T-02/confirm", json={})
    assert r.status_code == 404
    assert r.json()["error"]["code"] == "DISPATCH_TRUCK_NOT_ON_ORDER"
    assert r.json()["error"]["details"]["available_truck_codes"] == ["T-01"]

    r = client.post("/api/dispatch-confirm",
                    json={"dispatch_no": no, "truck_code": "T-01", "worker": "body口"})
    assert r.status_code == 200 and r.json()["status"] == "confirmed"


# ---------------------------------------------------------------------------
# 跨单冲突：车冲突 / 件冲突 / 整车退回 / 同单他车可确认
# ---------------------------------------------------------------------------

def test_cross_order_conflicts_whole_truck_rollback_and_other_truck_ok(blank_client: TestClient):
    client = blank_client
    register_truck(client, "V1", 100)
    register_truck(client, "V2", 100)
    register_truck(client, "V3", 100)
    for pc in ("P1", "P2", "P3", "P4"):
        make_done_piece(client, pc)

    # D1：P1=60 → V1；P2=60 → V2（100 容量下 60+60 同车超载，自然分两车）
    d1 = create_plan(client, [("P1", 60), ("P2", 60)], trucks=["V1", "V2"])
    d1_map = {t["truck_code"]: [i["piece_code"] for i in t["items"]] for t in d1["trucks"]}
    assert d1_map == {"V1": ["P1"], "V2": ["P2"]}, d1_map

    # D2 草稿（先于任何确认创建）：P3=70 → V1；P4=70 → V2
    d2 = create_plan(client, [("P3", 70), ("P4", 70)], trucks=["V1", "V2"])
    d2_map = {t["truck_code"]: [i["piece_code"] for i in t["items"]] for t in d2["trucks"]}
    assert d2_map == {"V1": ["P3"], "V2": ["P4"]}, d2_map

    # D1/V1 先确认成功
    r = client.post(f"/api/dispatch-orders/{d1['dispatch_no']}/trucks/V1/confirm", json={})
    assert r.status_code == 200 and r.json()["loaded_piece_codes"] == ["P1"]

    # D2/V1 撞车冲突 → 409，整车退回
    r = client.post(f"/api/dispatch-orders/{d2['dispatch_no']}/trucks/V1/confirm", json={})
    assert r.status_code == 409
    body = r.json()
    assert body["error"]["code"] == "DISPATCH_CONFIRM_CONFLICT"
    details = body["error"]["details"]
    assert details["rollback_scope"] == "whole_truck"
    assert any(c["type"] == "truck" and c["code"] == "V1"
               and c["other_dispatch_no"] == d1["dispatch_no"] for c in details["conflicts"])

    # 回滚后 D2/V1 仍为 planned、P3 未装车
    d2_after = client.get(f"/api/dispatch-orders/{d2['dispatch_no']}").json()
    v1 = next(t for t in d2_after["trucks"] if t["truck_code"] == "V1")
    assert v1["status"] == "planned" and v1["confirmed_at"] is None
    assert all(it["loaded"] is False for it in v1["items"])

    # 同单 D2 的 V2 不受影响 → 可独立确认成功
    r = client.post(f"/api/dispatch-orders/{d2['dispatch_no']}/trucks/V2/confirm", json={})
    assert r.status_code == 200, r.text
    assert r.json()["loaded_piece_codes"] == ["P4"]

    # 已装车的 P1 在新单算单时即被准入过滤（不进入优化、不生成车次）；
    # 跨单“件冲突在确认时裁决”的路径由 test_piece_conflict_... 双草稿用例覆盖。
    d3 = create_plan(client, [("P1", 60)], trucks=["V3"])
    assert d3["trucks"] == []
    assert d3["ineligible_items"][0]["piece_code"] == "P1"
    assert d3["ineligible_items"][0]["reason_code"] == "ALREADY_LOADED"

    # D2/V2 确认后 V2 已归 D2；D1 同车号 V2 的车次再确认 → 车冲突，整车退回
    r = client.post(f"/api/dispatch-orders/{d1['dispatch_no']}/trucks/V2/confirm", json={})
    assert r.status_code == 409
    conflicts_v2 = r.json()["error"]["details"]["conflicts"]
    assert any(c["type"] == "truck" and c["code"] == "V2"
               and c["other_dispatch_no"] == d2["dispatch_no"] for c in conflicts_v2)
    d1_after = client.get(f"/api/dispatch-orders/{d1['dispatch_no']}").json()
    d1_v2 = next(t for t in d1_after["trucks"] if t["truck_code"] == "V2")
    assert d1_v2["status"] == "planned" and all(it["loaded"] is False for it in d1_v2["items"])

    # 已确认的车不能再用于新建排车单（显式指定 V1）
    r = client.post("/api/dispatch-orders",
                    json={"truck_codes": ["V1"], "items": [{"piece_code": "P3", "weight_kg": 70}]})
    assert r.status_code == 409 and r.json()["error"]["code"] == "TRUCK_ALREADY_CONFIRMED"

    # 候选池：P1（D1/V1）、P4（D2/V2）已装车；P2（D1/V2 被退回）、
    # P3（D2/V1 被退回）仍为已拆完未装车，可被后续排车使用
    codes = {p["piece_code"] for p in client.get("/api/dispatch/candidates").json()["pieces"]}
    assert codes == {"P2", "P3"}, codes


def test_piece_conflict_when_same_piece_on_two_drafts_different_trucks(blank_client: TestClient):
    client = blank_client
    register_truck(client, "A", 100)
    register_truck(client, "B", 100)
    make_done_piece(client, "SHARED")
    d1 = create_plan(client, [("SHARED", 10)], trucks=["A"])
    d2 = create_plan(client, [("SHARED", 10)], trucks=["B"])
    assert d1["trucks"] and d2["trucks"]
    assert client.post(f"/api/dispatch-orders/{d1['dispatch_no']}/trucks/A/confirm", json={}).status_code == 200
    r = client.post(f"/api/dispatch-orders/{d2['dispatch_no']}/trucks/B/confirm", json={})
    assert r.status_code == 409
    assert any(c["type"] == "piece" and c["code"] == "SHARED"
               for c in r.json()["error"]["details"]["conflicts"])


# ---------------------------------------------------------------------------
# 服务层并发：同车重复确认 / 跨单抢车
# ---------------------------------------------------------------------------

def test_concurrent_same_truck_confirm_one_original_others_replay(db: Database):
    dispatch.register_truck(db, TruckIn(code="CT1", capacity_kg=100))
    services.register_piece(db, PieceIn(code="CP1", name="CP1", floor=True))
    no_order = services.claim_order(db, ClaimIn(piece_code="CP1"))
    services.complete_order(db, no_order["order_no"])
    plan = dispatch.create_dispatch(db, DispatchCreateIn(
        truck_codes=["CT1"], items=[DispatchItemIn(piece_code="CP1", weight_kg=10)]))
    no = plan["dispatch_no"]
    barrier = threading.Barrier(4)

    def work(_: int):
        barrier.wait()
        try:
            res = dispatch.confirm_truck(db, no, "CT1", worker="并发口")
            return ("ok", bool(res.get("idempotent_replay")))
        except APIError as exc:
            return ("err", exc.code)

    with ThreadPoolExecutor(max_workers=4) as pool:
        results = list(pool.map(work, range(4)))
    assert all(r[0] == "ok" for r in results), results
    replays = [r for r in results if r[1] is True]
    originals = [r for r in results if r[1] is False]
    assert len(originals) == 1 and len(replays) == 3, results


def test_concurrent_conflicting_truck_confirm_serializes(db: Database):
    dispatch.register_truck(db, TruckIn(code="CT2", capacity_kg=100))
    for pc in ("CQ1", "CQ2"):
        services.register_piece(db, PieceIn(code=pc, name=pc, floor=True))
        on = services.claim_order(db, ClaimIn(piece_code=pc))
        services.complete_order(db, on["order_no"])
    d1 = dispatch.create_dispatch(db, DispatchCreateIn(
        truck_codes=["CT2"], items=[DispatchItemIn(piece_code="CQ1", weight_kg=10)]))
    d2 = dispatch.create_dispatch(db, DispatchCreateIn(
        truck_codes=["CT2"], items=[DispatchItemIn(piece_code="CQ2", weight_kg=10)]))
    barrier = threading.Barrier(2)

    def work(args):
        no, pc = args
        barrier.wait()
        try:
            dispatch.confirm_truck(db, no, "CT2")
            return ("ok", no)
        except APIError as exc:
            return ("err", exc.code)

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(work, [(d1["dispatch_no"], "CQ1"),
                                       (d2["dispatch_no"], "CQ2")]))
    statuses = sorted(r[0] for r in results)
    assert statuses == ["err", "ok"], results
    err = next(r for r in results if r[0] == "err")
    assert err[1] == "DISPATCH_CONFIRM_CONFLICT"
    # 恰好一张车次确认
    confirmed = dispatch.list_dispatches(db)["dispatch_orders"]
    total_confirmed_trucks = sum(d["confirmed_truck_count"] for d in confirmed)
    assert total_confirmed_trucks == 1


# ---------------------------------------------------------------------------
# /docs / OpenAPI / 中文路径
# ---------------------------------------------------------------------------

def test_docs_openapi_and_chinese_alias(client: TestClient):
    assert client.get("/docs").status_code == 200
    spec = client.get("/openapi.json").json()
    paths = spec["paths"]
    for p in ("/api/trucks", "/api/dispatch-orders", "/api/dispatch-orders/{dispatch_no}",
              "/api/dispatch-orders/{dispatch_no}/trucks/{truck_code}/confirm",
              "/api/dispatch-confirm", "/api/dispatch/candidates", "/api/装车确认", "/api/排车单"):
        assert p in paths, p
    # 中文路径可交互：先建一张单，再用中文确认路径走通
    r = client.get("/api/排车单")
    assert r.status_code == 200 and "dispatch_orders" in r.json()
    plan = create_plan(client, [("D-05", 95)], trucks=["T-01"])
    r = client.post("/api/装车确认", json={
        "dispatch_no": plan["dispatch_no"], "truck_code": "T-01", "worker": "中文口"})
    assert r.status_code == 200, r.text
    assert r.json()["status"] == "confirmed"
