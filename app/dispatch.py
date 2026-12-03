"""排车调度领域服务：车辆登记、多车装载优化、排车单、装车口整车确认。

业务规则（对应任务）
--------------------
- 每场（本 SQLite 库 = 单场撤展）至多登记 3 辆车，每辆车有**固定**载重上限
  （正整数千克）；车辆编号全场唯一。
- 一次排车请求填 1–16 个件号及各自**实称重量**（正整数千克）。
- 算单只使用同一份已入账状态（单个写事务内重读）：候选件必须是
  `pieces.status='done'`（已通过既有工单流程报拆完）且尚未装车
  （没有任何排车车次确认把它 loaded）的件；车必须是尚未被任何排车单
  整车确认的车（草稿排车单之间不互锁，冲突在装车确认时按最新状态裁决）。
- 优化目标：在各车固定载重内，最大化能带走的**件数**（等权件数目标；
  同件数下最大化总重量作为确定性 tie-break）。件数 ≤16、车 ≤3，
  用“按重量降序 + 回溯分支限界 + 同剩余容量车对称剪枝”求精确最优。
- 排车单逐件给出结局：已排入某车 / 准入但载重内放不下（逐车剩余容量说明）/
  不符合准入（未报拆完、已装车、件号不存在等）。
- 装车口凭 `dispatch_no + truck_code` 对**一个车次整车确认**：
  * 同单同车重复确认 → 返回首次原结果（幂等），标记 idempotent_replay；
  * 车或本车任一件已被**别的单**确认 → 409 DISPATCH_CONFIRM_CONFLICT，
    列明冲突方，本车整笔事务回滚（“整车退回”），不写任何装车状态；
  * 同一排车单上其他无冲突车次不受影响，可各自独立确认。
- 全部动作落 audit_events；排车单号用 counters.dispatch_seq 原子生成。
"""
from __future__ import annotations

import json
import sqlite3
from typing import Any

from .db import Database
from .errors import APIError
from .schemas import (
    DispatchCreateIn,
    DispatchConfirmIn,
    TruckIn,
)
from .services import _bump_revision, _now_iso, _record_event

# 常量（与 schemas 边界保持一致，便于服务层直接引用）
MAX_TRUCKS = 3
MAX_ITEMS = 16

TRUCK_PLANNED = "planned"
TRUCK_CONFIRMED = "confirmed"

DISPATCH_PLANNED = "planned"
DISPATCH_PARTIAL = "partially_confirmed"
DISPATCH_CONFIRMED = "confirmed"

OUT_SCHEDULED = "scheduled"
OUT_UNSCHEDULED = "unscheduled"
OUT_INELIGIBLE = "ineligible"


# ---------------------------------------------------------------------------
# 小工具 / 序列化
# ---------------------------------------------------------------------------

def _truck_brief(row: sqlite3.Row) -> dict[str, Any]:
    return {
        "id": row["id"],
        "code": row["code"],
        "name": row["name"],
        "capacity_kg": int(row["capacity_kg"]),
        "note": row["note"],
        "created_at": row["created_at"],
    }


def _next_dispatch_no(conn: sqlite3.Connection) -> str:
    row = conn.execute(
        "UPDATE counters SET value = value + 1 WHERE key = 'dispatch_seq' RETURNING value"
    ).fetchone()
    seq = int(row[0]) if row else 1
    # 与工单同为 UTC 日期前缀；序号独立序列。
    from datetime import datetime, timezone

    day = datetime.now(timezone.utc).strftime("%Y%m%d")
    return f"DP-{day}-{seq:04d}"


def _confirmed_truck_elsewhere(
    conn: sqlite3.Connection, truck_id: int, exclude_dispatch_id: int | None = None
) -> sqlite3.Row | None:
    sql = (
        "SELECT dt.*, d.dispatch_no AS dispatch_no, d.created_at AS dispatch_created_at "
        "FROM dispatch_trucks dt JOIN dispatch_orders d ON d.id = dt.dispatch_id "
        "WHERE dt.truck_id = ? AND dt.status = 'confirmed'"
    )
    args: list[Any] = [truck_id]
    if exclude_dispatch_id is not None:
        sql += " AND dt.dispatch_id <> ?"
        args.append(exclude_dispatch_id)
    sql += " ORDER BY dt.confirmed_at LIMIT 1"
    return conn.execute(sql, args).fetchone()


def _piece_loaded_elsewhere(
    conn: sqlite3.Connection, piece_id: int, exclude_dispatch_id: int
) -> sqlite3.Row | None:
    return conn.execute(
        """
        SELECT di.piece_code AS piece_code, di.weight_kg AS weight_kg,
               dt.truck_code AS truck_code, dt.confirmed_at AS confirmed_at,
               d.dispatch_no AS dispatch_no
          FROM dispatch_items di
          JOIN dispatch_trucks dt ON dt.id = di.dispatch_truck_id
          JOIN dispatch_orders d ON d.id = dt.dispatch_id
         WHERE di.piece_id = ? AND di.loaded = 1 AND dt.dispatch_id <> ?
         ORDER BY dt.confirmed_at LIMIT 1
        """,
        (piece_id, exclude_dispatch_id),
    ).fetchone()


def _piece_loaded_anywhere(conn: sqlite3.Connection, piece_id: int) -> sqlite3.Row | None:
    return conn.execute(
        """
        SELECT di.piece_code AS piece_code, dt.truck_code AS truck_code,
               dt.confirmed_at AS confirmed_at, d.dispatch_no AS dispatch_no
          FROM dispatch_items di
          JOIN dispatch_trucks dt ON dt.id = di.dispatch_truck_id
          JOIN dispatch_orders d ON d.id = dt.dispatch_id
         WHERE di.piece_id = ? AND di.loaded = 1
         ORDER BY dt.confirmed_at LIMIT 1
        """,
        (piece_id,),
    ).fetchone()


