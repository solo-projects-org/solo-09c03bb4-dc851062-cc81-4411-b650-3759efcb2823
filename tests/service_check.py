#!/usr/bin/env python3
"""服务层自测（不依赖 HTTP / FastAPI，仅标准库 + app 包）。

覆盖：
  1. 求解器演绎规则与无解判定；
  2. 无解提交整笔退回，已生效报告/判定不变；
  3. 保存失败（judgments 插入被触发器中止）时事务回滚，旧数据沿用；
  4. 确定性并发交错：A 在锁外重算期间，B 的别轮换报先提交生效，
     查询取最近版本；A 重试后基于最新报告发布一致判定。

运行：python3 tests/service_check.py
"""

from __future__ import annotations

import sqlite3
import sys
import tempfile
import threading
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from app import db as dbmod  # noqa: E402
from app import service, solver  # noqa: E402

PASS = 0
FAIL = 0


def check(name: str, cond: bool, extra: str = "") -> None:
    global PASS, FAIL
    if cond:
        PASS += 1
        print(f"  [PASS] {name}")
    else:
        FAIL += 1
        print(f"  [FAIL] {name} {extra}")


def fresh_db() -> Path:
    tmp = Path(tempfile.mkdtemp(prefix="meter-service-test-"))
    path = tmp / "test.db"
    service.init_db(path)
    return path


def status_map(view: dict) -> dict[str, str]:
    return {item["meter_id"]: item["status"] for item in view["judgments"]}


# --------------------------------------------------------------------------- #
# 1. 求解器规则
# --------------------------------------------------------------------------- #


def test_solver_rules() -> None:
    print("\n[1] 求解器演绎规则")
    meters = ["M1", "M2", "M3"]

    r = solver.solve(
        meters,
        [{"round_no": 1, "connected_meter_ids": ["M1", "M2"], "non_response_count": 1}],
    )
    # 约束只覆盖 M1/M2（恰 1 台未应答，2 种选择），未接入的 M3 自由（2 种）-> 4 个情形
    check("一轮 [M1,M2] 计数1：可行且共 4 个情形",
          r.feasible and r.solution_count == 4, f"count={r.solution_count}")
    check("M1/M2 状态随情形变化 -> 待单测",
          {v.meter_id: v.status for v in r.verdicts}["M1"] == solver.PENDING_SINGLE_TEST)
    check("未接入的 M3 -> 待单测",
          {v.meter_id: v.status for v in r.verdicts}["M3"] == solver.PENDING_SINGLE_TEST)

    r2 = solver.solve(
        meters,
        [
            {"round_no": 1, "connected_meter_ids": ["M1", "M2", "M3"], "non_response_count": 1},
            {"round_no": 2, "connected_meter_ids": ["M1"], "non_response_count": 0},
        ],
    )
    sm = {v.meter_id: v.status for v in r2.verdicts}
    check("R2=[M1]k0 确认 M1 应答", sm["M1"] == solver.RESPONDED, str(sm))
    check("R1 反推坏表在 M2/M3 之间 -> 均待单测",
          sm["M2"] == solver.PENDING_SINGLE_TEST and sm["M3"] == solver.PENDING_SINGLE_TEST,
          str(sm))

    r3 = solver.solve(
        meters,
        [
            {"round_no": 1, "connected_meter_ids": ["M1", "M2", "M3"], "non_response_count": 1},
            {"round_no": 2, "connected_meter_ids": ["M1"], "non_response_count": 0},
            {"round_no": 3, "connected_meter_ids": ["M2"], "non_response_count": 1},
        ],
    )
    sm3 = {v.meter_id: v.status for v in r3.verdicts}
    check("补 R3=[M2]k1 后全部落定",
          sm3 == {"M1": solver.RESPONDED, "M2": solver.NON_RESPONDED, "M3": solver.RESPONDED},
          str(sm3))

    bad = solver.solve(
        meters,
        [
            {"round_no": 1, "connected_meter_ids": ["M1"], "non_response_count": 1},
            {"round_no": 2, "connected_meter_ids": ["M1"], "non_response_count": 0},
        ],
    )
    check("同一表既要求未应答又要求应答 -> 无解",
          (not bad.feasible) and bad.solution_count == 0)


