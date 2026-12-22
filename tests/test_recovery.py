#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""runtime.recovery v3.2 恢复摘要测试。

运行：
    cd <repo-root> && PYTHONUTF8=1 python3 -m unittest tests.test_recovery -v

覆盖（规格逐项）：
    - next_action：恰十一值各有正例 + 顺序边界（unknown 先于 running；
      running 先于 verify_submit；verify_submit 先于 await_submit；有
      批次但从未提交 run → 第 7 步先于验收面与取消短路；取消已请求未
      确认 → 第 8 步短路 ready_to_finish，在途 run / 活预约仍先于短
      路；取消请求、unknown run 与缺失验收各先于终审进行中（review_
      pending / review_verify）——次序沿 completion.evaluate；验收之后
      又有新 run → await_accept 被接走（验收覆盖检查先于终审面）；
      fix-first 交付未变 → await_submit / 交付已变 → await_review；
      ship 交付已变 → await_review；final_review 假 + 验收通过 →
      ready_to_finish；非 dict → await_submit 保守兜底）；
    - build_recovery_summary：条目恰十三键；batches 逐批字段 / 批号升
      序 / run None → run_id / state None；cancel_requested 真假两例；
      policy 恰两键投影 + max_fix_rounds；resume 原样透传；goal 截断
      120；tasks 按 task_id 排序；旧账本（无 schema 键）→
      needs_migration 桶且不进 tasks；扫描与读取之间损坏 → 跳过；
    - render_resume_context：六行形态；无取消请求时十一种下一步的
      Hint 关键片段逐字锚定（含命令文本与 <k> / <state> / <status>
      替换）；取消已请求时四个 run 事实值（running / unknown /
      verify_submit / await_submit）的 Hint 换取消版模板（next_action
      值不变；await_submit 无已预约未提交批次时复用 ready_to_finish
      的取消收尾模板）；needs_migration / orphaned 行逐字 + +N more
      截断；三桶单独有内容仍有输出；四桶全空 → ""；非 dict → ""。