# ---------------------------------------------------------------------------
# 精确装箱优化：≤16 件 × ≤3 车，最大化件数
# ---------------------------------------------------------------------------

def solve_packing(
    items: list[dict[str, Any]], trucks: list[dict[str, Any]]
) -> dict[str, Any]:
    """返回精确最优装载方案。

    入参 items 每项含 ``piece_code``/``weight_kg``（均已通过准入）；
    trucks 每项含 ``id``/``code``/``capacity_kg``。

    返回：
      assign: 与 items 同序的车下标列表（-1 = 未排入）；
      loads: 每车的装载明细与剩余容量；
      unassigned_indices: 未排入的 items 下标；
      best_count/best_weight/nodes/algorithm。
    """
    n = len(items)
    k = len(trucks)
    # 重量降序、件号升序：大件先决策，剪枝更早生效，且结果确定可复现。
    order = sorted(range(n), key=lambda i: (-int(items[i]["weight_kg"]), items[i]["piece_code"]))
    weights = [int(items[i]["weight_kg"]) for i in order]
    caps = [int(t["capacity_kg"]) for t in trucks]
    remaining = list(caps)
    assign_pos = [-1] * n  # order 位置 -> 车下标
    best_assign: list[int] | None = None
    best_count = -1
    best_weight = -1
    nodes = 0

    def dfs(pos: int, count: int, weight_sum: int) -> None:
        nonlocal best_assign, best_count, best_weight, nodes
        nodes += 1
        # 上界：即使剩余件全部能装，件数也不超过 count + (n-pos)；
        # 严格小于当前最优件数时剪枝（同件数仍要继续以争取更大总重量）。
        if count + (n - pos) < best_count:
            return
        if pos == n:
            if count > best_count or (count == best_count and weight_sum > best_weight):
                best_count = count
                best_weight = weight_sum
                best_assign = assign_pos.copy()
            return
        w = weights[pos]
        # 分支 1..k：装入某辆装得下的车。
        # 同一搜索状态下剩余容量相同的车彼此对称，只试第一辆（确定性）。
        seen_remaining: set[int] = set()
        for t in range(k):
            if w <= remaining[t] and remaining[t] not in seen_remaining:
                seen_remaining.add(remaining[t])
                remaining[t] -= w
                assign_pos[pos] = t
                dfs(pos + 1, count + 1, weight_sum + w)
                assign_pos[pos] = -1
                remaining[t] += w
        # 分支：该件本单不排。
        dfs(pos + 1, count, weight_sum)

    if n > 0 and k > 0:
        dfs(0, 0, 0)
    else:
        best_assign = [-1] * n
        best_count = 0
        best_weight = 0

    assert best_assign is not None
    # 还原为原始 items 顺序。
    assign_by_item = [-1] * n
    for pos, truck_idx in enumerate(best_assign):
        if truck_idx >= 0:
            assign_by_item[order[pos]] = truck_idx

    loads: list[dict[str, Any]] = []
    for t, truck in enumerate(trucks):
        idxs = [i for i in range(n) if assign_by_item[i] == t]
        total_w = sum(int(items[i]["weight_kg"]) for i in idxs)
        loads.append(
            {
                "truck_index": t,
                "truck_id": truck["id"],
                "truck_code": truck["code"],
                "truck_name": truck.get("name", ""),
                "capacity_kg": int(truck["capacity_kg"]),
                "item_count": len(idxs),
                "total_weight_kg": total_w,
                "remaining_kg": int(truck["capacity_kg"]) - total_w,
                "item_indices": idxs,
            }
        )
    unassigned = [i for i in range(n) if assign_by_item[i] == -1]
    return {
        "assign": assign_by_item,
        "loads": loads,
        "unassigned_indices": unassigned,
        "best_count": best_count,
        "best_weight": best_weight,
        "nodes": nodes,
        "algorithm": "exact_dfs_branch_and_bound_with_symmetry_pruning",
        "objective": "maximize_assigned_piece_count_then_total_weight",
    }


# ---------------------------------------------------------------------------
# 车辆登记 / 查询
# ---------------------------------------------------------------------------

def register_truck(db: Database, payload: TruckIn) -> dict[str, Any]:
    code = payload.code.strip()
    with db.write_tx() as conn:
        existing = conn.execute("SELECT id FROM trucks WHERE code=?", (code,)).fetchone()
        if existing is not None:
            raise APIError(
                409,
                "TRUCK_EXISTS",
                f"车号已登记：{code}",
                {"truck_code": code, "truck_id": existing["id"]},
            )
        count = conn.execute("SELECT COUNT(*) AS c FROM trucks").fetchone()["c"]
        if count >= MAX_TRUCKS:
            rows = conn.execute("SELECT code, capacity_kg FROM trucks ORDER BY id").fetchall()
            raise APIError(
                409,
                "TRUCK_LIMIT_REACHED",
                f"每场至多登记 {MAX_TRUCKS} 辆车，当前已登记 {count} 辆；"
                "如需换车请用 /api/admin/reset 清空本场后重新登记",
                {
                    "max_trucks_per_scene": MAX_TRUCKS,
                    "existing_trucks": [dict(r) for r in rows],
                },
            )
        cur = conn.execute(
            "INSERT INTO trucks(code, name, capacity_kg, note) VALUES (?, ?, ?, ?)",
            (code, payload.name.strip(), payload.capacity_kg, payload.note.strip()),
        )
        truck_id = int(cur.lastrowid)
        _record_event(
            conn, "TRUCK_REGISTERED", "truck", code,
            detail={"capacity_kg": payload.capacity_kg, "name": payload.name.strip()},
        )
        _bump_revision(conn)
        row = conn.execute("SELECT * FROM trucks WHERE id=?", (truck_id,)).fetchone()
        return truck_dict(conn, row)


