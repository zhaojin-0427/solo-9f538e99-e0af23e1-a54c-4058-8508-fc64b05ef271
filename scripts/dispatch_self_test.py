#!/usr/bin/env python3
"""排车调度专项交付自测（真实 HTTP，仅用 Python 标准库）。

覆盖任务新增能力的完整链路：
  C1. 车辆登记规则：每场至多 3 辆（种子已带 T-01..T-03）、车号唯一、载重正整数；
  C2. 排车请求边界：1–16 件、重量正整数、单内件号去重；
  C3. 同一份已入账状态下的准入过滤 + 精确优化（自建件先走“登记→领单→报拆完”
      既有流程），断言最优件数、车次装载、未排上原因与不符准入原因；
  C4. 装车口整车确认：路径接口 / body 接口 / 中文路径；同单同车重报取原结果；
      跨单“车冲突 + 件冲突”返回 409 DISPATCH_CONFIRM_CONFLICT 且整车退回；
      原单上无冲突的车仍可分别确认；失败车次重报仍得到同一冲突裁决。

为保证可反复执行且受“每场至多 3 辆车”约束，脚本开始时调用
POST /api/admin/reset {"confirm": true} 清空并重建演示种子（3 车 + 9 件已拆完
候选件 + 支架/件基线场景），随后全部业务数据用随机 tag 自建。

用法：
    python3 scripts/dispatch_self_test.py [BASE_URL]
默认 http://127.0.0.1:8000；报告写入 test-results/dispatch_self_test_report.json。
退出码 0 = 全部检查通过。
"""
from __future__ import annotations

import json
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import itertools
import uuid
from pathlib import Path

BASE = sys.argv[1].rstrip("/") if len(sys.argv) > 1 else "http://127.0.0.1:8000"
REPORT_PATH = Path(__file__).resolve().parent.parent / "test-results" / "dispatch_self_test_report.json"

checks: list[dict] = []
log_lines: list[str] = []


def log(msg: str) -> None:
    line = f"[{time.strftime('%H:%M:%S')}] {msg}"
    print(line, flush=True)
    log_lines.append(line)


def check(name: str, ok: bool, detail: str = "") -> bool:
    checks.append({"name": name, "ok": bool(ok), "detail": detail})
    print(f"  {'PASS' if ok else 'FAIL'}  {name}" + (f"  -- {detail}" if detail and not ok else ""),
          flush=True)
    return bool(ok)


def request(method: str, path: str, body: dict | None = None, timeout: int = 30):
    url = f"{BASE}{path}"
    data = None
    headers = {"Accept": "application/json"}
    if body is not None:
        data = json.dumps(body, ensure_ascii=False).encode("utf-8")
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8")
            return resp.status, (json.loads(raw) if raw else None)
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8", "replace")
        try:
            payload = json.loads(raw)
        except json.JSONDecodeError:
            payload = {"raw": raw}
        return exc.code, payload
    except urllib.error.URLError as exc:
        raise RuntimeError(f"无法连接 {url}: {exc.reason}") from exc


def wait_for_server() -> None:
    for _ in range(60):
        try:
            status, _ = request("GET", "/healthz", timeout=5)
            if status == 200:
                log(f"服务已就绪：{BASE}")
                return
        except RuntimeError:
            pass
        time.sleep(1)
    raise SystemExit(f"服务在 60s 内未就绪：{BASE}")


def err_code(payload: dict | None) -> str | None:
    if isinstance(payload, dict) and isinstance(payload.get("error"), dict):
        return payload["error"].get("code")
    return None


def make_done_piece(tag: str, code: str, floor: bool = True) -> None:
    st, body = request("POST", "/api/pieces",
                       {"code": code, "name": f"排车自测件 {code}", "floor": floor})
    assert st == 201, f"登记 {code} 失败: {st} {body}"
    st, order = request("POST", "/api/orders", {"piece_code": code, "worker": f"拆完工-{tag}"})
    assert st == 201, f"领单 {code} 失败: {st} {order}"
    no = order["order_no"]
    st, done = request("POST", f"/api/orders/{no}/complete", {"worker": f"拆完工-{tag}"})
    assert st == 200 and done.get("status") == "completed", f"报拆完 {code} 失败: {st} {done}"


