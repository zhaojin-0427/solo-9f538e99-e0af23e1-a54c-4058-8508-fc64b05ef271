"""HTTP 请求/响应模型。字段命名以英文 snake_case 为主，同时兼容常见别名。"""
from __future__ import annotations

from typing import Any

from pydantic import BaseModel, ConfigDict, Field, model_validator


class StandIn(BaseModel):
    model_config = ConfigDict(extra="ignore")

    code: str = Field(min_length=1, max_length=64, description="支架编号，全场唯一，如 S-A")
    name: str = Field(default="", max_length=128)
    note: str = Field(default="", max_length=512)


class SupportRef(BaseModel):
    """承托支架引用；既可以是字符串编号，也可以是对象。"""

    model_config = ConfigDict(extra="ignore")

    code: str | None = None
    stand_code: str | None = None
    name: str | None = None

    @model_validator(mode="before")
    @classmethod
    def _coerce(cls, data: Any) -> Any:
        if isinstance(data, str):
            return {"code": data}
        return data

    def ref_code(self) -> str | None:
        return (self.code or self.stand_code or "").strip() or None


class PieceIn(BaseModel):
    model_config = ConfigDict(extra="ignore")

    code: str = Field(min_length=1, max_length=64, description="展品件编号，全场唯一，如 P-01")
    name: str = Field(default="", max_length=128)
    floor: bool = Field(default=False, description="是否落地件；落地件承托支架列表可留空")
    # 主字段：支架编号列表
    stand_codes: list[str] = Field(default_factory=list)
    # 兼容写法：supports: ["S-A", {code: "S-B", name: "..."}]
    supports: list[SupportRef] = Field(default_factory=list)

    def all_stand_codes(self) -> list[str]:
        codes: list[str] = []
        for raw in self.stand_codes:
            code = (raw or "").strip()
            if code:
                codes.append(code)
        for ref in self.supports:
            code = ref.ref_code()
            if code:
                codes.append(code)
        # 去重并保持登记顺序
        seen: set[str] = set()
        ordered: list[str] = []
        for code in codes:
            if code not in seen:
                seen.add(code)
                ordered.append(code)
        return ordered


class ClaimIn(BaseModel):
    """领单（= 为某件开立并领取一张撤展工单）。"""

    model_config = ConfigDict(extra="ignore")

    piece_code: str | None = Field(default=None, max_length=64)
    piece_id: int | None = None
    # 可选：本单绑定/先行拆除的支架，必须是该件已登记的独立承托支架之一。
    stand_code: str | None = Field(default=None, max_length=64)
    stand_id: int | None = None
    worker: str = Field(default="", max_length=64, description="领单工人/班组（可选）")
    note: str = Field(default="", max_length=512)

    @model_validator(mode="before")
    @classmethod
    def _accept_common_aliases(cls, data: Any) -> Any:
        """兼容 item/exhibit/support/bracket 等常见命名。"""
        if not isinstance(data, dict):
            return data
        d = dict(data)
        if not d.get("piece_code"):
            for key in ("item_code", "exhibit_code", "piece_no", "item"):
                if d.get(key):
                    d["piece_code"] = d[key]
                    break
        if d.get("piece_id") is None:
            for key in ("item_id", "exhibit_id"):
                if d.get(key) is not None:
                    d["piece_id"] = d[key]
                    break
        if not d.get("stand_code"):
            for key in ("support_code", "bracket_code", "stand_no", "support"):
                if d.get(key):
                    d["stand_code"] = d[key]
                    break
        if d.get("stand_id") is None:
            for key in ("support_id", "bracket_id"):
                if d.get(key) is not None:
                    d["stand_id"] = d[key]
                    break
        if not d.get("worker"):
            for key in ("worker_name", "assignee", "claimant", "operator"):
                if d.get(key):
                    d["worker"] = d[key]
                    break
        return d