def truck_dict(conn: sqlite3.Connection, row: sqlite3.Row) -> dict[str, Any]:
    d = _truck_brief(row)
    confirmed = _confirmed_truck_elsewhere(conn, row["id"])  # 不含排除：任意已确认单
    planned = conn.execute(
        """
        SELECT d.dispatch_no AS dispatch_no, dt.status AS status
          FROM dispatch_trucks dt JOIN dispatch_orders d ON d.id = dt.dispatch_id
         WHERE dt.truck_id = ? AND dt.status = 'planned'
         ORDER BY dt.id
        """,
        (row["id"],),
    ).fetchall()
    d["confirmed_by_dispatch_no"] = confirmed["dispatch_no"] if confirmed else None
    d["confirmed_at"] = confirmed["confirmed_at"] if confirmed else None
    d["status"] = TRUCK_CONFIRMED if confirmed else TRUCK_PLANNED
    d["planned_dispatch_nos"] = [r["dispatch_no"] for r in planned]
    return d


def list_trucks(db: Database) -> list[dict[str, Any]]:
    with db.read_snapshot() as conn:
        rows = conn.execute("SELECT * FROM trucks ORDER BY id").fetchall()
        return [truck_dict(conn, r) for r in rows]


def get_truck(db: Database, code: str) -> dict[str, Any]:
    with db.read_snapshot() as conn:
        row = conn.execute("SELECT * FROM trucks WHERE code=?", (code.strip(),)).fetchone()
        if row is None:
            raise APIError(404, "TRUCK_NOT_FOUND", f"车辆不存在：{code}")
        d = truck_dict(conn, row)
        assignments = conn.execute(
            """
            SELECT d.dispatch_no AS dispatch_no, dt.status AS status,
                   dt.item_count AS item_count, dt.total_weight_kg AS total_weight_kg,
                   dt.confirmed_at AS confirmed_at
              FROM dispatch_trucks dt JOIN dispatch_orders d ON d.id = dt.dispatch_id
             WHERE dt.truck_id = ? ORDER BY dt.id DESC
            """,
            (row["id"],),
        ).fetchall()
        d["dispatch_assignments"] = [dict(r) for r in assignments]
        return d


def candidate_pieces(db: Database) -> dict[str, Any]:
    """可排车候选件：已报拆完（pieces.status='done'）且尚未装车。

    附最近一次排车填写的实称重量作为表单参考（重量以本次排车提交为准）。
    """
    with db.read_snapshot() as conn:
        rev_row = conn.execute("SELECT value FROM counters WHERE key='revision'").fetchone()
        revision = int(rev_row["value"]) if rev_row else 0
        rows = conn.execute(
            """
            SELECT p.id, p.code, p.name, p.floor, p.status,
                   (SELECT di.weight_kg FROM dispatch_items di
                     WHERE di.piece_id = p.id ORDER BY di.id DESC LIMIT 1) AS last_weight_kg,
                   (SELECT d.dispatch_no FROM dispatch_items di
                      JOIN dispatch_trucks dt ON dt.id = di.dispatch_truck_id
                      JOIN dispatch_orders d ON d.id = dt.dispatch_id
                     WHERE di.piece_id = p.id AND di.loaded = 1
                     ORDER BY dt.confirmed_at DESC LIMIT 1) AS loaded_dispatch_no
              FROM pieces p
             WHERE p.status = 'done'
             AND NOT EXISTS (
                 SELECT 1 FROM dispatch_items di
                  JOIN dispatch_trucks dt ON dt.id = di.dispatch_truck_id
                 WHERE di.piece_id = p.id AND di.loaded = 1
             )
             ORDER BY p.code
            """
        ).fetchall()
        trucks = list_trucks(db)
        return {
            "snapshot_revision": revision,
            "weight_unit": "kg",
            "count": len(rows),
            "pieces": [
                {
                    "piece_id": r["id"],
                    "piece_code": r["code"],
                    "piece_name": r["name"],
                    "floor": bool(r["floor"]),
                    "status": r["status"],
                    "last_weighed_weight_kg": r["last_weight_kg"],
                    "loaded_dispatch_no": r["loaded_dispatch_no"],
                    "eligible": True,
                    "hint": "已报拆完且未装车；排车时仍需填写本次实称重量（正整数千克）",
                }
                for r in rows
            ],
            "trucks": trucks,
            "limits": {"max_trucks_per_scene": MAX_TRUCKS, "max_items_per_plan": MAX_ITEMS},
        }


# ---------------------------------------------------------------------------
# 排车单：生成与查询
# ---------------------------------------------------------------------------

def _load_plan(conn: sqlite3.Connection, dispatch_no: str) -> sqlite3.Row:
    row = conn.execute(
        "SELECT * FROM dispatch_orders WHERE dispatch_no=?", (dispatch_no.strip(),)
    ).fetchone()
    if row is None:
        raise APIError(404, "DISPATCH_NOT_FOUND", f"排车单不存在：{dispatch_no}")
    return row