# --------------------------------------------------------------------------- #
# 2. 无解提交退回
# --------------------------------------------------------------------------- #


def test_infeasible_rollback() -> None:
    print("\n[2] 无解提交整笔退回（服务层）")
    path = fresh_db()
    batch = service.create_batch("无解退回批", ["M1", "M2", "M3", "M4", "M5"], db_path=str(path))
    bid = batch["id"]

    r1 = service.submit_round(
        bid, round_no=1, connected_meter_ids=["M1", "M2", "M3"],
        non_response_count=1, db_path=str(path),
    )
    check("R1 补报生效，版本 v2", r1["judgment_version"] == 2)

    r2 = service.submit_round(
        bid, round_no=2, connected_meter_ids=["M1"],
        non_response_count=0, db_path=str(path),
    )
    check("R2 补报生效，版本 v3，M1 应答",
          r2["judgment_version"] == 3 and status_map(r2)["M1"] == "responded")

    before = service.get_judgments(bid, db_path=str(path))
    rounds_before = service.list_rounds(bid, db_path=str(path))

    raised = False
    try:
        service.submit_round(
            bid, round_no=3, connected_meter_ids=["M1", "M2"],
            non_response_count=2, note="矛盾", db_path=str(path),
        )
    except service.InfeasibleSubmission as exc:
        raised = True
        check("抛出 InfeasibleSubmission 且错误码 NO_SOLUTION",
              exc.detail.get("code") == "NO_SOLUTION", str(exc.detail))
    check("矛盾提交被拒绝", raised)

    after = service.get_judgments(bid, db_path=str(path))
    rounds_after = service.list_rounds(bid, db_path=str(path))
    check("判定版本仍为 v3", after["version"] == 3 and before["version"] == 3)
    check("判定内容原样沿用", status_map(after) == status_map(before))
    check("轮次仍为 [1,2]，第 3 轮未写入",
          [r["round_no"] for r in rounds_after] == [1, 2])
    check("已生效轮次内容不变", rounds_after == rounds_before)

    conn = dbmod.connect(path)
    hist = conn.execute("SELECT COUNT(*) AS n FROM round_report_history").fetchone()["n"]
    conn.close()
    check("历史表只有两笔成功提交", hist == 2, f"history={hist}")


# --------------------------------------------------------------------------- #
# 3. 保存失败退回
# --------------------------------------------------------------------------- #


def test_save_failure_rollback() -> None:
    print("\n[3] 保存失败时事务回滚，沿用已生效数据")
    path = fresh_db()
    batch = service.create_batch("保存失败批", ["A", "B"], db_path=str(path))
    bid = batch["id"]
    service.submit_round(
        bid, round_no=1, connected_meter_ids=["A"],
        non_response_count=0, db_path=str(path),
    )

    # 用触发器让 judgments 的插入必然失败，模拟“保存失败”
    conn = dbmod.connect(path)
    conn.execute(
        """
        CREATE TRIGGER fail_judgment_insert
        BEFORE INSERT ON judgments
        BEGIN
            SELECT RAISE(ABORT, 'simulated save failure');
        END;
        """
    )
    conn.close()

    before = service.get_judgments(bid, db_path=str(path))
    raised = None
    try:
        service.submit_round(
            bid, round_no=2, connected_meter_ids=["B"],
            non_response_count=1, db_path=str(path),
        )
    except sqlite3.Error as exc:
        raised = exc
    check("保存失败以 sqlite3.Error 向上抛出",
          isinstance(raised, sqlite3.Error) and "simulated save failure" in str(raised),
          repr(raised))

    rounds = service.list_rounds(bid, db_path=str(path))
    check("失败笔次的报告已随事务回滚（只剩 R1）",
          [r["round_no"] for r in rounds] == [1], str([r["round_no"] for r in rounds]))

    after = service.get_judgments(bid, db_path=str(path))
    check("判定指针仍停在 v2", after["version"] == 2, f"version={after['version']}")
    check("旧判定仍可查询且内容不变", status_map(after) == status_map(before) == {
        "A": "responded", "B": "pending_single_test"
    }, str(status_map(after)))

    conn = dbmod.connect(path)
    hist_n = conn.execute("SELECT COUNT(*) AS n FROM round_report_history").fetchone()["n"]
    ver_n = conn.execute("SELECT COUNT(*) AS n FROM judgment_versions").fetchone()["n"]
    conn.close()
    check("历史/版本表没有失败提交的痕迹", hist_n == 1 and ver_n == 2,
          f"history={hist_n} versions={ver_n}")


