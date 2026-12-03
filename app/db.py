"""SQLite 持久层：单场撤展记录的全部表结构与事务入口。

并发策略：
- 每个请求/每次服务调用使用独立连接（FastAPI 同步端点跑在线程池里）；
- 写事务一律 `BEGIN IMMEDIATE`，在入账瞬间取得写锁并按最新已提交状态核对；
- `orders` 上对 `status='active'` 的件建立部分唯一索引，作为
  “同一件不能有两张在办单”的数据库级兜底；
- 清单读模型使用单个 `BEGIN` 只读快照事务，保证一份清单只对应同一份已入账状态。
"""
from __future__ import annotations

import sqlite3
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator

SCHEMA_SQL = """
PRAGMA foreign_keys = ON;

CREATE TABLE IF NOT EXISTS stands (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    code       TEXT NOT NULL UNIQUE,
    name       TEXT NOT NULL DEFAULT '',
    note       TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS pieces (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    code        TEXT NOT NULL UNIQUE,
    name        TEXT NOT NULL DEFAULT '',
    floor       INTEGER NOT NULL DEFAULT 0,              -- 落地件：承托列表允许为空
    status      TEXT NOT NULL DEFAULT 'in_place',       -- in_place 原位 | active 在办 | done 已拆完
    registered_at TEXT NOT NULL DEFAULT (datetime('now')),
    updated_at  TEXT NOT NULL DEFAULT (datetime('now'))
);

-- 按件登记：一行表示“某副支架能够独立承托该件”（任一关系单独成立）。
CREATE TABLE IF NOT EXISTS piece_stands (
    piece_id INTEGER NOT NULL REFERENCES pieces(id) ON DELETE CASCADE,
    stand_id INTEGER NOT NULL REFERENCES stands(id)   ON DELETE CASCADE,
    PRIMARY KEY (piece_id, stand_id)
) WITHOUT ROWID;

CREATE TABLE IF NOT EXISTS orders (
    id                   INTEGER PRIMARY KEY AUTOINCREMENT,
    order_no             TEXT NOT NULL UNIQUE,         -- 工人凭此当前单号报完工/撤单
    piece_id             INTEGER NOT NULL REFERENCES pieces(id),
    stand_id             INTEGER REFERENCES stands(id), -- 领单时绑定的支架（可空）
    worker               TEXT NOT NULL DEFAULT '',
    status               TEXT NOT NULL DEFAULT 'active', -- active 在办 | completed 已拆完 | cancelled 已撤单
    claim_note           TEXT NOT NULL DEFAULT '',
    confirmed_in_place   INTEGER NOT NULL DEFAULT 0,     -- 撤单时确认该件仍在原位
    cancel_reason        TEXT NOT NULL DEFAULT '',
    created_at           TEXT NOT NULL DEFAULT (datetime('now')),
    claimed_at           TEXT NOT NULL DEFAULT (datetime('now')),
    closed_at            TEXT
);

-- 同一件至多一张在办单（并发领单的硬约束）。
CREATE UNIQUE INDEX IF NOT EXISTS ux_orders_active_piece
    ON orders(piece_id) WHERE status = 'active';
CREATE INDEX IF NOT EXISTS ix_orders_status ON orders(status);
CREATE INDEX IF NOT EXISTS ix_orders_piece ON orders(piece_id);
CREATE INDEX IF NOT EXISTS ix_orders_stand_active
    ON orders(stand_id) WHERE status = 'active';

-- 单场撤展审计记录（登记/领单/报完/撤单/退回/重置）。
CREATE TABLE IF NOT EXISTS audit_events (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    action      TEXT NOT NULL,
    entity_type TEXT NOT NULL DEFAULT '',
    entity_code TEXT NOT NULL DEFAULT '',
    order_no    TEXT NOT NULL DEFAULT '',
    detail      TEXT NOT NULL DEFAULT '{}',
    created_at  TEXT NOT NULL DEFAULT (datetime('now'))
);
CREATE INDEX IF NOT EXISTS ix_audit_action ON audit_events(action);

-- ------------------------------------------------------------------
-- 排车调度（去同一库房）：每场至多登记 3 辆车，载重上限固定（正整数千克）。
-- ------------------------------------------------------------------

CREATE TABLE IF NOT EXISTS trucks (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    code        TEXT NOT NULL UNIQUE,              -- 车号（装车口凭“排车单号 + 车号”确认）
    name        TEXT NOT NULL DEFAULT '',
    capacity_kg INTEGER NOT NULL CHECK (capacity_kg > 0),  -- 固定载重上限
    note        TEXT NOT NULL DEFAULT '',
    created_at  TEXT NOT NULL DEFAULT (datetime('now'))
);

-- 排车单：一次排车一张；一次请求至多 16 个候选件（件号 + 实称重量）。
CREATE TABLE IF NOT EXISTS dispatch_orders (
    id                INTEGER PRIMARY KEY AUTOINCREMENT,
    dispatch_no       TEXT NOT NULL UNIQUE,        -- DP-YYYYMMDD-####
    warehouse         TEXT NOT NULL DEFAULT '',     -- 目标库房（本批去同一库房）
    dispatcher        TEXT NOT NULL DEFAULT '',
    note              TEXT NOT NULL DEFAULT '',
    status            TEXT NOT NULL DEFAULT 'planned',
                      -- planned 待装车确认 | partially_confirmed 部分车已确认 | confirmed 全车已确认
    candidate_count   INTEGER NOT NULL DEFAULT 0,
    eligible_count    INTEGER NOT NULL DEFAULT 0,
    scheduled_count   INTEGER NOT NULL DEFAULT 0,
    snapshot_revision INTEGER NOT NULL DEFAULT 0,  -- 算单依据的台账 revision（同一份已入账状态）
    plan_json         TEXT NOT NULL DEFAULT '{}',  -- 完整排车单（车次装载 + 未排上原因）
    created_at        TEXT NOT NULL DEFAULT (datetime('now'))
);

-- 排车单上的车次：一张排车单 × 一辆车一行；整车确认以行为单位、事务独立。
CREATE TABLE IF NOT EXISTS dispatch_trucks (
    id                   INTEGER PRIMARY KEY AUTOINCREMENT,
    dispatch_id          INTEGER NOT NULL REFERENCES dispatch_orders(id) ON DELETE CASCADE,
    truck_id             INTEGER NOT NULL REFERENCES trucks(id),
    truck_code           TEXT NOT NULL,             -- 冗余车号，冲突报文直接可读
    capacity_kg          INTEGER NOT NULL,          -- 开单时固定载重快照
    item_count           INTEGER NOT NULL DEFAULT 0,
    total_weight_kg      INTEGER NOT NULL DEFAULT 0,
    status               TEXT NOT NULL DEFAULT 'planned',  -- planned | confirmed
    confirmed_at         TEXT,
    confirm_worker       TEXT NOT NULL DEFAULT '',
    confirm_result_json  TEXT NOT NULL DEFAULT '{}',       -- 首次整车确认的原结果（重报取原结果）
    UNIQUE (dispatch_id, truck_id)
);
CREATE INDEX IF NOT EXISTS ix_dispatch_trucks_truck ON dispatch_trucks(truck_id);
CREATE INDEX IF NOT EXISTS ix_dispatch_trucks_status ON dispatch_trucks(status);

-- 排车单内逐件行：候选件、实称重量、优化结果与未排上原因；确认后 assigned 行 loaded=1。
CREATE TABLE IF NOT EXISTS dispatch_items (
    id                INTEGER PRIMARY KEY AUTOINCREMENT,
    dispatch_id       INTEGER NOT NULL REFERENCES dispatch_orders(id) ON DELETE CASCADE,
    dispatch_truck_id INTEGER REFERENCES dispatch_trucks(id) ON DELETE SET NULL,
    piece_id          INTEGER REFERENCES pieces(id),  -- 件号在台账不存在时为空（仍在单内说明）
    piece_code        TEXT NOT NULL,
    piece_name        TEXT NOT NULL DEFAULT '',
    weight_kg         INTEGER NOT NULL CHECK (weight_kg > 0),  -- 实称重量（正整数千克）
    outcome           TEXT NOT NULL DEFAULT 'unscheduled',
                      -- scheduled 已排入某车 | unscheduled 准入但载重内放不下 | ineligible 不符准入
    reason_code       TEXT NOT NULL DEFAULT '',
    reason            TEXT NOT NULL DEFAULT '',
    assigned_truck_id INTEGER REFERENCES trucks(id),
    loaded            INTEGER NOT NULL DEFAULT 0,    -- 该车次整车确认后置 1（件已装车）
    confirmed_at      TEXT,
    UNIQUE (dispatch_id, piece_code)
);
CREATE INDEX IF NOT EXISTS ix_dispatch_items_piece ON dispatch_items(piece_id);
CREATE INDEX IF NOT EXISTS ix_dispatch_items_loaded ON dispatch_items(loaded);
CREATE INDEX IF NOT EXISTS ix_dispatch_items_dispatch ON dispatch_items(dispatch_id);

-- 计数器：单号序列与台账版本号（清单 snapshot.revision）。
CREATE TABLE IF NOT EXISTS counters (
    key   TEXT PRIMARY KEY,
    value INTEGER NOT NULL DEFAULT 0
);
"""