全部离线：状态 fixture 直写 state.json 原始字节（读路径不做 schema
校验，恢复路径按容错读消费；不经 start_task 的 git 交付观测，零子
进程零网络）。仅 Python 3 标准库（unittest + tempfile）。
"""

import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "plugins" / "glm-conductor"))

from runtime import recovery, state  # noqa: E402

WORKER_MODEL = "account:team-a/GLM-5.3-Flash"
TS = "2026-12-17T00:00:00.000+00:00"
HEAD_A = "0f9e8d7c6b5a4f3e2d1c0b9a8f7e6d5c4b3a2f1e"
HEAD_B = "8d7c6e2b1a4f3e2d1c0b9a8f7e6d5c4b3a2f1e09"

GOAL = "v3.2 恢复摘要测试目标"

# 摘要条目冻结键集合（恰十三键，规格 1.3 锚定）
ENTRY_KEYS = {
    "task_id", "goal", "status", "next_action", "batches",
    "validation_status", "review_verdict", "review_dispatch_state",
    "fix_rounds", "max_fix_rounds", "policy", "resume",
    "cancel_requested",
}

# 渲染层条目装置的任务 id（entry() 助手与 Hint 断言共用）
HINT_TASK_ID = "rec-hint-1a"


def base_state(task_id, **overrides):
    """构造最小 v3.2 形状的任务状态 dict（读路径不做 schema 校验）。

    恰十五键 + policy / roles / resume 子块按规格形状；overrides 逐
    键覆盖。
    """
    st = {
        "schema": 3,
        "task_id": task_id,
        "goal": GOAL,
        "repository": {"root": "C:/tmp/repo", "branch": None,
                       "start_head": None, "dirty_at_start": [],
                       "worktree": None},
        "policy": {"assure": "standard", "final_review": True,
                   "max_fix_rounds": 2},
        "roles": {"worker_model": WORKER_MODEL, "scout_model": None,
                  "reviewer_model": None,
                  "effective": {"worker": WORKER_MODEL, "scout": "unknown",
                                "reviewer": "unknown"},
                  "sources": {"worker": "task", "scout": "default",
                              "reviewer": "default"}},
        "blocks": [],
        "status": "active",
        "fix_rounds": 0,
        "batches": [],
        "delivery": None,
        "validation": None,
        "review": None,
        "cancel": None,
        "resume": {"mode": "manual", "max": 3, "count": 0,
                   "carrier_id": None, "wake_at": None,
                   "armed_at": None, "wake_state": "none"},
    }
    st.update(overrides)
    return st


def make_batch(number, kind="implement", reservation="none",
               submit="not_submitted", run=None):
    """构造批次 fact（恰九键形状）。"""
    return {"batch": number, "kind": kind, "blocks": [],
            "script": "C:/tmp/repo/.glm-conductor/workflow.ts",
            "compiled_at": TS, "depends_on_batches": [],
            "reservation": reservation, "submit": submit, "run": run}


def make_run(run_id="run-1", run_state="completed"):
    """构造批次 run 事实（恰七键形状）。"""
    return {"run_id": run_id, "bound_at": TS, "state": run_state,
            "stop_reason": None, "source": "host_observed",
            "observed_at": TS, "blocks": {}}


def make_validation(status, delivery_head=HEAD_A, batches=(1,)):
    """构造验收 fact（恰七键形状；batches 为覆盖批号清单）。"""
    return {"status": status,
            "delivery": {"head": delivery_head, "branch": "impl/x",
                         "facts": [], "observed_at": TS},
            "checks": [], "evidence": "run",
            "batches": list(batches), "summary": None,
            "recorded_at": TS}


def make_review(verdict, delivery_head=HEAD_A, dispatch_state="none"):
    """构造终审 fact（恰七键形状）。"""
    return {"reviewer": "glm-reviewer", "verdict": verdict,
            "delivery": {"head": delivery_head, "branch": "impl/x",
                         "facts": [], "observed_at": TS},
            "findings": None, "round": 0,
            "dispatch": {"agent_id": "agent-1", "state": dispatch_state},
            "recorded_at": TS}


class TempRepoCase(unittest.TestCase):
    """每测试隔离的临时仓库根与任务装置（零 git）。"""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.repo = self._tmp.name

    # —— 装置助手 ——

    def write_state(self, task_id, st):
        """直写 state.json 原始字节（读路径不做 schema 校验）。"""
        path = state.state_path(self.repo, task_id)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(
            json.dumps(st, ensure_ascii=False).encode("utf-8"))
        return path

    def start(self, task_id, **overrides):
        """落盘一个 v3.2 形状的活动任务 fixture。"""
        return self.write_state(task_id, base_state(task_id, **overrides))

    def entry_of(self, task_id):
        """build_recovery_summary 里取指定任务的条目（唯一命中）。"""
        summary = recovery.build_recovery_summary(self.repo)
        matches = [item for item in summary["tasks"]
                   if item["task_id"] == task_id]
        self.assertEqual(len(matches), 1)
        return matches[0]

    def render(self):
        """当前临时仓库的完整恢复文本（盘面 → 摘要 → 渲染整链）。"""
        return recovery.render_resume_context(
            recovery.build_recovery_summary(self.repo))

    def write_raw_state(self, task_id, raw_text="{not-json"):
        """落盘非法 JSON（构造 corrupt 盘面用）。"""
        path = state.state_path(self.repo, task_id)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(raw_text.encode("utf-8"))
        return path

    def write_orphan_dir(self, name):
        """落盘无 state.json 的任务目录（构造 orphaned 盘面用）。"""
        path = state.state_path(self.repo, name).parent
        path.mkdir(parents=True, exist_ok=True)
        return path


def entry(next_action, **overrides):
    """构造渲染层的摘要条目（键集与 _summarize_task 一致）。"""
    item = {
        "task_id": HINT_TASK_ID,
        "goal": GOAL,
        "status": "active",
        "next_action": next_action,
        "batches": [],
        "validation_status": None,
        "review_verdict": None,
        "review_dispatch_state": "none",
        "cancel_requested": False,
        "policy": {"assure": "standard", "final_review": True},
        "max_fix_rounds": 2,
        "fix_rounds": 0,
        "resume": {"mode": "manual", "max": 3, "count": 0,
                   "carrier_id": None, "wake_at": None,
                   "armed_at": None, "wake_state": "none"},
    }
    item.update(overrides)
    return item


def render_entry(item):
    """渲染单条目的小节文本（entry() 助手 + 单任务摘要的快捷层）。"""
    summary = {"tasks": [item], "corrupt": [], "needs_migration": [],
               "orphaned": []}
    return recovery.render_resume_context(summary)


class TestNextAction(TempRepoCase):
    """next_action 恰十一值正例（每值至少一例）。"""

    def test_terminal_statuses(self):
        for status in ("completed", "cancelled", "failed"):
            self.assertEqual(
                recovery.next_action(base_state("t", status=status)),
                recovery.NEXT_ACTION_TERMINAL)

    def test_waiting_user(self):
        self.assertEqual(
            recovery.next_action(base_state("t", status="waiting_user")),
            recovery.NEXT_ACTION_WAITING_USER)

    def test_await_submit_fresh_task(self):
        # 从未提交过实施工作流（第 8 步：没有任何带 run 的批次）
        self.assertEqual(recovery.next_action(base_state("t")),
                         recovery.NEXT_ACTION_AWAIT_SUBMIT)

    def test_await_submit_reserved_unsubmitted(self):
        # 第 7 步：活预约里 run 为 None（已预约未提交）
        self.assertEqual(
            recovery.next_action(base_state("t", batches=[
                make_batch(1, reservation="reserved")])),
            recovery.NEXT_ACTION_AWAIT_SUBMIT)

    def test_verify_submit(self):
        self.assertEqual(
            recovery.next_action(base_state("t", batches=[
                make_batch(1, submit="unknown")])),
            recovery.NEXT_ACTION_VERIFY_SUBMIT)

    def test_unknown_run(self):
        self.assertEqual(
            recovery.next_action(base_state("t", batches=[
                make_batch(1, run=make_run(run_state="unknown"))])),
            recovery.NEXT_ACTION_UNKNOWN)

    def test_running_run(self):
        # 终结 run 状态清单锚定：unknown 不在终结清单（在途词汇的一部分）
        self.assertEqual(
            state.TERMINAL_RUN_STATES, ("completed", "errored", "stopped"))
        self.assertEqual(
            recovery.next_action(base_state("t", batches=[
                make_batch(1, run=make_run(run_state="running"))])),
            recovery.NEXT_ACTION_RUNNING)

    def test_await_accept_no_validation(self):
        # run 已终结（completed）、验收未记录 → await_accept
        self.assertEqual(
            recovery.next_action(base_state("t", batches=[
                make_batch(1, submit="accepted", run=make_run())])),
            recovery.NEXT_ACTION_AWAIT_ACCEPT)

    def test_await_accept_validation_failed(self):
        # 验收已记录但 status == "failed" → await_accept
        self.assertEqual(
            recovery.next_action(base_state("t", batches=[
                make_batch(1, submit="accepted", run=make_run())],
                validation=make_validation("failed"))),
            recovery.NEXT_ACTION_AWAIT_ACCEPT)

    def test_await_accept_errored_stopped(self):
        # errored / stopped 同为终结 run 状态 → 仍在验收面
        for run_state in ("errored", "stopped"):
            self.assertEqual(
                recovery.next_action(base_state("t", batches=[
                    make_batch(1, submit="accepted",
                               run=make_run(run_state=run_state))])),
                recovery.NEXT_ACTION_AWAIT_ACCEPT)

    def test_await_review_after_passed_validation(self):
        # validation passed（覆盖批 1）+ review 缺失 → await_review
        self.assertEqual(
            recovery.next_action(base_state("t", batches=[
                make_batch(1, submit="accepted", run=make_run())],
                validation=make_validation("passed"))),
            recovery.NEXT_ACTION_AWAIT_REVIEW)

    def test_ready_to_finish_ship_match(self):
        # ship 且交付与验收一致（compare 真）→ ready_to_finish
        self.assertEqual(
            recovery.next_action(base_state("t", batches=[
                make_batch(1, submit="accepted", run=make_run())],
                validation=make_validation("passed", delivery_head=HEAD_A),
                review=make_review("ship", delivery_head=HEAD_A))),
            recovery.NEXT_ACTION_READY_TO_FINISH)

    def test_ready_to_finish_without_final_review(self):
        # final_review 为假：无独立终审义务，验收通过直接 ready_to_finish
        self.assertEqual(
            recovery.next_action(base_state(
                "t", batches=[
                    make_batch(1, submit="accepted", run=make_run())],
                validation=make_validation("passed"),
                policy={"assure": "standard", "final_review": False,
                        "max_fix_rounds": 2})),
            recovery.NEXT_ACTION_READY_TO_FINISH)

    def test_ready_to_finish_cancel_requested_no_validation(self):
        # 取消已请求未确认 + run 已终结 + 验收缺失 → ready_to_finish
        # （不再按验收事实判 await_accept）
        self.assertEqual(
            recovery.next_action(base_state("t", batches=[
                make_batch(1, submit="accepted", run=make_run())],
                cancel={"requested_at": TS, "confirmed_at": None})),
            recovery.NEXT_ACTION_READY_TO_FINISH)

    def test_ready_to_finish_cancel_requested_validation_failed(self):
        # 取消已请求未确认 + 验收 failed → ready_to_finish
        self.assertEqual(
            recovery.next_action(base_state("t", batches=[
                make_batch(1, submit="accepted", run=make_run())],
                validation=make_validation("failed"),
                cancel={"requested_at": TS, "confirmed_at": None})),
            recovery.NEXT_ACTION_READY_TO_FINISH)

    def test_ready_to_finish_cancel_requested_with_fix_first(self):
        # 取消已请求未确认 + 验收通过 + 终审 fix-first → ready_to_finish
        # （不再按终审事实判 await_submit / await_review）
        self.assertEqual(
            recovery.next_action(base_state("t", batches=[
                make_batch(1, submit="accepted", run=make_run())],
                validation=make_validation("passed", delivery_head=HEAD_A),
                review=make_review("fix-first", delivery_head=HEAD_A),
                cancel={"requested_at": TS, "confirmed_at": None})),
            recovery.NEXT_ACTION_READY_TO_FINISH)

    def test_review_pending(self):
        # 第 11 步：pending → 终审面进行中（无 interrupted 派遣事实）
        self.assertEqual(
            recovery.next_action(base_state("t", batches=[
                make_batch(1, submit="accepted", run=make_run())],
                validation=make_validation("passed"),
                review=make_review("pending"))),
            recovery.NEXT_ACTION_REVIEW_PENDING)

    def test_review_verify(self):
        # 第 11 步分叉：pending + dispatch.state == "interrupted" →
        # review_verify（终审待核实）
        self.assertEqual(
            recovery.next_action(base_state("t", batches=[
                make_batch(1, submit="accepted", run=make_run())],
                validation=make_validation("passed"),
                review=make_review("pending",
                                   dispatch_state="interrupted"))),
            recovery.NEXT_ACTION_REVIEW_VERIFY)


class TestNextActionOrdering(TempRepoCase):
    """next_action 顺序边界（首中即返的先后关系）。"""

    def test_running_precedes_review_pending(self):
        # 终审进行中不再先于一切 run 事实（次序沿 completion.evaluate）：
        # 在途 run 未终结时先报 running；interrupted 派遣的在途 run 亦然
        self.assertEqual(
            recovery.next_action(base_state("t", batches=[
                make_batch(1, run=make_run(run_state="running"))],
                review=make_review("pending"))),
            recovery.NEXT_ACTION_RUNNING)
        self.assertEqual(
            recovery.next_action(base_state("t", batches=[
                make_batch(1, run=make_run(run_state="running"))],
                review=make_review("pending",
                                   dispatch_state="interrupted"))),
            recovery.NEXT_ACTION_RUNNING)

    def test_unknown_run_precedes_review_pending(self):
        # 第 3 步先于第 11 步：终审进行中但 run 无状态事实 → unknown
        self.assertEqual(
            recovery.next_action(base_state("t", batches=[
                make_batch(1, run=make_run("run-1", "unknown"))],
                review=make_review("pending"))),
            recovery.NEXT_ACTION_UNKNOWN)

    def test_cancel_requested_precedes_review_pending(self):
        # 第 8 步先于第 11 步：取消已请求未确认 + 终审进行中 + 验收通过
        # → ready_to_finish（取消规则先于终审面）
        self.assertEqual(
            recovery.next_action(base_state("t", batches=[
                make_batch(1, submit="accepted", run=make_run())],
                validation=make_validation("passed"),
                review=make_review("pending"),
                cancel={"requested_at": TS, "confirmed_at": None})),
            recovery.NEXT_ACTION_READY_TO_FINISH)

    def test_missing_acceptance_precedes_review_pending(self):
        # 第 9 步先于第 11 步：验收缺失 → await_accept，不进终审面
        self.assertEqual(
            recovery.next_action(base_state("t", batches=[
                make_batch(1, submit="accepted", run=make_run())],
                review=make_review("pending"))),
            recovery.NEXT_ACTION_AWAIT_ACCEPT)

    def test_unknown_precedes_running(self):
        # 第 3 步先于第 4 步：unknown 也在途清单里，但无状态事实优先
        self.assertEqual(
            recovery.next_action(base_state("t", batches=[
                make_batch(1, run=make_run("run-1", "running")),
                make_batch(2, run=make_run("run-2", "unknown"))])),
            recovery.NEXT_ACTION_UNKNOWN)

    def test_running_precedes_verify_submit(self):
        # 第 4 步先于第 5 步：在途 run 优先于提交未知
        self.assertEqual(
            recovery.next_action(base_state("t", batches=[
                make_batch(1, run=make_run(run_state="running")),
                make_batch(2, submit="unknown")])),
            recovery.NEXT_ACTION_RUNNING)

    def test_verify_submit_precedes_await_submit(self):
        # 第 5 步先于第 6 步：提交未知优先于已预约未提交
        self.assertEqual(
            recovery.next_action(base_state("t", batches=[
                make_batch(1, submit="unknown"),
                make_batch(2, reservation="reserved")])),
            recovery.NEXT_ACTION_VERIFY_SUBMIT)

    def test_no_run_beats_missing_validation(self):
        # 第 7 步先于验收面：有批次但从未提交过 run → await_submit，
        # 不进验收面（validation 也缺失）
        self.assertEqual(
            recovery.next_action(base_state("t", batches=[
                make_batch(1, reservation="released")])),
            recovery.NEXT_ACTION_AWAIT_SUBMIT)

    def test_cancel_requested_with_in_flight_run_is_running(self):
        # 在途判定先于取消短路：取消已请求但在途 run 未终结 → running
        self.assertEqual(
            recovery.next_action(base_state("t", batches=[
                make_batch(1, run=make_run(run_state="running"))],
                cancel={"requested_at": TS, "confirmed_at": None})),
            recovery.NEXT_ACTION_RUNNING)

    def test_cancel_requested_with_live_reservation_is_await_submit(self):
        # 预约面先于取消短路：取消已请求但有活预约未提交 → await_submit
        self.assertEqual(
            recovery.next_action(base_state("t", batches=[
                make_batch(1, reservation="reserved")],
                cancel={"requested_at": TS, "confirmed_at": None})),
            recovery.NEXT_ACTION_AWAIT_SUBMIT)

    def test_cancel_requested_no_run_at_all_is_await_submit(self):
        # 第 7 步先于取消短路（插入点锚定）：取消已请求但从未提交过
        # run → await_submit，不进取消短路
        self.assertEqual(
            recovery.next_action(base_state("t", batches=[
                make_batch(1, reservation="released")],
                cancel={"requested_at": TS, "confirmed_at": None})),
            recovery.NEXT_ACTION_AWAIT_SUBMIT)

    def test_cancel_confirmed_judged_by_other_facts(self):
        # 取消已确认（confirmed_at 非空）→ 短路不触发，按其它事实判定
        # （验收缺失 → await_accept；ship 交付一致 → ready_to_finish）
        self.assertEqual(
            recovery.next_action(base_state("t", batches=[
                make_batch(1, submit="accepted", run=make_run())],
                cancel={"requested_at": TS, "confirmed_at": TS})),
            recovery.NEXT_ACTION_AWAIT_ACCEPT)
        self.assertEqual(
            recovery.next_action(base_state("t", batches=[
                make_batch(1, submit="accepted", run=make_run())],
                validation=make_validation("passed", delivery_head=HEAD_A),
                review=make_review("ship", delivery_head=HEAD_A),
                cancel={"requested_at": TS, "confirmed_at": TS})),
            recovery.NEXT_ACTION_READY_TO_FINISH)

    def test_new_run_after_validation_is_await_accept(self):
        # 验收覆盖检查先于终审面：验收之后又有新 run（批 2 不在
        # validation.batches）→ await_accept，不是 await_review
        self.assertEqual(
            recovery.next_action(base_state("t", batches=[
                make_batch(1, submit="accepted", run=make_run("run-1")),
                make_batch(2, submit="accepted", run=make_run("run-2"))],
                validation=make_validation("passed", batches=(1,)))),
            recovery.NEXT_ACTION_AWAIT_ACCEPT)

    def test_fix_first_delivery_unchanged_is_await_submit(self):
        # fix-first 且交付与验收一致（修复未落地）→ 回实施面
        self.assertEqual(
            recovery.next_action(base_state("t", batches=[
                make_batch(1, submit="accepted", run=make_run())],
                validation=make_validation("passed", delivery_head=HEAD_A),
                review=make_review("fix-first", delivery_head=HEAD_A))),
            recovery.NEXT_ACTION_AWAIT_SUBMIT)

    def test_fix_first_delivery_changed_is_await_review(self):
        # fix-first 且交付已变（修复落地并重新验收）→ 派新终审
        self.assertEqual(
            recovery.next_action(base_state("t", batches=[
                make_batch(1, submit="accepted", run=make_run())],
                validation=make_validation("passed", delivery_head=HEAD_B),
                review=make_review("fix-first", delivery_head=HEAD_A))),
            recovery.NEXT_ACTION_AWAIT_REVIEW)

    def test_ship_delivery_changed_is_await_review(self):
        # ship 之后交付又变了 → 回终审面重派（不是 ready_to_finish）
        self.assertEqual(
            recovery.next_action(base_state("t", batches=[
                make_batch(1, submit="accepted", run=make_run())],
                validation=make_validation("passed", delivery_head=HEAD_B),
                review=make_review("ship", delivery_head=HEAD_A))),
            recovery.NEXT_ACTION_AWAIT_REVIEW)

    def test_rethink_is_await_submit(self):
        # rethink → 回分析面（回实施面词汇 await_submit）
        self.assertEqual(
            recovery.next_action(base_state("t", batches=[
                make_batch(1, submit="accepted", run=make_run())],
                validation=make_validation("passed"),
                review=make_review("rethink"))),
            recovery.NEXT_ACTION_AWAIT_SUBMIT)

    def test_non_dict_returns_await_submit(self):
        # 非 dict（不可能形状）→ await_submit 保守兜底
        for bad in (None, [], 42, "x"):
            self.assertEqual(recovery.next_action(bad),
                             recovery.NEXT_ACTION_AWAIT_SUBMIT)

    def test_policy_final_review_missing_is_ready_to_finish(self):
        # policy.final_review 缺失（非 True）→ 无独立终审义务 → ready
        self.assertEqual(
            recovery.next_action(base_state("t", batches=[
                make_batch(1, submit="accepted", run=make_run())],
                validation=make_validation("passed"),
                policy={"assure": "standard", "max_fix_rounds": 2})),
            recovery.NEXT_ACTION_READY_TO_FINISH)



class TestSummaryShape(TempRepoCase):
    """build_recovery_summary 条目形状与四个发现桶。"""

    def test_empty_ledger_all_buckets_empty_and_silent_render(self):
        summary = recovery.build_recovery_summary(self.repo)
        self.assertEqual(
            summary,
            {"tasks": [], "corrupt": [], "needs_migration": [],
             "orphaned": []})
        self.assertEqual(recovery.render_resume_context(summary), "")

    def test_terminal_only_yields_all_buckets_empty(self):
        self.start("rec-done-6f", status="completed")
        summary = recovery.build_recovery_summary(self.repo)
        self.assertEqual(
            summary,
            {"tasks": [], "corrupt": [], "needs_migration": [],
             "orphaned": []})

    def test_entry_keys_are_frozen_thirteen(self):
        self.start("rec-shape-1a")
        final = self.entry_of("rec-shape-1a")
        self.assertEqual(set(final.keys()), ENTRY_KEYS)
        self.assertEqual(final["status"], "active")
        self.assertEqual(final["validation_status"], None)
        self.assertEqual(final["review_verdict"], None)
        self.assertEqual(final["review_dispatch_state"], None)
        self.assertEqual(final["fix_rounds"], 0)
        self.assertEqual(final["max_fix_rounds"], 2)
        self.assertEqual(final["policy"],
                         {"assure": "standard", "final_review": True})
        self.assertEqual(final["resume"]["mode"], "manual")
        self.assertEqual(final["next_action"],
                         recovery.NEXT_ACTION_AWAIT_SUBMIT)

    def test_batches_projection_fields_and_order(self):
        # 盘上乱序写两批 → 摘要按批号升序；run None → run_id / state None
        self.start("rec-batches-2b", batches=[
            make_batch(2, submit="accepted", run=make_run("run-2")),
            make_batch(1, reservation="reserved")])
        final = self.entry_of("rec-batches-2b")
        self.assertEqual([b["batch"] for b in final["batches"]], [1, 2])
        first, second = final["batches"]
        self.assertEqual(first, {
            "batch": 1, "kind": "implement", "reservation": "reserved",
            "submit": "not_submitted", "run_id": None, "state": None})
        self.assertEqual(second, {
            "batch": 2, "kind": "implement", "reservation": "none",
            "submit": "accepted", "run_id": "run-2",
            "state": "completed"})

    def test_cancel_requested_true_and_false(self):
        # cancel 非 None 且 confirmed_at 为 None → True；确认后 → False
        self.start("rec-cancel-3c", cancel={
            "requested_at": TS, "confirmed_at": None})
        self.assertIs(self.entry_of("rec-cancel-3c")["cancel_requested"],
                      True)
        self.start("rec-cancel-3d", cancel={
            "requested_at": TS, "confirmed_at": TS})
        self.assertIs(self.entry_of("rec-cancel-3d")["cancel_requested"],
                      False)
        self.start("rec-cancel-3e", cancel=None)
        self.assertIs(self.entry_of("rec-cancel-3e")["cancel_requested"],
                      False)

    def test_policy_projection_and_max_fix_rounds(self):
        # policy 投影恰两键（assure / final_review），max_fix_rounds
        # 取 policy.max_fix_rounds
        self.start("rec-policy-4d", policy={
            "assure": "strict", "final_review": True,
            "max_fix_rounds": 5})
        final = self.entry_of("rec-policy-4d")
        self.assertEqual(final["policy"],
                         {"assure": "strict", "final_review": True})
        self.assertEqual(final["max_fix_rounds"], 5)

    def test_resume_passthrough_exact(self):
        # resume 块原样透传（等值透传，不做投影 / 裁剪）
        resume = {"mode": "auto", "max": 2, "count": 1,
                  "carrier_id": "cafe" * 8, "wake_at": TS,
                  "armed_at": TS, "wake_state": "armed"}
        self.start("rec-resume-5e", resume=resume)
        self.assertEqual(self.entry_of("rec-resume-5e")["resume"], resume)

    def test_goal_truncated_to_120(self):
        # goal 超长截断到 GOAL_TRUNCATE（120 字符）
        self.start("rec-goal-6f", goal="g" * 200)
        self.assertEqual(len(self.entry_of("rec-goal-6f")["goal"]), 120)

    def test_tasks_sorted_by_task_id(self):
        self.start("rec-b-4d")
        self.start("rec-a-5e")
        self.start("rec-c-6f")
        summary = recovery.build_recovery_summary(self.repo)
        self.assertEqual([item["task_id"] for item in summary["tasks"]],
                         ["rec-a-5e", "rec-b-4d", "rec-c-6f"])

    def test_task_corrupting_between_scan_and_load_is_skipped(self):
        # 扫描与读取之间损坏 / 被移除（load_state 抛 OSError）→ 跳过
        # 该任务不中断整体发现（宁可少报也不炸恢复路径）
        self.start("rec-skip-8h")
        real_load = state.load_state

        def flaky_load(repo_root, name):
            # discover_tasks 经 _read_state_raw 读文件，不再经 load_state
            # （schema 先于标识，评审项 L12），故 recovery 内的 load_state
            # 调用是首次调用，此处让它失败
            if name == "rec-skip-8h":
                raise OSError("unreadable mid-scan")
            return real_load(repo_root, name)
        with mock.patch.object(state, "load_state", flaky_load):
            summary = recovery.build_recovery_summary(self.repo)
        self.assertEqual(summary["tasks"], [])
        self.assertEqual(summary["corrupt"], [])
        self.assertEqual(summary["needs_migration"], [])
        self.assertEqual(summary["orphaned"], [])
        self.assertEqual(sorted(summary.keys()),
                         ["corrupt", "needs_migration", "orphaned",
                          "tasks"])


class TestRender(TempRepoCase):
    """render_resume_context：六行形态、十一种 Hint、三桶警告行。"""

    def test_section_six_line_shape(self):
        text = recovery.render_resume_context(
            {"tasks": [entry(recovery.NEXT_ACTION_AWAIT_SUBMIT)],
             "corrupt": [], "needs_migration": [], "orphaned": []})
        lines = text.split("\n")
        self.assertEqual(lines[0], recovery.RESUME_HEADER)
        self.assertEqual(lines[1], "")
        self.assertEqual(lines[2], "Task: " + HINT_TASK_ID)
        self.assertEqual(lines[3], "Goal: " + GOAL)
        self.assertEqual(lines[4], "Status: active")
        self.assertEqual(lines[5], "Next action: await_submit")
        self.assertTrue(lines[6].startswith("Hint: "))
        self.assertEqual(len(lines), 7)

    def test_hint_await_submit_no_batches(self):
        # 无批次分支：<k> = 1（下一个要写的批次），占位替换后逐字锚定
        hint = recovery.ACTION_HINT_AWAIT_SUBMIT_NO_BATCHES.replace(
            "<task_id>", HINT_TASK_ID).replace("<k>", "1")
        text = render_entry(entry(recovery.NEXT_ACTION_AWAIT_SUBMIT))
        self.assertIn("Hint: " + hint, text)

    def test_hint_await_submit_reserved_branch(self):
        # 已预约未提交分支：<k> 取已预约批次号（批 2）
        batches = [
            {"batch": 1, "kind": "fix", "reservation": "released",
             "submit": "rejected", "run_id": None, "state": None},
            {"batch": 2, "kind": "fix", "reservation": "reserved",
             "submit": "not_submitted", "run_id": None, "state": None},
        ]
        text = render_entry(entry(recovery.NEXT_ACTION_AWAIT_SUBMIT,
                                  batches=batches))
        self.assertIn("Next action: await_submit", text)
        self.assertIn("Batch 2 is reserved but not submitted", text)
        self.assertIn("launch " + HINT_TASK_ID + " <run_id> --batch 2",
                      text)
        self.assertIn("reserve " + HINT_TASK_ID + " --batch 2 --release",
                      text)

    def test_hint_await_submit_fix_first(self):
        # fix-first 裁决分支（裁决后已有批次的盘面；模板不带 <k>）
        batches = [{"batch": 1, "kind": "implement",
                    "reservation": "released", "submit": "accepted",
                    "run_id": "run-1", "state": "completed"}]
        text = render_entry(entry(recovery.NEXT_ACTION_AWAIT_SUBMIT,
                                  batches=batches,
                                  review_verdict="fix-first"))
        self.assertIn(
            "Hint: " + recovery.ACTION_HINT_AWAIT_SUBMIT_FIX_FIRST, text)

    def test_hint_await_submit_rethink(self):
        # rethink 裁决分支（裁决后已有批次的盘面；模板不带 <k>）
        batches = [{"batch": 1, "kind": "implement",
                    "reservation": "released", "submit": "accepted",
                    "run_id": "run-1", "state": "completed"}]
        text = render_entry(entry(recovery.NEXT_ACTION_AWAIT_SUBMIT,
                                  batches=batches,
                                  review_verdict="rethink"))
        self.assertIn(
            "Hint: " + recovery.ACTION_HINT_AWAIT_SUBMIT_RETHINK, text)

    def test_hint_await_submit_unreserved_fallback(self):
        # 兜底分支一：有批次既没有活预约也没有 run（--release 之后、
        # 重新预约之前的盘面）→ 先取预约再提交——释放之后不先重新
        # reserve 就提交会弹卡并被 launch 拒绝（提示含 take the
        # reservation first）
        batches = [{"batch": 1, "kind": "implement",
                    "reservation": "released", "submit": "not_submitted",
                    "run_id": None, "state": None}]
        text = render_entry(entry(recovery.NEXT_ACTION_AWAIT_SUBMIT,
                                  batches=batches))
        self.assertIn("take the reservation first", text)
        self.assertIn(
            "reserve " + HINT_TASK_ID + " --batch 1`, then", text)

    def test_hint_await_submit_all_bound_fallback(self):
        # 兜底分支二：全部批次都已带 run（病态形状）→ 登记 run 事实或
        # 编译新批次（提示含 already carries a run；<k> 沿
        # _referenced_batch 取清单末项 = 批 2）
        batches = [
            {"batch": 1, "kind": "implement", "reservation": "released",
             "submit": "accepted", "run_id": "run-1",
             "state": "completed"},
            {"batch": 2, "kind": "implement", "reservation": "reserved",
             "submit": "accepted", "run_id": "run-2",
             "state": "completed"},
        ]
        text = render_entry(entry(recovery.NEXT_ACTION_AWAIT_SUBMIT,
                                  batches=batches))
        self.assertIn("already carries a run", text)
        self.assertIn(
            "result " + HINT_TASK_ID
            + " --batch 2 --run <run_id> --state <s> --source <src>",
            text)

    def test_hint_verify_submit(self):
        # <k> 取 submit == "unknown" 的批次号；命令文本逐字锚定
        batches = [{"batch": 1, "kind": "implement",
                    "reservation": "reserved", "submit": "unknown",
                    "run_id": None, "state": None}]
        text = render_entry(entry(recovery.NEXT_ACTION_VERIFY_SUBMIT,
                                  batches=batches))
        self.assertIn("Next action: verify_submit", text)
        self.assertIn("Batch 1's submission result is unknown", text)
        self.assertIn("ListWorkflowRuns / GetWorkflowRun", text)
        self.assertIn("launch " + HINT_TASK_ID + " <run_id> --batch 1",
                      text)
        self.assertIn("reserve " + HINT_TASK_ID + " --batch 1 --release",
                      text)
        self.assertIn("do not re-submit", text)

    def test_hint_running(self):
        # <k> 取在途 run 的批次号
        batches = [{"batch": 3, "kind": "implement",
                    "reservation": "released", "submit": "accepted",
                    "run_id": "run-3", "state": "running"}]
        text = render_entry(entry(recovery.NEXT_ACTION_RUNNING,
                                  batches=batches))
        self.assertIn("Next action: running", text)
        self.assertIn("Batch 3's run is in flight", text)
        self.assertIn("the turn can end while waiting", text)
        self.assertIn("validate " + HINT_TASK_ID + " passed", text)

    def test_hint_unknown(self):
        # <k> 取 run.state == "unknown" 的批次号；result 命令逐字锚定
        batches = [{"batch": 2, "kind": "implement",
                    "reservation": "released", "submit": "accepted",
                    "run_id": "run-2", "state": "unknown"}]
        text = render_entry(entry(recovery.NEXT_ACTION_UNKNOWN,
                                  batches=batches))
        self.assertIn("Next action: unknown", text)
        self.assertIn("Batch 2 has a run without any state facts", text)
        self.assertIn("GetWorkflowRun", text)
        self.assertIn(
            "result " + HINT_TASK_ID
            + " --batch 2 --run <run_id> --state <s> --source <src>",
            text)
        self.assertIn("do not assume", text)

    def test_hint_await_accept(self):
        # 最新带 run 的批次提供 <k> / <state>（批 2 completed）
        batches = [
            {"batch": 1, "kind": "implement", "reservation": "released",
             "submit": "accepted",
             "run_id": "run-1", "state": "errored"},
            {"batch": 2, "kind": "implement", "reservation": "released",
             "submit": "accepted",
             "run_id": "run-2", "state": "completed"},
        ]
        text = render_entry(entry(recovery.NEXT_ACTION_AWAIT_ACCEPT,
                                  batches=batches))
        self.assertIn("Next action: await_accept", text)
        self.assertIn("Batch 2 reported `completed`", text)
        self.assertIn("validate " + HINT_TASK_ID + " passed", text)
        self.assertIn("(or `validate " + HINT_TASK_ID + " failed`)", text)

    def test_hint_await_accept_failed_branch(self):
        # 验收失败分叉：回实施面或重跑验证后再验收（<task_id> 已替换）
        hint = recovery.ACTION_HINT_AWAIT_ACCEPT_FAILED.replace(
            "<task_id>", HINT_TASK_ID)
        text = render_entry(entry(recovery.NEXT_ACTION_AWAIT_ACCEPT,
                                  validation_status="failed"))
        self.assertIn("Hint: " + hint, text)

    def test_hint_await_review(self):
        text = render_entry(entry(recovery.NEXT_ACTION_AWAIT_REVIEW))
        self.assertIn("Next action: await_review", text)
        self.assertIn("Dispatch `glm-reviewer` once for the final review",
                      text)
        self.assertIn(
            "review " + HINT_TASK_ID
            + " <reviewer> pending --dispatch <agent id>", text)
        self.assertIn(
            "record the verdict with `review " + HINT_TASK_ID
            + " <reviewer> <verdict>`.", text)

    def test_hint_review_pending(self):
        text = render_entry(entry(recovery.NEXT_ACTION_REVIEW_PENDING))
        self.assertIn("Next action: review_pending", text)
        self.assertIn("The final review is in flight", text)
        self.assertIn(
            "record it with `review " + HINT_TASK_ID
            + " <reviewer> <verdict>`.", text)

    def test_hint_review_verify(self):
        text = render_entry(entry(recovery.NEXT_ACTION_REVIEW_VERIFY))
        self.assertIn("Next action: review_verify", text)
        self.assertIn("SendMessage", text)
        self.assertIn(
            "re-dispatch only when there is truly no verdict.", text)

    def test_hint_waiting_user(self):
        text = render_entry(entry(recovery.NEXT_ACTION_WAITING_USER))
        self.assertIn("Next action: waiting_user", text)
        self.assertIn("Tell the user why the task is waiting", text)
        self.assertIn("wake " + HINT_TASK_ID + " --resume", text)
        self.assertIn("finish " + HINT_TASK_ID + " cancel", text)

    def test_hint_ready_to_finish_cancel_branch(self):
        base_text = render_entry(
            entry(recovery.NEXT_ACTION_READY_TO_FINISH))
        self.assertIn("Next action: ready_to_finish", base_text)
        self.assertIn("Hint: Run `finish " + HINT_TASK_ID + " complete`.",
                      base_text)
        cancel_text = render_entry(
            entry(recovery.NEXT_ACTION_READY_TO_FINISH,
                  cancel_requested=True))
        self.assertIn(
            "Hint: " + recovery.ACTION_HINT_READY_TO_FINISH_CANCEL.replace(
                "<task_id>", HINT_TASK_ID), cancel_text)

    def test_hint_terminal_substitutes_status(self):
        text = render_entry(entry(recovery.NEXT_ACTION_TERMINAL,
                                  status="completed"))
        self.assertIn("Next action: terminal", text)
        self.assertIn("The task already ended (completed)", text)
        self.assertIn("nothing to do.", text)

    def test_every_next_action_renders_a_hint(self):
        # NEXT_ACTIONS 恰十一值逐一渲染：每个动作都有提示行（Hint: 前缀）
        for action in recovery.NEXT_ACTIONS:
            text = render_entry(entry(action))
            self.assertIn("Next action: %s" % action, text)
            self.assertIn("Hint: ", text)

    def test_needs_migration_line_verbatim(self):
        # NOTE 行逐字锚定（规格文本）+ 截断规则共用
        summary = {"tasks": [], "corrupt": [],
                   "needs_migration": ["rec-legacy-1", "rec-legacy-2"],
                   "orphaned": []}
        text = recovery.render_resume_context(summary)
        self.assertEqual(
            text,
            "\n".join([
                recovery.RESUME_HEADER,
                "NOTE: 2 ledger(s) from an earlier version are read-only"
                " until migrated (rec-legacy-1, rec-legacy-2); see the"
                " task directories under .glm-conductor/tasks/",
            ]))

    def test_orphaned_line_verbatim(self):
        # WARNING 行逐字锚定（规格文本）
        summary = {"tasks": [], "corrupt": [], "needs_migration": [],
                   "orphaned": ["zz-orph-1"]}
        text = recovery.render_resume_context(summary)
        self.assertEqual(
            text,
            "\n".join([
                recovery.RESUME_HEADER,
                "WARNING: 1 task directory/directories without state.json"
                " (zz-orph-1)",
            ]))

    def test_bucket_lines_truncate_beyond_five(self):
        # 三个桶行同一截断规则：超 5 个目录名 → 前 5 个 + "+N more"
        names = ["zz-%02d" % i for i in range(7)]
        summary = {"tasks": [], "corrupt": names,
                   "needs_migration": names, "orphaned": names}
        text = recovery.render_resume_context(summary)
        for template in (recovery.CORRUPT_WARNING_LINE_TEMPLATE,
                         recovery.NEEDS_MIGRATION_NOTE_LINE_TEMPLATE,
                         recovery.ORPHANED_WARNING_LINE_TEMPLATE):
            expected = template % (7, ", ".join(names[:5]), ", +2 more")
            self.assertIn(expected, text)
        self.assertNotIn("zz-05", text)
        self.assertNotIn("zz-06", text)

    def test_single_bucket_line_still_renders(self):
        # 三桶单独有内容时仍有输出（异常盘面不得在恢复面静默消失）
        for key in ("corrupt", "needs_migration", "orphaned"):
            summary = {"tasks": [], "corrupt": [], "needs_migration": [],
                       "orphaned": []}
            summary[key] = ["rec-x"]
            text = recovery.render_resume_context(summary)
            self.assertNotEqual(text, "")
            self.assertTrue(text.startswith(recovery.RESUME_HEADER))
            self.assertIn("rec-x", text)

    def test_all_empty_renders_empty_string(self):
        # 四桶全空 → ""；非 dict → ""
        self.assertEqual(recovery.render_resume_context(
            {"tasks": [], "corrupt": [], "needs_migration": [],
             "orphaned": []}), "")
        self.assertEqual(recovery.render_resume_context(None), "")
        self.assertEqual(recovery.render_resume_context(42), "")

    def test_full_pipeline_ready_to_finish_hint(self):
        # 盘面 → 摘要 → 渲染整链：ship 且交付一致 → ready_to_finish 提示
        self.start("rec-pipe-1a", batches=[
            make_batch(1, submit="accepted", run=make_run())],
            validation=make_validation("passed", delivery_head=HEAD_A),
            review=make_review("ship", delivery_head=HEAD_A))
        text = self.render()
        self.assertIn("Next action: ready_to_finish", text)
        self.assertIn("Hint: Run `finish rec-pipe-1a complete`.", text)

    def test_full_pipeline_cancel_requested_hint(self):
        # 盘面 → 摘要 → 渲染整链：取消已请求（验收缺失）→
        # ready_to_finish + 取消提示（不再指向验收 / 终审）
        self.start("rec-pipe-3c", batches=[
            make_batch(1, submit="accepted", run=make_run())],
            cancel={"requested_at": TS, "confirmed_at": None})
        text = self.render()
        self.assertIn("Next action: ready_to_finish", text)
        self.assertIn(
            "Hint: " + recovery.ACTION_HINT_READY_TO_FINISH_CANCEL.replace(
                "<task_id>", "rec-pipe-3c"), text)
        self.assertNotIn("await_accept", text)
        self.assertNotIn("await_review", text)

    def test_full_pipeline_legacy_only_still_renders_note(self):
        # 只有旧账本盘面 → 无任务小节，但 NOTE 行仍输出
        self.write_state("rec-legacy-pipe", {
            "task_id": "rec-legacy-pipe", "status": "active"})
        text = self.render()
        self.assertIn("NOTE: 1 ledger(s) from an earlier version", text)
        self.assertIn("rec-legacy-pipe", text)
        self.assertNotIn("Task: ", text)

    def test_full_pipeline_await_submit_reserved_hint(self):
        # 盘面 → 渲染整链：已预约未提交 → 分叉提示引用批 1
        self.start("rec-pipe-2b", batches=[
            make_batch(1, reservation="reserved")])
        text = self.render()
        self.assertIn("Next action: await_submit", text)
        self.assertIn("Batch 1 is reserved but not submitted", text)
        self.assertIn("reserve rec-pipe-2b --batch 1 --release", text)


class TestCancelAwareHints(TempRepoCase):
    """取消已请求时四个 run 事实值的取消版提示（守卫与下一步文本一致）。

    next_action 值不变（十一值词汇冻结）；带取消请求的条目 Hint 换成
    与守卫 cancel 拦截同口径的取消版模板；无取消请求时既有提示不变
    （TestRender 的既有用例逐字锚定，必须原样通过）。
    """

    def test_cancel_running_hint(self):
        # 取消已请求未确认 + 在途 run → next_action 仍是 running，Hint
        # 是取消版（停 run → result 登记 → finish cancel，口径沿守卫）
        self.start("rec-cancel-run-1a", batches=[
            make_batch(1, run=make_run(run_state="running"))],
            cancel={"requested_at": TS, "confirmed_at": None})
        text = self.render()
        self.assertIn("Next action: running", text)
        expected = recovery.ACTION_HINT_CANCEL_IN_FLIGHT.replace(
            "<task_id>", "rec-cancel-run-1a").replace("<k>", "1")
        self.assertIn("Hint: " + expected, text)
        # 旧的无取消提示不再出现
        self.assertNotIn("the turn can end while waiting", text)
        self.assertNotIn("validate rec-cancel-run-1a passed", text)

    def test_cancel_unknown_hint(self):
        # 取消已请求 + 无状态事实的 run → next_action 仍是 unknown，
        # Hint 是取消版（<run_id> / <s> 保持占位字面量，与既有 unknown
        # 提示同一口径）
        self.start("rec-cancel-unk-2b", batches=[
            make_batch(1, run=make_run("run-1", "unknown"))],
            cancel={"requested_at": TS, "confirmed_at": None})
        text = self.render()
        self.assertIn("Next action: unknown", text)
        expected = recovery.ACTION_HINT_CANCEL_UNKNOWN.replace(
            "<task_id>", "rec-cancel-unk-2b").replace("<k>", "1")
        self.assertIn("Hint: " + expected, text)
        self.assertNotIn("do not assume", text)

    def test_cancel_verify_submit_hint(self):
        # 取消已请求 + 提交结果未知 → next_action 仍是 verify_submit，
        # Hint 是取消版（never re-submit 口径沿守卫的 cancel 分支）
        self.start("rec-cancel-sub-3c", batches=[
            make_batch(1, submit="unknown")],
            cancel={"requested_at": TS, "confirmed_at": None})
        text = self.render()
        self.assertIn("Next action: verify_submit", text)
        expected = recovery.ACTION_HINT_CANCEL_SUBMIT_UNKNOWN.replace(
            "<task_id>", "rec-cancel-sub-3c").replace("<k>", "1")
        self.assertIn("Hint: " + expected, text)
        self.assertNotIn("do not re-submit", text)

    def test_cancel_await_submit_reserved_release_hint(self):
        # 取消已请求 + 已预约未提交 → next_action 仍是 await_submit，
        # Hint 是取消版释放指引（口径沿守卫 cancel 的 reserved-not-
        # submitted 分支：显式释放）
        self.start("rec-cancel-res-4d", batches=[
            make_batch(1, reservation="reserved")],
            cancel={"requested_at": TS, "confirmed_at": None})
        text = self.render()
        self.assertIn("Next action: await_submit", text)
        expected = recovery.ACTION_HINT_CANCEL_AWAIT_SUBMIT.replace(
            "<task_id>", "rec-cancel-res-4d").replace("<k>", "1")
        self.assertIn("Hint: " + expected, text)
        # 旧的无取消提交指引不再出现
        self.assertNotIn("CreateWorkflow", text)

    def test_cancel_await_submit_no_batches_ready_to_finish_hint(self):
        # 取消已请求 + 从未提交过 run（无任何批次）→ next_action 仍是
        # await_submit（第 7 步先于取消短路），Hint 复用 ready_to_
        # finish 的取消收尾模板（无批次、无预约 → 唯一该做的是收尾）
        self.start("rec-cancel-nob-5e", batches=[],
                   cancel={"requested_at": TS, "confirmed_at": None})
        text = self.render()
        self.assertIn("Next action: await_submit", text)
        expected = recovery.ACTION_HINT_READY_TO_FINISH_CANCEL.replace(
            "<task_id>", "rec-cancel-nob-5e")
        self.assertIn("Hint: " + expected, text)


if __name__ == "__main__":
    unittest.main()