# --------------------------------------------------------------------------- #
# 4. 确定性并发交错
# --------------------------------------------------------------------------- #


def test_concurrent_interleave() -> None:
    print("\n[4] 重算期间同批别轮先完成换报，查询取最近生效判定")
    path = fresh_db()
    meters = [f"C{i}" for i in range(1, 9)]
    batch = service.create_batch("并发交错批", meters, db_path=str(path))
    bid = batch["id"]

    real_solve = solver.solve
    gate = {"delayed": False}
    a_in_recompute = threading.Event()
    release_a = threading.Event()

    def slow_solve(meter_ids, rounds):  # noqa: ANN001
        rnos = [r.get("round_no") for r in rounds]
        if 1 in rnos and not gate["delayed"]:
            gate["delayed"] = True
            a_in_recompute.set()
            release_a.wait(timeout=15)  # 模拟 A 的重算耗时
        return real_solve(meter_ids, rounds)

    # service 通过模块属性 solver.solve 调用，打补丁即可插入重算窗口
    solver.solve = slow_solve  # type: ignore[assignment]

    outcome: dict[str, dict] = {}

    def thread_a() -> None:
        try:
            outcome["A"] = service.submit_round(
                bid, round_no=1, connected_meter_ids=["C1", "C2"],
                non_response_count=1, db_path=str(path),
            )
        except Exception as exc:  # noqa: BLE001
            outcome["A_error"] = repr(exc)

    def thread_b() -> None:
        try:
            outcome["B"] = service.submit_round(
                bid, round_no=2, connected_meter_ids=["C3", "C4"],
                non_response_count=1, db_path=str(path),
            )
        except Exception as exc:  # noqa: BLE001
            outcome["B_error"] = repr(exc)

    ta = threading.Thread(target=thread_a, name="A-round1")
    tb = threading.Thread(target=thread_b, name="B-round2")
    ta.start()

    check("A 已进入锁外重算", a_in_recompute.wait(5))
    tb.start()
    tb.join(timeout=30)
    check("B 在 A 重算期间先完成提交",
          not tb.is_alive() and "B" in outcome and "B_error" not in outcome,
          str(outcome))
    check("此时 A 仍在重算中、尚未发布", ta.is_alive())

    view_during = service.get_judgments(bid, db_path=str(path))
    check("重算期间查询直接取最近生效判定 v2（B 发布）",
          view_during["version"] == 2, f"version={view_during['version']}")
    check("v2 已包含 B 的约束结果（C3/C4 待单测）",
          status_map(view_during).get("C3") == "pending_single_test")

    release_a.set()
    ta.join(timeout=30)
    solver.solve = real_solve  # 还原

    check("A 重试后最终完成且无异常",
          not ta.is_alive() and "A" in outcome and "A_error" not in outcome, str(outcome))
    check("A 基于最新状态发布 v3",
          outcome.get("A", {}).get("judgment_version") == 3, str(outcome.get("A")))

    final_view = service.get_judgments(bid, db_path=str(path))
    final_rounds = service.list_rounds(bid, db_path=str(path))
    expected = real_solve(meters, final_rounds)
    check("最终判定与两轮报告的独立求解完全一致",
          status_map(final_view) == {v.meter_id: v.status for v in expected.verdicts},
          f"{status_map(final_view)} vs "
          f"{ {v.meter_id: v.status for v in expected.verdicts} }")
    check("两轮报告均已生效", sorted(r["round_no"] for r in final_rounds) == [1, 2])
    versions = service.list_judgment_versions(bid, db_path=str(path))
    check("版本链为 v1(建批)/v2(B)/v3(A)",
          [v["version"] for v in versions] == [1, 2, 3], str(versions))