class Database:
    def __init__(self, path: str | Path) -> None:
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._init_schema()

    def connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(
            str(self.path),
            timeout=20.0,
            isolation_level=None,  # 自动提交模式，事务由我们显式 BEGIN/COMMIT 控制
            check_same_thread=False,
        )
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON")
        conn.execute("PRAGMA busy_timeout = 20000")
        return conn

    def _init_schema(self) -> None:
        conn = self.connect()
        try:
            # WAL 是数据库文件级持久属性；并发读写更稳，写锁仍由 IMMEDIATE 串行化。
            conn.execute("PRAGMA journal_mode = WAL")
            conn.executescript(SCHEMA_SQL)
            conn.execute(
                "INSERT INTO counters(key, value) VALUES ('revision', 0) "
                "ON CONFLICT(key) DO NOTHING"
            )
            conn.execute(
                "INSERT INTO counters(key, value) VALUES ('order_seq', 0) "
                "ON CONFLICT(key) DO NOTHING"
            )
            conn.execute(
                "INSERT INTO counters(key, value) VALUES ('dispatch_seq', 0) "
                "ON CONFLICT(key) DO NOTHING"
            )
        finally:
            conn.close()

    @contextmanager
    def write_tx(self) -> Iterator[sqlite3.Connection]:
        """写事务：BEGIN IMMEDIATE 串行化入账，异常一律回滚。"""
        conn = self.connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            yield conn
            conn.execute("COMMIT")
        except Exception:
            try:
                conn.execute("ROLLBACK")
            except sqlite3.Error:
                pass
            raise
        finally:
            conn.close()

    @contextmanager
    def read_snapshot(self) -> Iterator[sqlite3.Connection]:
        """只读快照事务：同一事务内的所有 SELECT 共享同一份已入账快照。"""
        conn = self.connect()
        try:
            conn.execute("BEGIN")
            yield conn
            conn.execute("COMMIT")
        except Exception:
            try:
                conn.execute("ROLLBACK")
            except sqlite3.Error:
                pass
            raise
        finally:
            conn.close()

    def reset_all(self) -> None:
        """清空单场全部记录（演示/自测重置用）。"""
        with self.write_tx() as conn:
            # 先删排车子表（外键指向排车单/车/件），再删主表与既有台账。
            for table in (
                "audit_events",
                "dispatch_items",
                "dispatch_trucks",
                "dispatch_orders",
                "trucks",
                "orders",
                "piece_stands",
                "pieces",
                "stands",
                "counters",
            ):
                conn.execute(f"DELETE FROM {table}")
            conn.execute("DELETE FROM sqlite_sequence")
            conn.execute(
                "INSERT INTO counters(key, value) VALUES ('revision', 0) "
                "ON CONFLICT(key) DO UPDATE SET value = 0"
            )
            conn.execute(
                "INSERT INTO counters(key, value) VALUES ('order_seq', 0) "
                "ON CONFLICT(key) DO UPDATE SET value = 0"
            )
            conn.execute(
                "INSERT INTO counters(key, value) VALUES ('dispatch_seq', 0) "
                "ON CONFLICT(key) DO UPDATE SET value = 0"
            )