def main() -> int:
    wait_for_server()
    tag = uuid.uuid4().hex[:8]
    started = time.time()
    log(f"排车专项自测开始 tag={tag} target={BASE}")

    # 0) 重置为确定性演示场景（同时核对重置接口会清掉排车表并重建种子）
    st, reset = request("POST", "/api/admin/reset", {"confirm": True, "reseed": True})
    check("C.0 管理员重置+重建种子成功", st == 200 and reset.get("reset") is True,
          f"status={st} body={reset}")
    st, trucks_resp = request("GET", "/api/trucks")
    trucks = trucks_resp.get("trucks", []) if isinstance(trucks_resp, dict) else []
    check("C.0a 种子含恰好 3 辆车且载重固定",
          st == 200 and [t["code"] for t in trucks] == ["T-01", "T-02", "T-03"]
          and [t["capacity_kg"] for t in trucks] == [2000, 1200, 800],
          f"trucks={trucks_resp}")
    st, cand = request("GET", "/api/dispatch/candidates")
    check("C.0b 种子 9 件 D-01..D-09 处于已拆完未装车候选池",
          st == 200 and cand.get("count") == 9
          and {p["piece_code"] for p in cand.get("pieces", [])} == {f"D-0{i}" for i in range(1, 10)},
          f"candidates={cand.get('count') if isinstance(cand, dict) else cand}")

    # ===============================================================
    # C1 车辆登记规则
    # ===============================================================
    log("=" * 72)
    log("C1 车辆登记：每场至多 3 辆 / 车号唯一 / 载重正整数")
    log("=" * 72)
    st, body = request("POST", "/api/trucks",
                       {"code": f"CT4-{tag}", "capacity_kg": 1000, "name": "第4辆应被拒"})
    check("C1.1 已有 3 辆车时登记第 4 辆 → 409 TRUCK_LIMIT_REACHED",
          st == 409 and err_code(body) == "TRUCK_LIMIT_REACHED"
          and body["error"]["details"]["max_trucks_per_scene"] == 3,
          f"status={st} code={err_code(body)}")
    st, body = request("POST", "/api/trucks", {"code": "T-01", "capacity_kg": 999})
    check("C1.2 重复车号 → 409 TRUCK_EXISTS",
          st == 409 and err_code(body) == "TRUCK_EXISTS", f"status={st} code={err_code(body)}")
    for bad in (0, -1):
        st, body = request("POST", "/api/trucks", {"code": f"CBAD{bad}-{tag}", "capacity_kg": bad})
        check(f"C1.3 载重上限 {bad}kg（非正整数）→ 422", st == 422, f"status={st}")
    st, body = request("POST", "/api/trucks", {"code": f"CSTR-{tag}"})
    check("C1.4 缺少载重上限 → 422", st == 422, f"status={st}")

    # ===============================================================
    # C2 排车请求边界
    # ===============================================================
    log("=" * 72)
    log("C2 排车请求边界：≤16 件、正整数千克、单内不重复")
    log("=" * 72)
    st, body = request("POST", "/api/dispatch-orders",
                      {"items": [{"piece_code": f"X{i}", "weight_kg": 1} for i in range(17)]})
    check("C2.1 一次 17 件 → 422（上限 16）", st == 422, f"status={st}")
    st, body = request("POST", "/api/dispatch-orders", {"items": []})
    check("C2.2 空件清单 → 422", st == 422, f"status={st}")
    st, body = request("POST", "/api/dispatch-orders",
                       {"items": [{"piece_code": "D-01", "weight_kg": 0}]})
    check("C2.3 重量 0kg → 422", st == 422, f"status={st}")
    st, body = request("POST", "/api/dispatch-orders",
                       {"items": [{"piece_code": "D-01", "weight_kg": 10},
                                  {"piece_code": "D-01", "weight_kg": 20}]})
    check("C2.4 同单件号重复 → 400 DUPLICATE_PIECE_IN_DISPATCH",
          st == 400 and err_code(body) == "DUPLICATE_PIECE_IN_DISPATCH",
          f"status={st} code={err_code(body)}")
    st, body = request("POST", "/api/dispatch-orders",
                       {"truck_codes": ["NO-TRUCK"],
                        "items": [{"piece_code": "D-01", "weight_kg": 10}]})
    check("C2.5 指定未登记车号 → 404 TRUCK_NOT_FOUND",
          st == 404 and err_code(body) == "TRUCK_NOT_FOUND", f"status={st} code={err_code(body)}")

    # ===============================================================
    # C3 准入过滤 + 精确优化 + 原因说明（用内置暴力枚举做预言机）
    # ===============================================================
    cap_map = {t["code"]: int(t["capacity_kg"]) for t in trucks}
    c3_trucks = ["T-01", "T-02"]
    log("=" * 72)
    log(f"C3 算单：只排已拆完未装件；车容量 { {c: cap_map[c] for c in c3_trucks} }；"
        "4 个准入件（1500/1300/900/800kg）+ 3 个不符件")
    log("=" * 72)
    w1, w2, w3, w4 = f"DCW1-{tag}", f"DCW2-{tag}", f"DCW3-{tag}", f"DCW4-{tag}"
    w_weights = {w1: 1500, w2: 1300, w3: 900, w4: 800}
    n_piece, a_piece = f"DCN-{tag}", f"DCA-{tag}"
    for code in (w1, w2, w3, w4, n_piece, a_piece):
        request("POST", "/api/pieces", {"code": code, "name": f"C3件 {code}", "floor": True})
    for code in (w1, w2, w3, w4):
        st, order = request("POST", "/api/orders", {"piece_code": code})
        assert st == 201, order
        st, done = request("POST", f"/api/orders/{order['order_no']}/complete", {})
        assert st == 200, done
    # n_piece 保持原位；a_piece 领单后保持在办
    st, claim_a = request("POST", "/api/orders", {"piece_code": a_piece, "worker": "C3在办"})
    assert st == 201, claim_a

    items_c3 = [
        {"piece_code": w1, "weight_kg": w_weights[w1]},
        {"piece_code": w2, "weight_kg": w_weights[w2]},
        {"piece_code": w3, "weight_kg": w_weights[w3]},
        {"piece_code": w4, "weight_kg": w_weights[w4]},
        {"piece_code": n_piece, "weight_kg": 100},      # 原位未拆完
        {"piece_code": a_piece, "weight_kg": 100},       # 在办未报拆完
        {"piece_code": f"GHOST-{tag}", "weight_kg": 100},  # 台账无此件
    ]
    st, plan_c3 = request("POST", "/api/dispatch-orders", {
        "warehouse": "库房A", "dispatcher": f"调度-{tag}",
        "truck_codes": c3_trucks, "items": items_c3,
    })
    check("C3.1 排车单创建成功 201 且返回单号 DP-*",
          st == 201 and isinstance(plan_c3, dict)
          and str(plan_c3.get("dispatch_no", "")).startswith("DP-"),
          f"status={st} body={json.dumps(plan_c3, ensure_ascii=False)[:400]}")
    no_c3 = plan_c3.get("dispatch_no") if isinstance(plan_c3, dict) else None
    opt = plan_c3.get("optimization", {}) if isinstance(plan_c3, dict) else {}

    # 客户端暴力枚举预言机：4 件 × 3 选择（不装/T-01/T-02），求最大件数
    eligible_codes = [w1, w2, w3, w4]
    eligible_w = [w_weights[c] for c in eligible_codes]
    brute_best = 0
    for choice in itertools.product(range(3), repeat=len(eligible_codes)):
        loads = [0, 0]
        cnt = 0
        for i, c in enumerate(choice):
            if c == 0:  # 不装
                continue
            loads[c - 1] += eligible_w[i]
            cnt += 1
        if loads[0] <= cap_map["T-01"] and loads[1] <= cap_map["T-02"]:
            brute_best = max(brute_best, cnt)

    check("C3.2 计数自洽且服务端最优件数与暴力枚举一致（候选7/准入4/不符3）",
          opt.get("candidate_count") == 7 and opt.get("eligible_count") == 4
          and opt.get("ineligible_count") == 3
          and opt.get("optimal_piece_count") == brute_best
          and opt.get("scheduled_count") == brute_best
          and opt.get("unscheduled_count") == 4 - brute_best
          and brute_best < 4,  # 本权重集总重 4500 > 两车总容量 3200，必然有未排件
          f"opt={opt} brute_best={brute_best}")
    trucks_c3 = {t["truck_code"]: t for t in plan_c3.get("trucks", [])}
    check("C3.3 车次只涉及指定车且每车装载不超过固定载重",
          set(trucks_c3) <= set(c3_trucks)
          and all(t["total_weight_kg"] <= t["capacity_kg"] for t in trucks_c3.values())
          and all(t["capacity_kg"] == cap_map[t["truck_code"]] for t in trucks_c3.values()),
          f"trucks={json.dumps(plan_c3.get('trucks'), ensure_ascii=False)[:500]}")
    # 每件最多出现在一个车次，且车次件集合与 scheduled_items 一致
    manifest_codes = [i["piece_code"] for t in plan_c3.get("trucks", []) for i in t["items"]]
    scheduled_codes = {s["piece_code"] for s in plan_c3.get("scheduled_items", [])}
    check("C3.4 排入件不重不漏，且与 scheduled_items/最优件数一致",
          len(manifest_codes) == len(set(manifest_codes)) == brute_best
          and set(manifest_codes) == scheduled_codes
          and all(s["truck_code"] in trucks_c3 for s in plan_c3.get("scheduled_items", [])),
          f"manifest={manifest_codes} scheduled={scheduled_codes}")
    # 未排原因正确性：每个未排件确实大于最终方案中每辆车的剩余容量
    residual = {code: cap_map[code] for code in c3_trucks}
    for t in plan_c3.get("trucks", []):
        residual[t["truck_code"]] = t["remaining_kg"]
    unsched = {u["piece_code"]: u for u in plan_c3.get("unscheduled_items", [])}
    reason_ok = True
    reason_detail = []
    for code, u in unsched.items():
        w = w_weights[code]
        fits_residual = [c for c in c3_trucks if w <= residual[c]]
        ok = (u.get("reason_code") == "NO_CAPACITY_IN_OPTIMAL_PLAN"
              and f"{w}kg" in u.get("reason", "")
              and len(u.get("capacity_detail", [])) == 2
              and not fits_residual)
        reason_ok = reason_ok and ok
        reason_detail.append((code, w, residual, ok))
    check("C3.5 每个未排准入件都给出逐车剩余容量/缺口，且在最终方案剩余容量下确装不下",
          len(unsched) == 4 - brute_best and reason_ok,
          f"unsched={reason_detail} report={json.dumps(plan_c3.get('unscheduled_items'), ensure_ascii=False)[:500]}")
    inelig = {i["piece_code"]: i for i in plan_c3.get("ineligible_items", [])}
    check("C3.6 原位件判 NOT_DISMANTLED、在办件判 NOT_DISMANTLED、幽灵件判 PIECE_NOT_REGISTERED",
          inelig.get(n_piece, {}).get("reason_code") == "NOT_DISMANTLED"
          and inelig.get(a_piece, {}).get("reason_code") == "NOT_DISMANTLED"
          and inelig.get(f"GHOST-{tag}", {}).get("reason_code") == "PIECE_NOT_REGISTERED",
          f"inelig={json.dumps(plan_c3.get('ineligible_items'), ensure_ascii=False)[:500]}")
    check("C3.7 排车单带快照 revision 与中文规则/装车指引",
          isinstance(plan_c3.get("snapshot", {}).get("revision"), int)
          and plan_c3.get("dock_instructions") and plan_c3.get("rules"),
          "缺少 snapshot/dock_instructions/rules")

    # ===============================================================
    # C4 整车确认：幂等 + 跨单冲突整车退回 + 同单他车独立确认
    # ===============================================================
    log("=" * 72)
    log("C4 装车口确认：幂等重报 / 车冲突 / 件冲突 / 同单他车分别确认 / 别名路径")
    log("=" * 72)
    # 自建 E 系列已拆完件，构造两张共享 T-01/T-02 的草稿单 PA/PB
    e1, e2, e3, e4, s1 = f"E1-{tag}", f"E2-{tag}", f"E3-{tag}", f"E4-{tag}", f"S1-{tag}"
    for code in (e1, e2, e3, e4, s1):
        make_done_piece(tag, code)

    st, pa = request("POST", "/api/dispatch-orders", {
        "dispatcher": f"调度-{tag}", "truck_codes": ["T-01", "T-02"],
        "items": [{"piece_code": e1, "weight_kg": 1500}, {"piece_code": e2, "weight_kg": 1100}],
    })
    check("C4.0 冲突场景单 PA 创建成功", st == 201, f"status={st} body={pa}")
    no_pa = pa.get("dispatch_no")
    pa_map = {t["truck_code"]: [i["piece_code"] for i in t["items"]] for t in pa.get("trucks", [])}
    check("C4.0a PA 分配 T-01:[E1=1500]、T-02:[E2=1100]",
          pa_map == {"T-01": [e1], "T-02": [e2]}, f"pa_map={pa_map}")

    st, pb = request("POST", "/api/dispatch-orders", {
        "truck_codes": ["T-01", "T-02"],
        "items": [{"piece_code": e3, "weight_kg": 1800}, {"piece_code": e4, "weight_kg": 1200}],
    })
    check("C4.0b 冲突场景单 PB（草稿，先于任何确认）创建成功", st == 201, f"status={st} body={pb}")
    no_pb = pb.get("dispatch_no")
    pb_map = {t["truck_code"]: [i["piece_code"] for i in t["items"]] for t in pb.get("trucks", [])}
    check("C4.0c PB 分配 T-01:[E3=1800]、T-02:[E4=1200]",
          pb_map == {"T-01": [e3], "T-02": [e4]}, f"pb_map={pb_map}")

    # PA/T-01 用 body 别名接口首次确认（同时覆盖 /api/dispatch-confirm）
    st, conf_pa1 = request("POST", "/api/dispatch-confirm",
                           {"dispatch_no": no_pa, "truck_code": "T-01", "worker": "装车口-甲"})
    check("C4.1 body 接口确认 PA/T-01 → 200 confirmed，装载 E1/1500kg",
          st == 200 and conf_pa1.get("status") == "confirmed"
          and conf_pa1.get("idempotent_replay") is False
          and conf_pa1.get("loaded_piece_codes") == [e1]
          and conf_pa1.get("total_weight_kg") == 1500,
          f"status={st} body={conf_pa1}")
    first_confirmed_at = conf_pa1.get("confirmed_at")

    # 同单同车重报 → 原结果
    st, replay = request("POST", f"/api/dispatch-orders/{no_pa}/trucks/T-01/confirm",
                         {"worker": "网络重试"})
    check("C4.2 同单同车重报 → 200 且返回首次原结果（幂等）",
          st == 200 and replay.get("idempotent_replay") is True
          and replay.get("confirmed_at") == first_confirmed_at
          and replay.get("loaded_piece_codes") == [e1],
          f"status={st} body={replay}")

    # PB/T-01 撞已确认的 T-01 → 409 车冲突，整车退回
    st, conflict = request("POST", f"/api/dispatch-orders/{no_pb}/trucks/T-01/confirm", {})
    details = conflict.get("error", {}).get("details", {}) if isinstance(conflict, dict) else {}
    conflict_types = [c.get("type") for c in details.get("conflicts", [])]
    check("C4.3 PB/T-01 确认 → 409 DISPATCH_CONFIRM_CONFLICT（车 T-01 已由 PA 确认）",
          st == 409 and err_code(conflict) == "DISPATCH_CONFIRM_CONFLICT"
          and details.get("rollback_scope") == "whole_truck"
          and "truck" in conflict_types
          and any(c.get("other_dispatch_no") == no_pa for c in details.get("conflicts", [])),
          f"status={st} body={json.dumps(conflict, ensure_ascii=False)[:600]}")

    # 回滚核对：PB 详情中 T-01 仍 planned、E3 未 loaded
    st, pb_detail = request("GET", f"/api/dispatch-orders/{no_pb}")
    pb_t01 = next((t for t in pb_detail.get("trucks", []) if t["truck_code"] == "T-01"), None)
    check("C4.4 冲突整车退回：PB/T-01 仍 planned、E3 未装车",
          pb_t01 is not None and pb_t01.get("status") == "planned"
          and pb_t01.get("confirmed_at") is None
          and all(it.get("loaded") is False for it in pb_t01.get("items", [])),
          f"pb_t01={pb_t01}")

    # 原单 PB 上未受影响的 T-02 仍可分别确认成功（E4）
    st, conf_pb2 = request("POST", f"/api/dispatch-orders/{no_pb}/trucks/T-02/confirm",
                           {"worker": "装车口-乙"})
    check("C4.5 同单未受影响的 PB/T-02 独立确认 → 200（E4/1200kg）",
          st == 200 and conf_pb2.get("status") == "confirmed"
          and conf_pb2.get("loaded_piece_codes") == [e4],
          f"status={st} body={conf_pb2}")

    # PA/T-02 此时撞已被 PB 确认的 T-02 → 同样整车退回
    st, conflict2 = request("POST", f"/api/dispatch-orders/{no_pa}/trucks/T-02/confirm", {})
    check("C4.6 PA/T-02 与已确认的 PB/T-02 撞车 → 409 整车退回",
          st == 409 and err_code(conflict2) == "DISPATCH_CONFIRM_CONFLICT"
          and any(c.get("type") == "truck" and c.get("other_dispatch_no") == no_pb
                  for c in conflict2.get("error", {}).get("details", {}).get("conflicts", [])),
          f"status={st} code={err_code(conflict2)}")

    # 失败车次重报：状态未变，仍得到同一冲突裁决（不会误判幂等成功）
    st, conflict_again = request("POST", f"/api/dispatch-orders/{no_pb}/trucks/T-01/confirm", {})
    check("C4.7 冲突退回的车次重报仍返回 409 冲突（无假成功）",
          st == 409 and err_code(conflict_again) == "DISPATCH_CONFIRM_CONFLICT",
          f"status={st} code={err_code(conflict_again)}")

    # 件级冲突 + 中文路径：两张草稿单 PD1/PD2 都用 T-03 装同一件 S1
    st, pd1 = request("POST", "/api/dispatch-orders",
                      {"truck_codes": ["T-03"], "items": [{"piece_code": s1, "weight_kg": 100}]})
    st2, pd2 = request("POST", "/api/dispatch-orders",
                       {"truck_codes": ["T-03"], "items": [{"piece_code": s1, "weight_kg": 100}]})
    check("C4.8 同一件 S1 可进入两张草稿单（确认前不互锁）",
          st == 201 and st2 == 201, f"pd1={st} pd2={st2}")
    no_pd1, no_pd2 = pd1["dispatch_no"], pd2["dispatch_no"]
    st, conf_pd1 = request("POST", "/" + urllib.parse.quote("api/装车确认"),
                           {"dispatch_no": no_pd1, "truck_code": "T-03", "worker": "中文装车口"})
    check("C4.9 中文路径 /api/装车确认 确认 PD1/T-03 → 200",
          st == 200 and conf_pd1.get("loaded_piece_codes") == [s1], f"status={st} body={conf_pd1}")
    st, conf_pd2 = request("POST", "/api/dispatch-orders/{}/trucks/T-03/confirm".format(no_pd2), {})
    ctypes = [c.get("type") for c in conf_pd2.get("error", {}).get("details", {}).get("conflicts", [])]
    check("C4.10 PD2/T-03 确认 → 409，冲突同时点名车 T-03 与件 S1（别的单 PD1）",
          st == 409 and err_code(conf_pd2) == "DISPATCH_CONFIRM_CONFLICT"
          and "truck" in ctypes and "piece" in ctypes
          and any(c.get("code") == s1 and c.get("other_dispatch_no") == no_pd1
                  for c in conf_pd2["error"]["details"]["conflicts"]),
          f"status={st} body={json.dumps(conf_pd2, ensure_ascii=False)[:600]}")

    # ===============================================================
    # C5 落账与查询核对
    # ===============================================================
    log("=" * 72)
    log("C5 排车单查询、候选池与审计落账核对")
    log("=" * 72)
    st, lst = request("GET", "/api/dispatch-orders")
    nos = {d["dispatch_no"] for d in lst.get("dispatch_orders", [])}
    check("C5.1 排车单列表包含本次 C3/PA/PB/PD1/PD2 全部单号",
          st == 200 and {no_c3, no_pa, no_pb, no_pd1, no_pd2} <= nos, f"nos={sorted(nos)}")
    st, detail_pa = request("GET", f"/api/dispatch-orders/{no_pa}")
    check("C5.2 PA 详情状态为 partially_confirmed（T-01 已确认、T-02 被退回）",
          st == 200 and detail_pa.get("status") == "partially_confirmed"
          and {t["truck_code"]: t["status"] for t in detail_pa.get("trucks", [])}
          == {"T-01": "confirmed", "T-02": "planned"},
          f"detail={json.dumps(detail_pa.get('trucks'), ensure_ascii=False)[:400]}")
    st, cand_after = request("GET", "/api/dispatch/candidates")
    cand_codes = {p["piece_code"] for p in cand_after.get("pieces", [])}
    check("C5.3 已确认装车的 E1/E4/S1 不在候选池；被退回件 E2/E3 与 C3 仅草稿的 w1..w4 仍在候选池",
          {e1, e4, s1}.isdisjoint(cand_codes)
          and {e2, e3, w1, w2, w3, w4} <= cand_codes,
          f"candidate_count={cand_after.get('count')}")
    st, audit = request("GET", "/api/audit?limit=200")
    actions = {e.get("action") for e in audit.get("events", [])}
    check("C5.4 审计流包含 TRUCK_REGISTERED / DISPATCH_CREATED / "
          "DISPATCH_TRUCK_CONFIRMED / DISPATCH_CONFIRM_REPLAY",
          {"TRUCK_REGISTERED", "DISPATCH_CREATED", "DISPATCH_TRUCK_CONFIRMED",
           "DISPATCH_CONFIRM_REPLAY"} <= actions,
          f"actions={sorted(actions)}")
    st, docs = request("GET", "/openapi.json")
    paths = set(docs.get("paths", {}).keys())
    check("C5.5 OpenAPI 暴露排车端点（含路径确认与中文路径）",
          {"/api/trucks", "/api/dispatch-orders",
           "/api/dispatch-orders/{dispatch_no}/trucks/{truck_code}/confirm",
           "/api/dispatch-confirm", "/api/装车确认"} <= paths,
          f"missing={ {'/api/trucks','/api/dispatch-orders','/api/dispatch-confirm','/api/装车确认'} - paths }")

    # ===============================================================
    # 汇总
    # ===============================================================
    elapsed = time.time() - started
    passed = sum(1 for c in checks if c["ok"])
    total = len(checks)
    summary = {
        "suite": "dispatch_self_test",
        "base_url": BASE,
        "tag": tag,
        "elapsed_seconds": round(elapsed, 2),
        "passed": passed,
        "total": total,
        "all_passed": passed == total,
        "checks": checks,
        "log": log_lines,
        "finished_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
    }
    REPORT_PATH.parent.mkdir(parents=True, exist_ok=True)
    REPORT_PATH.write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
    log("=" * 72)
    log(f"排车自测结果：{passed}/{total} 通过，耗时 {elapsed:.1f}s；报告：{REPORT_PATH}")
    log("=" * 72)
    return 0 if passed == total else 1


if __name__ == "__main__":
    raise SystemExit(main())