def dispatch_dict(conn: sqlite3.Connection, row: sqlite3.Row) -> dict[str, Any]:
    """从 plan_json 还原排车单，并叠加车次/件的最新确认状态。"""
    try:
        plan = json.loads(row["plan_json"] or "{}")
    except json.JSONDecodeError:  # pragma: no cover - 内部数据不应损坏
        plan = {}

    dt_rows = conn.execute(
        "SELECT * FROM dispatch_trucks WHERE dispatch_id=? ORDER BY id", (row["id"],)
    ).fetchall()
    dt_by_code = {r["truck_code"]: r for r in dt_rows}
    loaded_codes = {
        r["piece_code"]
        for r in conn.execute(
            "SELECT piece_code FROM dispatch_items WHERE dispatch_id=? AND loaded=1",
            (row["id"],),
        ).fetchall()
    }

    trucks_out: list[dict[str, Any]] = []
    for t in plan.get("trucks", []):
        t = dict(t)
        dt = dt_by_code.get(t["truck_code"])
        if dt is not None:
            t["status"] = dt["status"]
            t["confirmed_at"] = dt["confirmed_at"]
            t["confirm_worker"] = dt["confirm_worker"]
            t["dispatch_truck_id"] = dt["id"]
        for it in t.get("items", []):
            it["loaded"] = it.get("piece_code") in loaded_codes
        trucks_out.append(t)

    items_out = plan.get("items", [])
    for it in items_out:
        it["loaded"] = it.get("piece_code") in loaded_codes

    confirmed_n = sum(1 for r in dt_rows if r["status"] == TRUCK_CONFIRMED)
    total_n = len(dt_rows)
    live_status = (
        DISPATCH_CONFIRMED if total_n and confirmed_n == total_n
        else DISPATCH_PARTIAL if confirmed_n
        else DISPATCH_PLANNED
    )

    plan.update(
        {
            "id": row["id"],
            "dispatch_no": row["dispatch_no"],
            "status": live_status,
            "persisted_status": row["status"],
            "created_at": row["created_at"],
            "snapshot_revision": row["snapshot_revision"],
            "candidate_count": row["candidate_count"],
            "eligible_count": row["eligible_count"],
            "scheduled_count": row["scheduled_count"],
            "trucks": trucks_out,
            "items": items_out,
            "confirmations": [
                {
                    "truck_code": r["truck_code"],
                    "status": r["status"],
                    "confirmed_at": r["confirmed_at"],
                    "confirm_worker": r["confirm_worker"],
                    "item_count": r["item_count"],
                    "total_weight_kg": r["total_weight_kg"],
                }
                for r in dt_rows
            ],
        }
    )
    return plan


