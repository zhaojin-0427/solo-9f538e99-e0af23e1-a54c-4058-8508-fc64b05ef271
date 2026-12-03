"""单场演示场景种子（幂等）。

特意构造了关键教学案例：
- P-02 青瓷莲瓶只由 S-A 独立承托 → 清单会把 S-A 标为“危险支架”；
- P-01 青铜鼎由 S-A、S-B 两副支架各自独立承托（冗余）；
- P-04 铸铜落地雕塑是落地件，承托列表为空也可领单。

排车调度演示（2026-12 新增）：
- 预置本场 3 辆车 T-01/T-02/T-03 及固定载重上限；
- 预置 D-01..D-09 共 9 件**已通过工单流程报拆完**（pieces.status='done'，
  各带一张 completed 工单与审计）的展品，供 /docs 直接走“排车 → 整车确认”；
  实称重量由排车请求填写（见 README 的 curl 流程），种子不写重量。
"""
from __future__ import annotations

from .db import Database
from .services import _record_event, _bump_revision, _next_order_no

DEMO_STANDS: list[tuple[str, str, str]] = [
    ("S-A", "主承托架 A", "展厅中央，承重主架"),
    ("S-B", "辅承托架 B", "与 S-A 互为独立冗余"),
    ("S-C", "独立支架 C", "东侧展区"),
    ("S-D", "壁挂/托架 D", "北侧展区"),
]

# code, name, floor, [stand codes]
DEMO_PIECES: list[tuple[str, str, bool, list[str]]] = [
    ("P-01", "青铜鼎", False, ["S-A", "S-B"]),
    ("P-02", "青瓷莲瓶", False, ["S-A"]),
    ("P-03", "石雕坐佛", False, ["S-C", "S-D"]),
    ("P-04", "铸铜落地雕塑", True, []),
    ("P-05", "漆木盘", False, ["S-B", "S-C"]),
]

# 排车演示车辆：code, name, 固定载重上限(kg), note
DEMO_TRUCKS: list[tuple[str, str, int, str]] = [
    ("T-01", "一号主力车", 2000, "去同一库房 A 的主力车，载重上限固定 2000kg"),
    ("T-02", "二号中车", 1200, "去同一库房 A 的中车，载重上限固定 1200kg"),
    ("T-03", "三号小车", 800, "去同一库房 A 的小车，载重上限固定 800kg"),
]

# 排车演示候选件：code, name（均预置为“已报拆完”，重量在排车请求中实称填写）
DEMO_DISPATCH_PIECES: list[tuple[str, str]] = [
    ("D-01", "青铜大鼎耳"),
    ("D-02", "青瓷莲瓶（拆件）"),
    ("D-03", "石雕佛头"),
    ("D-04", "铸铜落地座"),
    ("D-05", "漆木盘（包装件）"),
    ("D-06", "织锦卷轴"),
    ("D-07", "铜鹤灯"),
    ("D-08", "樟木箱"),
    ("D-09", "铜镜架"),
]