# --------------------------------------------------------------------------- #
# 5. 重复约束去重与求解复用提速
# --------------------------------------------------------------------------- #


def test_dedup_fast_paths() -> None:
    print("\n[5] 重复约束去重与求解复用提速（补报/换报/删报）")
    path = fresh_db()
    meters = [f"D{i}" for i in range(1, 7)]
    batch = service.create_batch("提速批", meters, db_path=str(path))
    bid = batch["id"]
    base = solver.enumeration_count()  # 建批后的枚举计数基线

    r1 = service.submit_round(
        bid, round_no=1, connected_meter_ids=["D1", "D2", "D3"],
        non_response_count=1, db_path=str(path),
    )
    check("R1 新约束 -> enumerated", r1["solve_mode"] == "enumerated", r1["solve_mode"])
    check("R1 触发 1 次枚举", solver.enumeration_count() == base + 1,
          f"count={solver.enumeration_count() - base}")
    check("R1 约束数=1", r1["constraint_count"] == 1, str(r1["constraint_count"]))

    # 重复合测单：同轮次、同接入集合、同未应答台数
    r1dup = service.submit_round(
        bid, round_no=1, connected_meter_ids=["D3", "D1", "D2"],
        non_response_count=1, note="重复合测单", db_path=str(path),
    )
    check("重复合测单 -> action=replaced（按入库时轮次状态）",
          r1dup["action"] == "replaced", r1dup["action"])
    check("重复合测单 -> reused_current", r1dup["solve_mode"] == "reused_current",
          r1dup["solve_mode"])
    check("重复合测单未触发新枚举", solver.enumeration_count() == base + 1,
          f"count={solver.enumeration_count() - base}")
    check("重复合测单仍发布新版本并计入流水",
          r1dup["judgment_version"] == r1["judgment_version"] + 1)
    check("重复合测单判定内容与上一版一致", status_map(r1dup) == status_map(r1))

    # 不同轮号、相同（接入集合, 台数）：分别留档，判定只算一条约束
    r2 = service.submit_round(
        bid, round_no=2, connected_meter_ids=["D2", "D3", "D1"],
        non_response_count=1, note="与 R1 同约束", db_path=str(path),
    )
    check("跨轮相同约束 -> action=added", r2["action"] == "added", r2["action"])
    check("跨轮相同约束 -> reused_current", r2["solve_mode"] == "reused_current",
          r2["solve_mode"])
    check("跨轮相同约束未触发新枚举", solver.enumeration_count() == base + 1)
    check("跨轮相同约束回执 constraint_count=1（只算一条约束）",
          r2["constraint_count"] == 1, str(r2["constraint_count"]))
    rounds_now = service.list_rounds(bid, db_path=str(path))
    check("两份相同报告分别留档（R1/R2 都在）",
          [r["round_no"] for r in rounds_now] == [1, 2], str(rounds_now))

    # 换报成新约束 -> 必须重枚举
    r2rep = service.submit_round(
        bid, round_no=2, connected_meter_ids=["D4"],
        non_response_count=0, db_path=str(path),
    )
    check("换报为新约束 -> enumerated", r2rep["solve_mode"] == "enumerated",
          r2rep["solve_mode"])
    check("换报新约束枚举 +1", solver.enumeration_count() == base + 2,
          f"count={solver.enumeration_count() - base}")
    check("换报后约束数=2", r2rep["constraint_count"] == 2)

    # 再补一轮与 R2 相同的约束（留档后约束集合不变）
    r3 = service.submit_round(
        bid, round_no=3, connected_meter_ids=["D4"],
        non_response_count=0, note="与 R2 同约束", db_path=str(path),
    )
    check("R3 与 R2 同约束 -> reused_current", r3["solve_mode"] == "reused_current",
          r3["solve_mode"])
    check("R3 未触发新枚举", solver.enumeration_count() == base + 2)

    # 换报：旧约束仍由别轮保留、新约束也已存在 -> 约束集合不变，沿用现行判定
    r3rep = service.submit_round(
        bid, round_no=3, connected_meter_ids=["D1", "D2", "D3"],
        non_response_count=1, note="换报成与 R1 相同的约束", db_path=str(path),
    )
    check("换报（旧约束由 R2 保留、新约束与 R1 相同）-> reused_current",
          r3rep["solve_mode"] == "reused_current", r3rep["solve_mode"])
    check("该换报未触发新枚举", solver.enumeration_count() == base + 2)
    check("该换报后约束数仍为 2", r3rep["constraint_count"] == 2,
          str(r3rep["constraint_count"]))
    check("该换报判定内容与上一版一致", status_map(r3rep) == status_map(r3))

    # 删报：被删轮次的约束仍由别轮保留 -> 沿用现行判定
    d3 = service.delete_round(bid, 3, db_path=str(path))
    check("删报（约束仍由 R1 保留）-> reused_current",
          d3["solve_mode"] == "reused_current", d3["solve_mode"])
    check("该删报未触发新枚举", solver.enumeration_count() == base + 2)
    check("删报后判定内容不变", status_map(d3) == status_map(r3rep))

    # 删报：删掉唯一约束 -> 必须重枚举
    d2 = service.delete_round(bid, 2, db_path=str(path))
    check("删报（约束唯一）-> enumerated", d2["solve_mode"] == "enumerated",
          d2["solve_mode"])
    check("该删报枚举 +1", solver.enumeration_count() == base + 3,
          f"count={solver.enumeration_count() - base}")

    d1 = service.delete_round(bid, 1, db_path=str(path))
    check("删掉最后一条约束 -> enumerated", d1["solve_mode"] == "enumerated",
          d1["solve_mode"])
    check("枚举再 +1", solver.enumeration_count() == base + 4,
          f"count={solver.enumeration_count() - base}")
    check("全部约束删完后回到全待单测",
          all(v == "pending_single_test" for v in status_map(d1).values()),
          str(status_map(d1)))

    hist = service.list_round_history(bid, db_path=str(path))
    actions = [(h["round_no"], h["action"]) for h in hist]
    check("流水完整留档：3 次 added、3 次 replaced、3 次 deleted",
          actions == [(1, "added"), (1, "replaced"), (2, "added"),
                      (2, "replaced"), (3, "added"), (3, "replaced"),
                      (3, "deleted"), (2, "deleted"), (1, "deleted")],
          str(actions))