def create_dispatch(db: Database, payload: DispatchCreateIn) -> dict[str, Any]:
    items_in = payload.items
    if len(items_in) > MAX_ITEMS:  # Pydantic 已拦，服务层再兜底
        raise APIError(422, "TOO_MANY_ITEMS", f"一次排车至多 {MAX_ITEMS} 个件号")

    with db.write_tx() as conn:
        rev_row = conn.execute("SELECT value FROM counters WHERE key='revision'").fetchone()
        base_revision = int(rev_row["value"]) if rev_row else 0

        all_truck_rows = conn.execute("SELECT * FROM trucks ORDER BY id").fetchall()
        if not all_truck_rows:
            raise APIError(
                400,
                "NO_TRUCK_REGISTERED",
                "本场还没有登记车辆；请先调用 POST /api/trucks 登记至多 3 辆车（含固定载重上限）",
                {"max_trucks_per_scene": MAX_TRUCKS},
            )
        trucks_by_code = {r["code"]: r for r in all_truck_rows}

        # 1) 确定本次可参与排车的车：显式指定子集 or 默认全部“尚未确认”的车。
        requested = list(payload.truck_codes)
        if requested:
            missing = [c for c in requested if c not in trucks_by_code]
            if missing:
                raise APIError(
                    404,
                    "TRUCK_NOT_FOUND",
                    f"指定的车号未登记：{', '.join(missing)}；已登记："
                    f"{', '.join(trucks_by_code) or '（无）'}",
                    {"missing_truck_codes": missing,
                     "registered_truck_codes": list(trucks_by_code)},
                )
            pool_rows = [trucks_by_code[c] for c in requested]
            for t in pool_rows:
                confirmed = _confirmed_truck_elsewhere(conn, t["id"])
                if confirmed is not None:
                    raise APIError(
                        409,
                        "TRUCK_ALREADY_CONFIRMED",
                        f"车 {t['code']} 已由排车单 {confirmed['dispatch_no']} 整车确认，"
                        "不能再用于新排车单；装车口对跨单冲突也会整车退回",
                        {"truck_code": t["code"],
                         "confirmed_dispatch_no": confirmed["dispatch_no"]},
                    )
        else:
            pool_rows = [
                t for t in all_truck_rows
                if _confirmed_truck_elsewhere(conn, t["id"]) is None
            ]
            if not pool_rows:
                raise APIError(
                    409,
                    "ALL_TRUCKS_CONFIRMED",
                    "本场登记的车辆均已在某张排车单上整车确认，没有尚未确认的车可排；"
                    "请登记新车（每场至多 3 辆）或重置本场",
                    {"registered_truck_codes": list(trucks_by_code)},
                )

        pool_trucks = [
            {"id": t["id"], "code": t["code"], "name": t["name"],
             "capacity_kg": int(t["capacity_kg"])}
            for t in pool_rows
        ]

        # 2) 请求内件号去重（同一单同一件不得出现两行）。
        seen_codes: set[str] = set()
        duplicates: list[str] = []
        for it in items_in:
            code = it.piece_code.strip()
            if code in seen_codes and code not in duplicates:
                duplicates.append(code)
            seen_codes.add(code)
        if duplicates:
            raise APIError(
                400,
                "DUPLICATE_PIECE_IN_DISPATCH",
                f"同一张排车单中件号重复：{', '.join(duplicates)}；每件只填一行实称重量",
                {"duplicate_piece_codes": duplicates},
            )

        # 3) 用当前已入账状态逐件做准入核对（同一份状态、同一事务）。
        evaluated: list[dict[str, Any]] = []
        eligible: list[dict[str, Any]] = []
        for it in items_in:
            code = it.piece_code.strip()
            weight = int(it.weight_kg)
            p = conn.execute("SELECT * FROM pieces WHERE code=?", (code,)).fetchone()
            entry: dict[str, Any] = {
                "piece_code": code,
                "weight_kg": weight,
                "piece_id": p["id"] if p else None,
                "piece_name": p["name"] if p else "",
                "current_status": p["status"] if p else None,
                "eligible": False,
                "outcome": OUT_INELIGIBLE,
                "assigned_truck_code": None,
                "loaded": False,
                "reason_code": "",
                "reason": "",
            }
            if p is None:
                entry["reason_code"] = "PIECE_NOT_REGISTERED"
                entry["reason"] = f"件号 {code} 不在本场展品台账中，无法排车；请先登记展品"
            else:
                loaded_row = _piece_loaded_anywhere(conn, p["id"])
                if p["status"] != "done":
                    status_label = {"in_place": "原位未领单", "active": "在办（尚未报拆完）",
                                    "done": "已报拆完"}.get(p["status"], p["status"])
                    entry["reason_code"] = "NOT_DISMANTLED"
                    entry["reason"] = (
                        f"件 {code} 当前状态为「{status_label}」；排车只接收已通过工单"
                        "报拆完（pieces.status=done）的件，请先在既有工单流程报拆完"
                    )
                elif loaded_row is not None:
                    entry["reason_code"] = "ALREADY_LOADED"
                    entry["reason"] = (
                        f"件 {code} 已在排车单 {loaded_row['dispatch_no']} 的车 "
                        f"{loaded_row['truck_code']} 上整车确认装车（{loaded_row['confirmed_at']}），"
                        "不能重复排车"
                    )
                else:
                    entry["eligible"] = True
                    entry["outcome"] = OUT_UNSCHEDULED  # 优化后再改 scheduled
                    entry["reason_code"] = "PENDING_OPTIMIZATION"
                    entry["reason"] = "已报拆完且未装车，进入载重优化"
                    eligible.append({"piece_code": code, "weight_kg": weight,
                                     "piece_id": p["id"], "piece_name": p["name"]})
            evaluated.append(entry)

        # 4) 精确优化（只在准入件 × 尚未确认车之间分配）。
        solution = solve_packing(eligible, pool_trucks)

        # 5) 组装车次装载与逐件结局、未排上原因。
        truck_manifests: list[dict[str, Any]] = []
        used_truck_ids: set[int] = set()
        for load in solution["loads"]:
            idxs = load["item_indices"]
            if not idxs:
                continue  # 没有分到件的车不生成车次行（不参与本单确认）
            used_truck_ids.add(load["truck_id"])
            manifest_items: list[dict[str, Any]] = []
            for i in idxs:
                e = eligible[i]
                ev = next(x for x in evaluated if x["piece_code"] == e["piece_code"])
                ev["outcome"] = OUT_SCHEDULED
                ev["assigned_truck_code"] = load["truck_code"]
                ev["reason_code"] = "ASSIGNED"
                ev["reason"] = (
                    f"排入车 {load['truck_code']}：实称 {e['weight_kg']}kg，"
                    f"该车装载后总重 {load['total_weight_kg']}kg / 上限 {load['capacity_kg']}kg"
                )
                manifest_items.append({
                    "piece_code": e["piece_code"],
                    "piece_name": e["piece_name"],
                    "piece_id": e["piece_id"],
                    "weight_kg": e["weight_kg"],
                })
            truck_manifests.append({
                "truck_code": load["truck_code"],
                "truck_name": load["truck_name"],
                "capacity_kg": load["capacity_kg"],
                "item_count": load["item_count"],
                "total_weight_kg": load["total_weight_kg"],
                "remaining_kg": load["remaining_kg"],
                "load_ratio": round(load["total_weight_kg"] / load["capacity_kg"], 4)
                if load["capacity_kg"] else 0,
                "status": TRUCK_PLANNED,
                "confirmed_at": None,
                "confirm_worker": "",
                "items": manifest_items,
            })

        # 未排入的准入件：依据最优方案中各车剩余容量给出可核对的原因。
        load_by_code = {m["truck_code"]: m for m in truck_manifests}
        for i in solution["unassigned_indices"]:
            e = eligible[i]
            ev = next(x for x in evaluated if x["piece_code"] == e["piece_code"])
            ev["outcome"] = OUT_UNSCHEDULED
            ev["reason_code"] = "NO_CAPACITY_IN_OPTIMAL_PLAN"
            residuals = []
            for t in pool_trucks:
                # 该车在最终方案里的剩余容量（未使用的车剩余=容量）。
                m = load_by_code.get(t["code"])
                rem = m["remaining_kg"] if m else int(t["capacity_kg"])
                residuals.append((t["code"], int(t["capacity_kg"]), rem))
            fits = [code for code, _cap, rem in residuals if e["weight_kg"] <= rem]
            detail_txt = "；".join(
                f"车 {code} 上限 {cap}kg、本方案剩余 {rem}kg" for code, cap, rem in residuals
            )
            if fits:
                # 理论上精确最优不会出现“还能塞下却没排”，这里作为防御性说明。
                ev["reason"] = (
                    f"件 {e['piece_code']} 重 {e['weight_kg']}kg；最优件数方案下"
                    f"按当前排法可放入 {', '.join(fits)}，但等件数 tie-break 未选该排法"
                )
            else:
                gaps = "、".join(
                    f"车 {code} 还差 {e['weight_kg'] - rem}kg"
                    for code, _cap, rem in residuals
                )
                ev["reason"] = (
                    f"件 {e['piece_code']}（{e['piece_name'] or '未命名'}）实称 "
                    f"{e['weight_kg']}kg，超过本排车单最优（最多带走 "
                    f"{solution['best_count']} 件）方案中每辆尚未确认车的剩余载重"
                    f"（{detail_txt}；缺口：{gaps}）；在不替换已排件、不增派车的前提下无法带走。"
                    "可复核实称重量、调整装车次序/互换件，或为后续批次另开排车单"
                )
                ev["capacity_detail"] = [
                    {"truck_code": code, "capacity_kg": cap, "remaining_kg": rem,
                     "piece_weight_kg": e["weight_kg"], "fits": False,
                     "shortfall_kg": e["weight_kg"] - rem}
                    for code, cap, rem in residuals
                ]

        ineligible = [e for e in evaluated if e["outcome"] == OUT_INELIGIBLE]
        unscheduled = [e for e in evaluated if e["outcome"] == OUT_UNSCHEDULED]
        scheduled = [e for e in evaluated if e["outcome"] == OUT_SCHEDULED]

        # 未参与本单的登记车（显式指定时不会发生；默认池里若一辆都没分到件）。
        used_codes = {m["truck_code"] for m in truck_manifests}
        unused_trucks = [
            {
                "truck_code": t["code"],
                "truck_name": t["name"],
                "capacity_kg": t["capacity_kg"],
                "reason": "本批候选件在最优排法下无需使用该车（无件可在不超载前提下装入）",
            }
            for t in pool_trucks if t["code"] not in used_codes
        ]
        # 登记了但因已确认而不在池中的车，也在响应里交代。
        confirmed_excluded_trucks = [
            {"truck_code": t["code"], "capacity_kg": int(t["capacity_kg"]),
             "reason": "该车已在其他排车单整车确认，按规则不参与新单分配"}
            for t in all_truck_rows
            if _confirmed_truck_elsewhere(conn, t["id"]) is not None
            and t["code"] not in requested
        ]

        dispatch_no = _next_dispatch_no(conn)
        now = _now_iso()
        total_capacity = sum(int(t["capacity_kg"]) for t in pool_trucks)
        used_capacity = sum(m["total_weight_kg"] for m in truck_manifests)
        plan: dict[str, Any] = {
            "title": "排车单（撤展展品 → 同一库房）",
            "dispatch_no": dispatch_no,
            "generated_at": now,
            "warehouse": payload.warehouse,
            "dispatcher": payload.dispatcher,
            "note": payload.note,
            "snapshot": {
                "revision": base_revision,
                "mode": "single_write_transaction_reread_committed_state",
                "note": "算单只使用本事务内重读的同一份已入账台账状态；"
                        "仅已报拆完且未装车的件参与优化，仅尚未确认的车可被分配",
            },
            "limits": {
                "max_trucks_per_scene": MAX_TRUCKS,
                "max_items_per_plan": MAX_ITEMS,
                "weight_unit": "kg",
                "weights_are_positive_integers": True,
            },
            "optimization": {
                "objective": solution["objective"],
                "algorithm": solution["algorithm"],
                "search_nodes": solution["nodes"],
                "trucks_in_pool": len(pool_trucks),
                "candidate_count": len(items_in),
                "eligible_count": len(eligible),
                "scheduled_count": len(scheduled),
                "unscheduled_count": len(unscheduled),
                "ineligible_count": len(ineligible),
                "optimal_piece_count": solution["best_count"],
                "scheduled_total_weight_kg": solution["best_weight"],
                "pool_capacity_total_kg": total_capacity,
                "used_capacity_total_kg": used_capacity,
            },
            "trucks": truck_manifests,
            "unused_trucks": unused_trucks,
            "already_confirmed_trucks_excluded": confirmed_excluded_trucks,
            "items": evaluated,
            "scheduled_items": [
                {"piece_code": e["piece_code"], "weight_kg": e["weight_kg"],
                 "truck_code": e["assigned_truck_code"]}
                for e in scheduled
            ],
            "unscheduled_items": [
                {
                    "piece_code": e["piece_code"],
                    "piece_name": e["piece_name"],
                    "weight_kg": e["weight_kg"],
                    "reason_code": e["reason_code"],
                    "reason": e["reason"],
                    "capacity_detail": e.get("capacity_detail", []),
                }
                for e in unscheduled
            ],
            "ineligible_items": [
                {
                    "piece_code": e["piece_code"],
                    "weight_kg": e["weight_kg"],
                    "current_status": e["current_status"],
                    "reason_code": e["reason_code"],
                    "reason": e["reason"],
                }
                for e in ineligible
            ],
            "dock_instructions": [
                "装车口使用 POST /api/dispatch-orders/{dispatch_no}/trucks/{truck_code}/confirm "
                "（或 POST /api/dispatch-confirm 带 dispatch_no+truck_code）对整车确认。",
                "同单同车重复确认返回首次原结果；车或任一件已被别的单确认时，本车整车退回（409）。",
                "同单其他无冲突车次可分别确认，互不影响。",
            ],
            "rules": [
                "每场至多登记 3 辆车，载重上限为固定正整数千克。",
                "每张排车单至多 16 个件号，重量为实称正整数千克。",
                "只把已报拆完（done）且未装车的件分给尚未确认的车。",
                "优化目标为载重内带走最多件（精确求解，≤16 件），其余件逐条说明原因。",
                "装车口凭排车单号+车号整车确认；跨单冲突整车退回，同单他车仍可确认，重报幂等。",
            ],
        }

        cur = conn.execute(
            """
            INSERT INTO dispatch_orders(
                dispatch_no, warehouse, dispatcher, note, status,
                candidate_count, eligible_count, scheduled_count,
                snapshot_revision, plan_json, created_at)
            VALUES (?, ?, ?, ?, 'planned', ?, ?, ?, ?, ?, ?)
            """,
            (
                dispatch_no, payload.warehouse, payload.dispatcher, payload.note,
                len(items_in), len(eligible), len(scheduled),
                base_revision, json.dumps(plan, ensure_ascii=False), now,
            ),
        )
        dispatch_id = int(cur.lastrowid)

        # 车次行（仅实际分到件的车）。
        truck_id_by_code = {t["code"]: t["id"] for t in all_truck_rows}
        dt_id_by_code: dict[str, int] = {}
        for m in truck_manifests:
            tcur = conn.execute(
                """
                INSERT INTO dispatch_trucks(
                    dispatch_id, truck_id, truck_code, capacity_kg,
                    item_count, total_weight_kg, status)
                VALUES (?, ?, ?, ?, ?, ?, 'planned')
                """,
                (dispatch_id, truck_id_by_code[m["truck_code"]], m["truck_code"],
                 m["capacity_kg"], m["item_count"], m["total_weight_kg"]),
            )
            dt_id_by_code[m["truck_code"]] = int(tcur.lastrowid)

        # 逐件行。
        for e in evaluated:
            dt_id = dt_id_by_code.get(e["assigned_truck_code"]) if e["assigned_truck_code"] else None
            conn.execute(
                """
                INSERT INTO dispatch_items(
                    dispatch_id, dispatch_truck_id, piece_id, piece_code, piece_name,
                    weight_kg, outcome, reason_code, reason, assigned_truck_id, loaded)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0)
                """,
                (
                    dispatch_id, dt_id, e["piece_id"], e["piece_code"], e["piece_name"],
                    e["weight_kg"], e["outcome"], e["reason_code"], e["reason"],
                    truck_id_by_code.get(e["assigned_truck_code"]) if e["assigned_truck_code"] else None,
                ),
            )

        _record_event(
            conn, "DISPATCH_CREATED", "dispatch_order", dispatch_no,
            order_no=dispatch_no,
            detail={
                "warehouse": payload.warehouse,
                "dispatcher": payload.dispatcher,
                "candidate_count": len(items_in),
                "eligible_count": len(eligible),
                "scheduled_count": len(scheduled),
                "unscheduled_count": len(unscheduled),
                "ineligible_count": len(ineligible),
                "trucks": [m["truck_code"] for m in truck_manifests],
                "optimal_piece_count": solution["best_count"],
            },
        )
        _bump_revision(conn)
        row = _load_plan(conn, dispatch_no)
        return dispatch_dict(conn, row)