class WorkerNoteIn(BaseModel):
    """路径类回报的通用 body：工人与备注（单号来自路径）。"""

    model_config = ConfigDict(extra="ignore")

    worker: str = Field(default="", max_length=64)
    note: str = Field(default="", max_length=512)


class OrderReportIn(WorkerNoteIn):
    """按 body 单号回报。"""

    order_no: str = Field(min_length=1, max_length=64)


class CancelIn(BaseModel):
    model_config = ConfigDict(extra="ignore")

    worker: str = Field(default="", max_length=64)
    reason: str = Field(default="", max_length=512)
    # 撤单的前提是“确认该件仍在原位”；调用撤单接口即视为完成该确认。
    confirm_in_place: bool = True


class OrderCancelIn(CancelIn):
    """按 body 中的单号撤单。"""

    order_no: str = Field(min_length=1, max_length=64)


class ResetIn(BaseModel):
    model_config = ConfigDict(extra="ignore")

    confirm: bool = False
    reseed: bool = True


# ---------------------------------------------------------------------------
# 排车调度（去同一库房）
# ---------------------------------------------------------------------------

MAX_TRUCKS_PER_SCENE = 3
MAX_ITEMS_PER_DISPATCH = 16
MAX_WEIGHT_KG = 10_000_000  # 单件实称重量上限（千克），仅作防呆


class TruckIn(BaseModel):
    """登记一辆车及其固定载重上限。每场至多 3 辆。"""

    model_config = ConfigDict(extra="ignore")

    code: str = Field(min_length=1, max_length=64,
                      description="车号，本场唯一，如 T-01、京A12345；装车口凭排车单号+车号确认")
    capacity_kg: int = Field(ge=1, le=MAX_WEIGHT_KG,
                             description="固定载重上限，正整数千克（登记后不随单改变）")
    name: str = Field(default="", max_length=128, description="车辆名称/车型（可选）")
    note: str = Field(default="", max_length=512)

    @model_validator(mode="before")
    @classmethod
    def _accept_aliases(cls, data: Any) -> Any:
        if not isinstance(data, dict):
            return data
        d = dict(data)
        if not d.get("code") and d.get("truck_code"):
            d["code"] = d["truck_code"]
        if d.get("capacity_kg") is None:
            for key in ("capacity", "max_weight_kg", "load_capacity_kg", "payload_kg", "载重上限"):
                if d.get(key) is not None:
                    d["capacity_kg"] = d[key]
                    break
        return d


class DispatchItemIn(BaseModel):
    """排车候选件：件号 + 实称重量（正整数千克）。"""

    model_config = ConfigDict(extra="ignore")

    piece_code: str = Field(min_length=1, max_length=64, description="展品件编号，须与台账一致")
    weight_kg: int = Field(ge=1, le=MAX_WEIGHT_KG, description="实称重量，正整数千克")

    @model_validator(mode="before")
    @classmethod
    def _accept_aliases(cls, data: Any) -> Any:
        if isinstance(data, str):
            return {"piece_code": data}
        if not isinstance(data, dict):
            return data
        d = dict(data)
        if not d.get("piece_code"):
            for key in ("item_code", "exhibit_code", "piece_no", "item", "件号"):
                if d.get(key):
                    d["piece_code"] = d[key]
                    break
        if d.get("weight_kg") is None:
            for key in ("weight", "actual_weight_kg", "weighed_weight_kg",
                        "mass_kg", "actual_weight", "重量", "实称重量"):
                if d.get(key) is not None:
                    d["weight_kg"] = d[key]
                    break
        return d