# --------------------------------------------------------------------------- #
# 6. 交错换报：别笔只改流水不改约束集合时，复用本笔求解结果
# --------------------------------------------------------------------------- #


def test_interleaved_reuse_cached() -> None:
    print("\n[6] 交错换报：别笔改变现行约束但本笔集合不变 -> 复用本笔求解")
    path = fresh_db()
    meters = [f"E{i}" for i in range(1, 9)]
    batch = service.create_batch("交错复用批", meters, db_path=str(path))
    bid = batch["id"]
    service.submit_round(
        bid, round_no=1, connected_meter_ids=["E1", "E2"],
        non_response_count=1, db_path=str(path),
    )

    real_solve = solver.solve
    gate = {"delayed": False}
    a_solving = threading.Event()
    release_a = threading.Event()

    def slow_solve(meter_ids, rounds):  # noqa: ANN001
        # 只拖慢 A 的求解（合并轮次中含第 2 轮的那一次）
        if any(r.get("round_no") == 2 for r in rounds) and not gate["delayed"]:
            gate["delayed"] = True
            a_solving.set()
            release_a.wait(timeout=15)
        return real_solve(meter_ids, rounds)

    solver.solve = slow_solve  # type: ignore[assignment]
    outcome: dict[str, dict] = {}

    def thread_a() -> None:
        try:
            outcome["A"] = service.submit_round(
                bid, round_no=2, connected_meter_ids=["E3", "E4"],
                non_response_count=1, db_path=str(path),
            )
        except Exception as exc:  # noqa: BLE001
            outcome["A_error"] = repr(exc)

    def thread_b() -> None:
        try:
            # 与 R1 完全相同的约束：只加流水、不改约束集合
            outcome["B"] = service.submit_round(
                bid, round_no=3, connected_meter_ids=["E2", "E1"],
                non_response_count=1, note="重复约束交错提交", db_path=str(path),
            )
        except Exception as exc:  # noqa: BLE001
            outcome["B_error"] = repr(exc)

    enum_before = solver.enumeration_count()
    ta = threading.Thread(target=thread_a, name="A-round2")
    ta.start()
    check("A 已进入锁外求解", a_solving.wait(5))

    tb = threading.Thread(target=thread_b, name="B-round3")
    tb.start()
    tb.join(timeout=30)
    check("B 在 A 求解期间先完成提交",
          not tb.is_alive() and "B" in outcome and "B_error" not in outcome,
          str(outcome))
    check("B 与现行约束集合相同 -> reused_current",
          outcome.get("B", {}).get("solve_mode") == "reused_current",
          str(outcome.get("B", {}).get("solve_mode")))
    check("B 生效时未触发任何枚举（A 的求解仍在锁外进行）",
          solver.enumeration_count() == enum_before,
          f"count={solver.enumeration_count() - enum_before}")

    release_a.set()
    ta.join(timeout=30)
    solver.solve = real_solve  # 还原

    check("A 最终完成且无异常",
          not ta.is_alive() and "A" in outcome and "A_error" not in outcome,
          str(outcome))
    check("A 复用本笔求解结果 -> reused_cached",
          outcome.get("A", {}).get("solve_mode") == "reused_cached",
          str(outcome.get("A", {}).get("solve_mode")))
    check("A 全程只枚举过 1 次（重试未重算）",
          solver.enumeration_count() == enum_before + 1,
          f"count={solver.enumeration_count() - enum_before}")
    check("A 的版本紧随 B（计入最新生效轮次）",
          outcome["A"]["judgment_version"] == outcome["B"]["judgment_version"] + 1,
          f"A={outcome['A']['judgment_version']} B={outcome['B']['judgment_version']}")

    final_rounds = service.list_rounds(bid, db_path=str(path))
    final_view = service.get_judgments(bid, db_path=str(path))
    expected = real_solve(meters, final_rounds)
    check("最终判定与全部轮次的独立求解完全一致",
          status_map(final_view) == {v.meter_id: v.status for v in expected.verdicts},
          f"{status_map(final_view)}")
    check("三轮报告均分别留档", [r["round_no"] for r in final_rounds] == [1, 2, 3])
    hist = service.list_round_history(bid, db_path=str(path))
    check("流水按实际入库顺序记录 R1/R3(B)/R2(A)",
          [(h["round_no"], h["action"]) for h in hist]
          == [(1, "added"), (3, "added"), (2, "added")],
          str([(h["round_no"], h["action"]) for h in hist]))


def main() -> int:
    test_solver_rules()
    test_infeasible_rollback()
    test_save_failure_rollback()
    test_concurrent_interleave()
    test_dedup_fast_paths()
    test_interleaved_reuse_cached()
    print(f"\n===== service_check 结果: PASS={PASS} FAIL={FAIL} =====")
    return 1 if FAIL else 0


if __name__ == "__main__":
    raise SystemExit(main())