def list_dispatches(db: Database, status: str | None = None) -> dict[str, Any]:
    with db.read_snapshot() as conn:
        sql = "SELECT * FROM dispatch_orders"
        args: list[Any] = []
        if status:
            # 状态以车次实时汇总为准；这里先按持久化状态粗滤。
            sql += " WHERE status = ?"
            args.append(status)
        sql += " ORDER BY id DESC"
        rows = conn.execute(sql, args).fetchall()
        items = []
        for r in rows:
            d = dispatch_dict(conn, r)
            items.append({
                "dispatch_no": d["dispatch_no"],
                "created_at": d["created_at"],
                "warehouse": d["warehouse"],
                "dispatcher": d["dispatcher"],
                "status": d["status"],
                "candidate_count": d["candidate_count"],
                "eligible_count": d["eligible_count"],
                "scheduled_count": d["scheduled_count"],
                "truck_count": len(d["trucks"]),
                "confirmed_truck_count": sum(1 for t in d["trucks"] if t["status"] == TRUCK_CONFIRMED),
                "snapshot_revision": d["snapshot_revision"],
            })
        return {"dispatch_orders": items, "count": len(items)}


def get_dispatch(db: Database, dispatch_no: str) -> dict[str, Any]:
    with db.read_snapshot() as conn:
        row = _load_plan(conn, dispatch_no)
        return dispatch_dict(conn, row)