class DispatchCreateIn(BaseModel):
    """一次排车：至多 16 个件号+实称重量；可指定本次使用的车（默认本场全部尚未确认的车）。"""

    model_config = ConfigDict(extra="ignore")

    warehouse: str = Field(default="", max_length=128, description="目标库房（本批展品去同一库房）")
    dispatcher: str = Field(default="", max_length=64, description="调度员（可选）")
    note: str = Field(default="", max_length=512)
    truck_codes: list[str] = Field(
        default_factory=list,
        description="本次排车使用的车号子集（≤3）；留空则使用本场所有尚未整车确认的登记车辆",
    )
    items: list[DispatchItemIn] = Field(
        min_length=1, max_length=MAX_ITEMS_PER_DISPATCH,
        description="候选件清单，1–16 行，每行件号 + 正整数千克实称重量",
    )

    @model_validator(mode="before")
    @classmethod
    def _accept_aliases(cls, data: Any) -> Any:
        if not isinstance(data, dict):
            return data
        d = dict(data)
        if not d.get("truck_codes"):
            raw_trucks = d.get("trucks") or d.get("vehicle_codes") or d.get("car_codes") or d.get("车辆")
            if isinstance(raw_trucks, list):
                codes: list[str] = []
                for t in raw_trucks:
                    if isinstance(t, str):
                        codes.append(t)
                    elif isinstance(t, dict):
                        code = t.get("code") or t.get("truck_code") or t.get("车号")
                        if code:
                            codes.append(str(code))
                d["truck_codes"] = codes
        if not d.get("items"):
            for key in ("pieces", "entries", "cargo", "candidates", "件号", "展品"):
                if d.get(key):
                    d["items"] = d[key]
                    break
        if not d.get("dispatcher"):
            for key in ("dispatcher_name", "operator", "scheduler", "调度员"):
                if d.get(key):
                    d["dispatcher"] = d[key]
                    break
        if not d.get("warehouse"):
            for key in ("warehouse_code", "destination", "target_warehouse", "库房"):
                if d.get(key):
                    d["warehouse"] = d[key]
                    break
        return d

    @model_validator(mode="after")
    def _normalize(self) -> "DispatchCreateIn":
        self.warehouse = self.warehouse.strip()
        self.dispatcher = self.dispatcher.strip()
        self.note = self.note.strip()
        seen: set[str] = set()
        normalized: list[str] = []
        for code in self.truck_codes:
            c = (code or "").strip()
            if c and c not in seen:
                seen.add(c)
                normalized.append(c)
        self.truck_codes = normalized
        return self


class TruckConfirmNoteIn(BaseModel):
    """路径式整车确认的可选 body（车号来自路径）。"""

    model_config = ConfigDict(extra="ignore")

    worker: str = Field(default="", max_length=64, description="装车口确认人（可选）")
    note: str = Field(default="", max_length=512)


class DispatchTruckConfirmIn(TruckConfirmNoteIn):
    """排车单路径下的整车确认 body：车号在 body，排车单号在路径。"""

    truck_code: str = Field(min_length=1, max_length=64, description="车号（须是本排车单上的车次）")

    @model_validator(mode="before")
    @classmethod
    def _accept_aliases(cls, data: Any) -> Any:
        if not isinstance(data, dict):
            return data
        d = dict(data)
        if not d.get("truck_code"):
            for key in ("truck_no", "vehicle_code", "car_code", "车号"):
                if d.get(key):
                    d["truck_code"] = d[key]
                    break
        return d


class DispatchConfirmIn(TruckConfirmNoteIn):
    """body 式整车确认：凭排车单号 + 车号。"""

    dispatch_no: str = Field(min_length=1, max_length=64)
    truck_code: str = Field(min_length=1, max_length=64)

    @model_validator(mode="before")
    @classmethod
    def _accept_aliases(cls, data: Any) -> Any:
        if not isinstance(data, dict):
            return data
        d = dict(data)
        if not d.get("dispatch_no"):
            for key in ("plan_no", "dispatch_id", "排车单号", "单号"):
                if d.get(key):
                    d["dispatch_no"] = d[key]
                    break
        if not d.get("truck_code"):
            for key in ("truck_no", "vehicle_code", "car_code", "车号"):
                if d.get(key):
                    d["truck_code"] = d[key]
                    break
        return d