def seed_demo(db: Database) -> dict[str, int]:
    inserted_stands = 0
    inserted_pieces = 0
    links = 0
    inserted_trucks = 0
    inserted_dispatch_pieces = 0
    with db.write_tx() as conn:
        stand_ids: dict[str, int] = {}
        for code, name, note in DEMO_STANDS:
            row = conn.execute("SELECT id FROM stands WHERE code=?", (code,)).fetchone()
            if row is None:
                cur = conn.execute(
                    "INSERT INTO stands(code, name, note) VALUES (?, ?, ?)",
                    (code, name, note),
                )
                stand_ids[code] = int(cur.lastrowid)
                inserted_stands += 1
                _record_event(conn, "STAND_REGISTERED", "stand", code,
                               detail={"name": name, "note": note, "seed": True})
            else:
                stand_ids[code] = int(row["id"])

        for code, name, floor, stand_codes in DEMO_PIECES:
            row = conn.execute("SELECT id FROM pieces WHERE code=?", (code,)).fetchone()
            if row is None:
                cur = conn.execute(
                    "INSERT INTO pieces(code, name, floor, status) VALUES (?, ?, ?, 'in_place')",
                    (code, name, 1 if floor else 0),
                )
                piece_id = int(cur.lastrowid)
                inserted_pieces += 1
                _record_event(
                    conn,
                    "PIECE_REGISTERED",
                    "piece",
                    code,
                    detail={"name": name, "floor": floor, "stand_codes": stand_codes, "seed": True},
                )
            else:
                piece_id = int(row["id"])
            for stand_code in stand_codes:
                cur = conn.execute(
                    "INSERT OR IGNORE INTO piece_stands(piece_id, stand_id) VALUES (?, ?)",
                    (piece_id, stand_ids[stand_code]),
                )
                links += cur.rowcount or 0

        if inserted_stands or inserted_pieces:
            _record_event(
                conn,
                "SCENE_SEEDED",
                "scene",
                "DEMO-EXHIBITION-01",
                detail={
                    "stands": len(DEMO_STANDS),
                    "pieces": len(DEMO_PIECES),
                    "note": "单场撤展演示场景已登记",
                },
            )
            _bump_revision(conn)

        # ---- 排车调度演示：3 辆车（固定载重上限） ----
        truck_ids: dict[str, int] = {}
        for code, name, capacity, note in DEMO_TRUCKS:
            row = conn.execute("SELECT id FROM trucks WHERE code=?", (code,)).fetchone()
            if row is None:
                cur = conn.execute(
                    "INSERT INTO trucks(code, name, capacity_kg, note) VALUES (?, ?, ?, ?)",
                    (code, name, capacity, note),
                )
                truck_ids[code] = int(cur.lastrowid)
                inserted_trucks += 1
                _record_event(
                    conn, "TRUCK_REGISTERED", "truck", code,
                    detail={"name": name, "capacity_kg": capacity, "note": note, "seed": True},
                )
            else:
                truck_ids[code] = int(row["id"])

        # ---- 排车调度演示：9 件已报拆完的候选件（各补一张 completed 工单） ----
        for code, name in DEMO_DISPATCH_PIECES:
            row = conn.execute("SELECT id, status FROM pieces WHERE code=?", (code,)).fetchone()
            if row is None:
                cur = conn.execute(
                    "INSERT INTO pieces(code, name, floor, status) VALUES (?, ?, 0, 'done')",
                    (code, name),
                )
                piece_id = int(cur.lastrowid)
                inserted_dispatch_pieces += 1
                order_no = _next_order_no(conn)
                conn.execute(
                    """
                    INSERT INTO orders(
                        order_no, piece_id, stand_id, worker, status,
                        claim_note, confirmed_in_place, cancel_reason, closed_at)
                    VALUES (?, ?, NULL, '演示种子', 'completed',
                            '种子场景：排车演示候选件，已报拆完', 0,
                            'reported_complete worker=演示种子（种子预置）', datetime('now'))
                    """,
                    (order_no, piece_id),
                )
                _record_event(
                    conn, "PIECE_REGISTERED", "piece", code,
                    detail={"name": name, "floor": False, "seed": True,
                            "dispatch_demo": True, "initial_status": "done"},
                )
                _record_event(
                    conn, "ORDER_CLAIMED", "order", order_no, order_no=order_no,
                    detail={"piece_code": code, "seed": True, "worker": "演示种子"},
                )
                _record_event(
                    conn, "ORDER_COMPLETED", "order", order_no, order_no=order_no,
                    detail={"piece_code": code, "seed": True, "worker": "演示种子"},
                )

        if inserted_trucks or inserted_dispatch_pieces:
            _record_event(
                conn,
                "DISPATCH_SCENE_SEEDED",
                "scene",
                "DEMO-DISPATCH-WAREHOUSE-A",
                detail={
                    "trucks": [t[0] for t in DEMO_TRUCKS],
                    "truck_capacities_kg": {t[0]: t[2] for t in DEMO_TRUCKS},
                    "dispatch_pieces": [p[0] for p in DEMO_DISPATCH_PIECES],
                    "note": "排车调度演示场景：3 车 + 9 件已拆完候选件",
                },
            )
            _bump_revision(conn)

    return {
        "stands_inserted": inserted_stands,
        "pieces_inserted": inserted_pieces,
        "relations_ensured": links,
        "trucks_inserted": inserted_trucks,
        "dispatch_pieces_inserted": inserted_dispatch_pieces,
    }