# ---------------------------------------------------------------------------
# 装车口：凭排车单号 + 车号整车确认（幂等 / 跨单冲突整车退回）
# ---------------------------------------------------------------------------

def confirm_truck(
    db: Database,
    dispatch_no: str,
    truck_code: str,
    worker: str = "",
    note: str = "",
) -> dict[str, Any]:
    dispatch_no = (dispatch_no or "").strip()
    truck_code = (truck_code or "").strip()
    worker = (worker or "").strip()
    note = (note or "").strip()

    with db.write_tx() as conn:
        drow = _load_plan(conn, dispatch_no)
        trow = conn.execute("SELECT * FROM trucks WHERE code=?", (truck_code,)).fetchone()
        if trow is None:
            raise APIError(404, "TRUCK_NOT_FOUND", f"车辆不存在：{truck_code}")
        dt = conn.execute(
            "SELECT * FROM dispatch_trucks WHERE dispatch_id=? AND truck_id=?",
            (drow["id"], trow["id"]),
        ).fetchone()
        if dt is None:
            codes = [
                r["truck_code"]
                for r in conn.execute(
                    "SELECT truck_code FROM dispatch_trucks WHERE dispatch_id=? ORDER BY id",
                    (drow["id"],),
                ).fetchall()
            ]
            raise APIError(
                404,
                "DISPATCH_TRUCK_NOT_ON_ORDER",
                f"排车单 {dispatch_no} 上没有车 {truck_code} 的车次；"
                f"本单可确认车号：{', '.join(codes) or '（无）'}",
                {"dispatch_no": dispatch_no, "truck_code": truck_code,
                 "available_truck_codes": codes},
            )

        # 1) 同单同车重报：取首次原结果（幂等）。
        if dt["status"] == TRUCK_CONFIRMED:
            try:
                original = json.loads(dt["confirm_result_json"] or "{}")
            except json.JSONDecodeError:  # pragma: no cover
                original = {}
            replay = dict(original)
            replay["idempotent_replay"] = True
            replay["replay_note"] = "同单同车重复确认，返回首次整车确认的原结果"
            _record_event(
                conn, "DISPATCH_CONFIRM_REPLAY", "dispatch_truck", truck_code,
                order_no=dispatch_no,
                detail={"truck_code": truck_code, "worker": worker,
                        "first_confirmed_at": dt["confirmed_at"]},
            )
            return replay

        # 2) 按最新已入账状态做跨单冲突核对（车 + 本车任一件）。
        conflicts: list[dict[str, Any]] = []
        other_truck = _confirmed_truck_elsewhere(conn, trow["id"], drow["id"])
        if other_truck is not None:
            conflicts.append({
                "type": "truck",
                "code": truck_code,
                "message": (
                    f"车 {truck_code} 已由排车单 {other_truck['dispatch_no']} "
                    f"于 {other_truck['confirmed_at']} 整车确认"
                ),
                "other_dispatch_no": other_truck["dispatch_no"],
                "other_confirmed_at": other_truck["confirmed_at"],
            })

        item_rows = conn.execute(
            "SELECT * FROM dispatch_items WHERE dispatch_truck_id=? AND outcome='scheduled' "
            "ORDER BY id",
            (dt["id"],),
        ).fetchall()
        affected_pieces: list[str] = []
        for di in item_rows:
            if di["piece_id"] is None:
                continue
            other_piece = _piece_loaded_elsewhere(conn, di["piece_id"], drow["id"])
            if other_piece is not None:
                conflicts.append({
                    "type": "piece",
                    "code": di["piece_code"],
                    "message": (
                        f"件 {di['piece_code']}（实称 {di['weight_kg']}kg）已由排车单 "
                        f"{other_piece['dispatch_no']} 的车 {other_piece['truck_code']} "
                        f"于 {other_piece['confirmed_at']} 确认装车"
                    ),
                    "other_dispatch_no": other_piece["dispatch_no"],
                    "other_truck_code": other_piece["truck_code"],
                    "other_confirmed_at": other_piece["confirmed_at"],
                })
                affected_pieces.append(di["piece_code"])

        if conflicts:
            # 抛错 → write_tx 回滚：本车确认整笔撤销（“整车退回”），不写 loaded/confirmed。
            raise APIError(
                409,
                "DISPATCH_CONFIRM_CONFLICT",
                f"排车单 {dispatch_no} 车 {truck_code} 整车确认被退回："
                f"{len(conflicts)} 处冲突（车或件已由别的单确认），本车整批 {dt['item_count']} 件"
                "不予装车；原单上其他无冲突车次仍可分别确认，同单同车重报将取原结果",
                {
                    "dispatch_no": dispatch_no,
                    "truck_code": truck_code,
                    "rollback_scope": "whole_truck",
                    "conflicts": conflicts,
                    "conflicting_piece_codes": affected_pieces,
                    "truck_item_codes": [r["piece_code"] for r in item_rows],
                    "next_steps": [
                        "核对冲突排车单/车次后在装车口处理",
                        "对本单其他车号照常调用确认接口",
                        "对本单本车的重复请求在冲突解除前仍返回同一冲突",
                    ],
                },
            )

        # 3) 无冲突：整车确认落账（车次 + 逐件 loaded + 单状态 + 审计 + revision）。
        now = _now_iso()
        loaded_items = [
            {"piece_code": r["piece_code"], "piece_name": r["piece_name"],
             "weight_kg": int(r["weight_kg"])}
            for r in item_rows
        ]
        result: dict[str, Any] = {
            "ok": True,
            "idempotent_replay": False,
            "dispatch_no": dispatch_no,
            "truck_code": truck_code,
            "truck_id": trow["id"],
            "status": TRUCK_CONFIRMED,
            "status_label": "已整车确认装车",
            "confirmed_at": now,
            "confirm_worker": worker,
            "note": note,
            "capacity_kg": int(dt["capacity_kg"]),
            "item_count": int(dt["item_count"]),
            "total_weight_kg": int(dt["total_weight_kg"]),
            "remaining_kg": int(dt["capacity_kg"]) - int(dt["total_weight_kg"]),
            "loaded_items": loaded_items,
            "loaded_piece_codes": [x["piece_code"] for x in loaded_items],
            "message": (
                f"排车单 {dispatch_no} 车 {truck_code} 已整车确认："
                f"{len(loaded_items)} 件、共 {int(dt['total_weight_kg'])}kg"
            ),
        }
        conn.execute(
            """
            UPDATE dispatch_trucks
               SET status='confirmed', confirmed_at=?, confirm_worker=?,
                   confirm_result_json=?
             WHERE id=?
            """,
            (now, worker, json.dumps(result, ensure_ascii=False), dt["id"]),
        )
        conn.execute(
            "UPDATE dispatch_items SET loaded=1, confirmed_at=? WHERE dispatch_truck_id=?",
            (now, dt["id"]),
        )

        total_dt = conn.execute(
            "SELECT COUNT(*) AS c FROM dispatch_trucks WHERE dispatch_id=?", (drow["id"],)
        ).fetchone()["c"]
        confirmed_dt = conn.execute(
            "SELECT COUNT(*) AS c FROM dispatch_trucks WHERE dispatch_id=? AND status='confirmed'",
            (drow["id"],),
        ).fetchone()["c"]
        new_status = DISPATCH_CONFIRMED if confirmed_dt == total_dt else DISPATCH_PARTIAL
        conn.execute("UPDATE dispatch_orders SET status=? WHERE id=?", (new_status, drow["id"]))

        _record_event(
            conn, "DISPATCH_TRUCK_CONFIRMED", "dispatch_truck", truck_code,
            order_no=dispatch_no,
            detail={
                "dispatch_no": dispatch_no,
                "truck_code": truck_code,
                "worker": worker,
                "note": note,
                "item_count": len(loaded_items),
                "total_weight_kg": int(dt["total_weight_kg"]),
                "piece_codes": [x["piece_code"] for x in loaded_items],
                "dispatch_status": new_status,
            },
        )
        _bump_revision(conn)
        return result


def confirm_from_body(db: Database, body: DispatchConfirmIn) -> dict[str, Any]:
    return confirm_truck(
        db, body.dispatch_no, body.truck_code, worker=body.worker, note=body.note
    )
