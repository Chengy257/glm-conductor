#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""runtime.recovery v3 恢复摘要测试。

运行：
    cd <repo_root> && PYTHONUTF8=1 python3 -m unittest tests.test_recovery -v

覆盖：
    - build_recovery_summary：空账本 → 两空列表且 render 返回空串；
      条目恰十五键；多任务按 task_id 排序；损坏 state.json 进
      corrupt 桶；终态任务不出现；
    - next_action：六条分支各有正例（R1 §7 新增 wait）；wait 分支覆
      盖「最后一次 run 晚于验收」与「有 run 无验收记录」；终审面按
      裁决分流（fix-first / rethink → implement，pending / 无裁决 →
      final_review，Q2 裁决分流）；
    - last_run_after_validation：无 run → False；有 run 且未验收 →
      True；验收晚于最后一次 run → False；验收后又 launch → True；
      recorded_at 不是合法 ISO → False；
    - render_resume_context：首行头部逐字；任务段含任务 id、下一步
      动作与对应操作提示（<task_id> 已替换）；corrupt 非空 → 单行
      WARNING；无内容 → ""；非 dict → ""。

全部离线：状态 fixture 经 sys.path 接插件根后用 v3 runtime 正门构
造（task.start_task 造任务；受控时间戳经 state.update_task_state 事
务改写 workflow_runs / validation / review 的 recorded_at——
recorded_at 只受 schema「非空 str」约束，不受格式校验）。仅 Python 3
标准库（unittest + tempfile），零第三方依赖。
"""

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "plugins" / "glm-conductor"))

from runtime import recovery, state, task  # noqa: E402

WORKER_MODEL = "account:team-a/GLM-5.3-Flash"
CHANGE_ID = "sha256:" + "0" * 64

T0 = "2026-01-01T00:00:00+00:00"
T1 = "2026-01-02T00:00:00+00:00"
T2 = "2026-01-03T00:00:00+00:00"
T_BAD = "not-a-timestamp"

ENTRY_KEYS = {
    "task_id", "goal", "status", "assure", "final_review", "runs",
    "last_run_id", "last_run_recorded_at", "validation_status",
    "validation_recorded_at", "review_verdict", "review_round",
    "fix_rounds", "resume", "next_action",
}


class TempRepoCase(unittest.TestCase):
    """每测试隔离的临时仓库根与任务装置。"""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.repo = self._tmp.name

    # —— 装置助手 ——

    def start(self, task_id, goal="v3 恢复摘要测试目标"):
        """正门启动一个活动任务（discover_tasks 的 active 桶必收）。"""
        return task.start_task(
            self.repo, task_id, goal, [], {"worker_model": WORKER_MODEL})

    def launch_at(self, task_id, run_id, recorded_at):
        """受控时间戳追加一条实施 run 记账（经状态事务落盘）。"""
        def mutate(current):
            current["workflow_runs"].append({
                "run_id": run_id,
                "kind": "implement",
                "resumed_from": None,
                "recorded_at": recorded_at,
            })
            return current
        return state.update_task_state(self.repo, task_id, mutate)

    def validate_at(self, task_id, status, recorded_at):
        """受控时间戳写任务级 validation 记录（经状态事务落盘）。"""
        def mutate(current):
            current["validation"] = {
                "status": status,
                "change_id": CHANGE_ID,
                "summary": None,
                "commands": None,
                "recorded_at": recorded_at,
            }
            return current
        return state.update_task_state(self.repo, task_id, mutate)

    def review_at(self, task_id, verdict, round_value):
        """受控 round 写任务级 review 记录（经状态事务落盘）。"""
        def mutate(current):
            current["review"] = {
                "reviewer": "glm-reviewer",
                "verdict": verdict,
                "change_id": CHANGE_ID,
                "findings": None,
                "round": round_value,
            }
            return current
        return state.update_task_state(self.repo, task_id, mutate)

    def wait_user(self, task_id):
        """把任务迁入 waiting_user（task.set_status 正门）。"""
        return task.set_status(self.repo, task_id, "waiting_user")

    def entry_of(self, task_id):
        """build_recovery_summary 里取指定任务的条目（唯一命中）。"""
        summary = recovery.build_recovery_summary(self.repo)
        matches = [item for item in summary["tasks"]
                   if item["task_id"] == task_id]
        self.assertEqual(len(matches), 1)
        return matches[0]


def write_raw_state(repo_root, task_id, raw_text):
    """绕过 save_state 直接落盘原始字节（构造损坏盘面用）。"""
    path = state.state_path(repo_root, task_id)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(raw_text.encode("utf-8"))
    return path


def parse_single_line_json(text):
    """把 stdout 按单行 JSON 解析并返回 dict。"""
    stripped = text.strip()
    if "\n" in stripped:
        raise AssertionError("stdout is not a single-line JSON: %r" % text)
    return json.loads(stripped)


# —— 1. 空账本 ——

class TestEmptyLedger(TempRepoCase):

    def test_empty_repo_yields_empty_summary_and_silent_render(self):
        summary = recovery.build_recovery_summary(self.repo)
        self.assertEqual(summary, {"tasks": [], "corrupt": []})
        self.assertEqual(recovery.render_resume_context(summary), "")

    def test_terminal_only_repo_yields_empty_summary(self):
        self.start("rec-done-6f")
        task.complete(self.repo, "rec-done-6f")
        summary = recovery.build_recovery_summary(self.repo)
        self.assertEqual(summary, {"tasks": [], "corrupt": []})
        self.assertEqual(recovery.render_resume_context(summary), "")

    def test_non_dict_summary_renders_empty(self):
        self.assertEqual(recovery.render_resume_context(None), "")
        self.assertEqual(recovery.render_resume_context({}), "")


# —— 2. next_action 六条分支（R1 §7：新增 wait） ——

class TestNextAction(TempRepoCase):

    def test_waiting_user_branch(self):
        self.start("rec-wait-1a")
        self.wait_user("rec-wait-1a")
        loaded = state.load_state(self.repo, "rec-wait-1a")
        self.assertEqual(recovery.next_action(loaded),
                         recovery.NEXT_ACTION_WAITING_USER)

    def test_implement_branch_when_no_runs(self):
        self.start("rec-impl-2b")
        loaded = state.load_state(self.repo, "rec-impl-2b")
        self.assertEqual(recovery.next_action(loaded),
                         recovery.NEXT_ACTION_IMPLEMENT)

    def test_wait_branch_when_no_validation_recorded(self):
        # 有 run 但验收未记录（recorded_at 为 None）→ 实施已越过验收
        # 记录 → wait（R1 §7 判定顺序第 2 条先于 validate 分支）
        self.start("rec-val-3c")
        self.launch_at("rec-val-3c", "run-1", T0)
        loaded = state.load_state(self.repo, "rec-val-3c")
        self.assertEqual(recovery.next_action(loaded),
                         recovery.NEXT_ACTION_WAIT)

    def test_validate_branch_when_validation_failed(self):
        # 验收已记录且晚于最后一次 run，但 status 为 failed → validate
        self.start("rec-val-4d")
        self.launch_at("rec-val-4d", "run-1", T0)
        self.validate_at("rec-val-4d", "failed", T1)
        loaded = state.load_state(self.repo, "rec-val-4d")
        self.assertEqual(recovery.next_action(loaded),
                         recovery.NEXT_ACTION_VALIDATE)

    def test_wait_branch_when_run_launched_after_validation(self):
        self.start("rec-relaunch-4d")
        self.launch_at("rec-relaunch-4d", "run-1", T0)
        self.validate_at("rec-relaunch-4d", "passed", T1)
        # 验收后又启动了 run（末次 run 晚于验收）→ wait，不是 validate
        self.launch_at("rec-relaunch-4d", "run-2", T2)
        loaded = state.load_state(self.repo, "rec-relaunch-4d")
        self.assertEqual(recovery.next_action(loaded),
                         recovery.NEXT_ACTION_WAIT)

    def test_final_review_branch_without_ship(self):
        self.start("rec-final-5e")
        self.launch_at("rec-final-5e", "run-1", T0)
        self.validate_at("rec-final-5e", "passed", T1)
        loaded = state.load_state(self.repo, "rec-final-5e")
        # 验收新鲜但无 ship 终审（verdict=None）→ final_review
        self.assertEqual(recovery.next_action(loaded),
                         recovery.NEXT_ACTION_FINAL_REVIEW)

    def test_final_review_branch_when_round_mismatch(self):
        self.start("rec-round-6f")
        self.launch_at("rec-round-6f", "run-1", T0)
        self.validate_at("rec-round-6f", "passed", T1)
        # ship 但 round(1) != fix_rounds(0)：轮次不一致同样先回终审面
        # （fix-first / rethink 裁决的 implement 分流见下面两个用例）
        self.review_at("rec-round-6f", "ship", 1)
        loaded = state.load_state(self.repo, "rec-round-6f")
        self.assertEqual(recovery.next_action(loaded),
                         recovery.NEXT_ACTION_FINAL_REVIEW)

    def test_final_review_branch_when_review_pending(self):
        self.start("rec-pend-8j")
        self.launch_at("rec-pend-8j", "run-1", T0)
        self.validate_at("rec-pend-8j", "passed", T1)
        # pending：终审进行中，仍是终审面（等结果），不回实施面
        self.review_at("rec-pend-8j", "pending", 0)
        loaded = state.load_state(self.repo, "rec-pend-8j")
        self.assertEqual(recovery.next_action(loaded),
                         recovery.NEXT_ACTION_FINAL_REVIEW)

    def test_implement_branch_when_review_fix_first(self):
        self.start("rec-fix-9i")
        self.launch_at("rec-fix-9i", "run-1", T0)
        self.validate_at("rec-fix-9i", "passed", T1)
        # fix-first：裁决后回实施面（先写修复块走新工作流），不再指
        # 向终审面（在未修复代码上重派终审只会多计一轮 fix_rounds）
        self.review_at("rec-fix-9i", "fix-first", 0)
        loaded = state.load_state(self.repo, "rec-fix-9i")
        self.assertEqual(recovery.next_action(loaded),
                         recovery.NEXT_ACTION_IMPLEMENT)

    def test_implement_branch_when_review_rethink(self):
        self.start("rec-reth-ak")
        self.launch_at("rec-reth-ak", "run-1", T0)
        self.validate_at("rec-reth-ak", "passed", T1)
        # rethink：裁决后回实施面（重写块规格走新工作流）
        self.review_at("rec-reth-ak", "rethink", 0)
        loaded = state.load_state(self.repo, "rec-reth-ak")
        self.assertEqual(recovery.next_action(loaded),
                         recovery.NEXT_ACTION_IMPLEMENT)

    def test_finish_branch_with_fresh_ship_review(self):
        self.start("rec-finish-7g")
        self.launch_at("rec-finish-7g", "run-1", T0)
        self.validate_at("rec-finish-7g", "passed", T1)
        self.review_at("rec-finish-7g", "ship", 0)
        loaded = state.load_state(self.repo, "rec-finish-7g")
        # ship 且 round == fix_rounds(0) → finish
        self.assertEqual(recovery.next_action(loaded),
                         recovery.NEXT_ACTION_FINISH)

    def test_finish_branch_without_final_review(self):
        self.start("rec-nofin-8h")
        self.launch_at("rec-nofin-8h", "run-1", T0)
        self.validate_at("rec-nofin-8h", "passed", T1)
        def mutate(current):
            current["final_review"] = False
            return current
        state.update_task_state(self.repo, "rec-nofin-8h", mutate)
        loaded = state.load_state(self.repo, "rec-nofin-8h")
        # final_review=False：无独立终审义务，验收新鲜 → finish
        self.assertEqual(recovery.next_action(loaded),
                         recovery.NEXT_ACTION_FINISH)


# —— 3. last_run_after_validation ——

class TestLastRunAfterValidation(TempRepoCase):

    def test_no_runs_is_false(self):
        self.start("rec-norun-9i")
        loaded = state.load_state(self.repo, "rec-norun-9i")
        self.assertIs(recovery.last_run_after_validation(loaded), False)

    def test_runs_without_validation_is_true(self):
        self.start("rec-unval-ak")
        self.launch_at("rec-unval-ak", "run-1", T0)
        loaded = state.load_state(self.repo, "rec-unval-ak")
        self.assertIs(recovery.last_run_after_validation(loaded), True)

    def test_validation_newer_than_last_run_is_false(self):
        self.start("rec-fresh-al")
        self.launch_at("rec-fresh-al", "run-1", T0)
        self.validate_at("rec-fresh-al", "passed", T1)
        loaded = state.load_state(self.repo, "rec-fresh-al")
        self.assertIs(recovery.last_run_after_validation(loaded), False)

    def test_new_run_after_validation_is_true(self):
        self.start("rec-relaunch-am")
        self.launch_at("rec-relaunch-am", "run-1", T0)
        self.validate_at("rec-relaunch-am", "passed", T1)
        self.launch_at("rec-relaunch-am", "run-2", T2)
        loaded = state.load_state(self.repo, "rec-relaunch-am")
        self.assertIs(recovery.last_run_after_validation(loaded), True)

    def test_bad_recorded_at_is_false(self):
        self.start("rec-badts-an")
        self.launch_at("rec-badts-an", "run-1", T_BAD)
        self.validate_at("rec-badts-an", "passed", T1)
        loaded = state.load_state(self.repo, "rec-badts-an")
        self.assertIs(recovery.last_run_after_validation(loaded), False)

    def test_z_suffix_timestamps_compare_as_datetimes(self):
        self.start("rec-zts-ao")
        self.launch_at("rec-zts-ao", "run-1", "2026-01-02T00:00:00Z")
        self.validate_at("rec-zts-ao", "passed",
                         "2026-01-02T00:00:00+00:00")
        loaded = state.load_state(self.repo, "rec-zts-ao")
        # 同一时刻（Z 与 +00:00 等价）：不晚于 → False
        self.assertIs(recovery.last_run_after_validation(loaded), False)


# —— 4. build_recovery_summary 条目形状 ——

class TestSummaryShape(TempRepoCase):

    def test_entry_keys_are_frozen_fifteen(self):
        self.start("rec-shape-1a")
        self.launch_at("rec-shape-1a", "run-1", T0)
        self.validate_at("rec-shape-1a", "passed", T1)
        self.review_at("rec-shape-1a", "ship", 0)
        entry = self.entry_of("rec-shape-1a")
        self.assertEqual(set(entry.keys()), ENTRY_KEYS)
        self.assertEqual(entry["status"], "active")
        self.assertEqual(entry["assure"], "standard")
        self.assertIs(entry["final_review"], True)
        self.assertEqual(entry["runs"], 1)
        self.assertEqual(entry["last_run_id"], "run-1")
        self.assertEqual(entry["last_run_recorded_at"], T0)
        self.assertEqual(entry["validation_status"], "passed")
        self.assertEqual(entry["validation_recorded_at"], T1)
        self.assertEqual(entry["review_verdict"], "ship")
        self.assertEqual(entry["review_round"], 0)
        self.assertEqual(entry["fix_rounds"], 0)
        self.assertEqual(entry["resume"]["mode"], "manual")
        self.assertEqual(entry["next_action"],
                         recovery.NEXT_ACTION_FINISH)

    def test_empty_ledger_entry_defaults(self):
        self.start("rec-empty-2b")
        entry = self.entry_of("rec-empty-2b")
        self.assertEqual(entry["runs"], 0)
        self.assertIsNone(entry["last_run_id"])
        self.assertIsNone(entry["last_run_recorded_at"])
        self.assertIsNone(entry["validation_status"])
        self.assertIsNone(entry["validation_recorded_at"])
        self.assertIsNone(entry["review_verdict"])
        self.assertIsNone(entry["review_round"])
        self.assertEqual(entry["next_action"],
                         recovery.NEXT_ACTION_IMPLEMENT)

    def test_waiting_user_task_entry(self):
        self.start("rec-wait-3c")
        self.wait_user("rec-wait-3c")
        entry = self.entry_of("rec-wait-3c")
        self.assertEqual(entry["status"], "waiting_user")
        self.assertEqual(entry["next_action"],
                         recovery.NEXT_ACTION_WAITING_USER)

    def test_tasks_sorted_by_task_id(self):
        self.start("rec-b-4d")
        self.start("rec-a-5e")
        self.start("rec-c-6f")
        summary = recovery.build_recovery_summary(self.repo)
        self.assertEqual([entry["task_id"] for entry in summary["tasks"]],
                         ["rec-a-5e", "rec-b-4d", "rec-c-6f"])

    def test_corrupt_state_listed_in_corrupt_bucket(self):
        write_raw_state(self.repo, "rec-corrupt-7g", "{not-json")
        summary = recovery.build_recovery_summary(self.repo)
        self.assertEqual(summary["corrupt"], ["rec-corrupt-7g"])
        self.assertEqual(summary["tasks"], [])

    def test_task_corrupting_between_scan_and_load_is_skipped(self):
        # 扫描与读取之间损坏 / 被移除（load_state 抛 OSError）→ 跳过
        # 该任务不中断整体发现（宁可少报也不炸恢复路径）
        self.start("rec-skip-8h")
        from unittest import mock
        real_load = state.load_state

        calls = {"count": 0}

        def flaky_load(repo_root, name):
            # 恰在第二次读取（build_recovery_summary 的重读）时损坏：
            # discover_tasks 首读成功入 active 桶，重读抛 OSError
            if name == "rec-skip-8h":
                calls["count"] += 1
                if calls["count"] >= 2:
                    raise OSError("unreadable mid-scan")
            return real_load(repo_root, name)
        with mock.patch.object(state, "load_state", flaky_load):
            summary = recovery.build_recovery_summary(self.repo)
        self.assertEqual(summary["tasks"], [])
        self.assertEqual(summary["corrupt"], [])


# —— 5. render_resume_context ——

class TestRender(TempRepoCase):

    def test_section_contains_task_id_action_and_hint(self):
        self.start("rec-render-1a")
        text = recovery.render_resume_context(
            recovery.build_recovery_summary(self.repo))
        self.assertTrue(text.startswith(recovery.RESUME_HEADER))
        self.assertIn("Task: rec-render-1a", text)
        self.assertIn("Goal: v3 恢复摘要测试目标", text)
        self.assertIn("Status: active", text)
        self.assertIn("Next action: implement", text)
        self.assertIn("Hint: Finish the block spec, then `compile` "
                      "and `launch`.", text)

    def test_validate_hint_failed_status_goes_back_to_implementation(self):
        # S1 §7：验收失败 → 回实施面提示（逐字模板，<task_id> 已替换）
        self.start("rec-hint-2b")
        self.launch_at("rec-hint-2b", "run-1", T0)
        self.validate_at("rec-hint-2b", "failed", T1)
        text = recovery.render_resume_context(
            recovery.build_recovery_summary(self.repo))
        self.assertIn("Next action: validate", text)
        self.assertIn(
            "Hint: Validation failed: write fix blocks and go back to "
            "implementation, or re-run the verification and validate "
            "rec-hint-2b passed.", text)

    def test_validate_hint_without_record_keeps_existing_text(self):
        # 未记录（validation.status 为 None）→ 保持现有原文
        self.start("rec-hint-2c")
        self.launch_at("rec-hint-2c", "run-1", T0)

        def mutate(current):
            current["validation"] = {
                "status": None,
                "change_id": None,
                "summary": None,
                "commands": None,
                "recorded_at": T1,
            }
            return current
        state.update_task_state(self.repo, "rec-hint-2c", mutate)
        text = recovery.render_resume_context(
            recovery.build_recovery_summary(self.repo))
        self.assertIn("Next action: validate", text)
        self.assertIn("Hint: Inspect the full diff, re-run verification, "
                      "then `validate rec-hint-2c passed`.", text)

    def test_wait_hint_substitutes_task_id(self):
        # R1 §7：wait 提示逐字契约（<task_id> 已替换）
        self.start("rec-wait-run-0a")
        self.launch_at("rec-wait-run-0a", "run-1", T0)
        text = recovery.render_resume_context(
            recovery.build_recovery_summary(self.repo))
        self.assertIn("Next action: wait", text)
        self.assertIn(
            "Hint: A workflow run is in flight or has just finished: "
            "check it with GetWorkflowRun; when it has completed, read "
            "the full diff, re-run the verification, then validate "
            "rec-wait-run-0a passed.", text)

    def test_waiting_user_hint_substitutes_task_id_twice(self):
        self.start("rec-wait-3c")
        self.wait_user("rec-wait-3c")
        text = recovery.render_resume_context(
            recovery.build_recovery_summary(self.repo))
        self.assertIn("Next action: waiting_user", text)
        self.assertIn("Hint: Tell the user why the task is waiting; "
                      "on their go-ahead run `wake rec-wait-3c --resume` "
                      "or `finish rec-wait-3c cancel`.", text)

    def test_final_review_hint_substitutes_task_id(self):
        self.start("rec-rev-4d")
        self.launch_at("rec-rev-4d", "run-1", T0)
        self.validate_at("rec-rev-4d", "passed", T1)
        text = recovery.render_resume_context(
            recovery.build_recovery_summary(self.repo))
        self.assertIn("Next action: final_review", text)
        self.assertIn("Hint: Dispatch `glm-reviewer` once for the final "
                      "review, then `review rec-rev-4d <reviewer> "
                      "<verdict>`.", text)

    def test_final_review_hint_pending_in_flight(self):
        # S1 §7：终审进行中（review.verdict == "pending"）→ 终审进行中
        # 提示（逐字模板，<task_id> 已替换；<reviewer> <verdict> 字面保留）
        self.start("rec-rev-5e")
        self.launch_at("rec-rev-5e", "run-1", T0)
        self.validate_at("rec-rev-5e", "passed", T1)
        self.review_at("rec-rev-5e", "pending", 0)
        text = recovery.render_resume_context(
            recovery.build_recovery_summary(self.repo))
        self.assertIn("Next action: final_review", text)
        self.assertIn(
            "Hint: The final review is in flight: wait for its result, "
            "then record it with review rec-rev-5e <reviewer> <verdict>.",
            text)

    def test_implement_hint_fix_first_verbatim(self):
        # fix-first 裁决 → implement + 修复面专提示（逐字：模板不带
        # <task_id> 占位，渲染层直接使用；常量本身与规格文本逐字一致）
        self.assertEqual(
            recovery.ACTION_HINT_FIX_FIRST_TEMPLATE,
            "The final review was fix-first: write the fix blocks, hand "
            "them to a new workflow, accept again, then dispatch a new "
            "glm-reviewer.")
        self.start("rec-hint-fix-bk")
        self.launch_at("rec-hint-fix-bk", "run-1", T0)
        self.validate_at("rec-hint-fix-bk", "passed", T1)
        self.review_at("rec-hint-fix-bk", "fix-first", 0)
        text = recovery.render_resume_context(
            recovery.build_recovery_summary(self.repo))
        self.assertIn("Next action: implement", text)
        self.assertIn(
            "Hint: " + recovery.ACTION_HINT_FIX_FIRST_TEMPLATE, text)

    def test_implement_hint_rethink_verbatim(self):
        # rethink 裁决 → implement + 回分析面专提示（逐字，无占位）
        self.assertEqual(
            recovery.ACTION_HINT_RETHINK_TEMPLATE,
            "The final review was rethink: go back to analysis, write "
            "new block specs and hand them to a workflow.")
        self.start("rec-hint-reth-cl")
        self.launch_at("rec-hint-reth-cl", "run-1", T0)
        self.validate_at("rec-hint-reth-cl", "passed", T1)
        self.review_at("rec-hint-reth-cl", "rethink", 0)
        text = recovery.render_resume_context(
            recovery.build_recovery_summary(self.repo))
        self.assertIn("Next action: implement", text)
        self.assertIn(
            "Hint: " + recovery.ACTION_HINT_RETHINK_TEMPLATE, text)

    def test_finish_hint_substitutes_task_id(self):
        self.start("rec-fin-5e")
        self.launch_at("rec-fin-5e", "run-1", T0)
        self.validate_at("rec-fin-5e", "passed", T1)
        self.review_at("rec-fin-5e", "ship", 0)
        text = recovery.render_resume_context(
            recovery.build_recovery_summary(self.repo))
        self.assertIn("Next action: finish", text)
        self.assertIn("Hint: Run `finish rec-fin-5e complete`.", text)

    def test_multiple_tasks_each_get_a_section(self):
        self.start("rec-two-6f")
        self.start("rec-one-7g")
        text = recovery.render_resume_context(
            recovery.build_recovery_summary(self.repo))
        self.assertEqual(text.count("Task: "), 2)
        self.assertEqual(text.count("Hint: "), 2)
        self.assertEqual(text.count("Next action: "), 2)

    def test_corrupt_only_summary_still_warns(self):
        write_raw_state(self.repo, "rec-corrupt-8h", "{not-json")
        text = recovery.render_resume_context(
            recovery.build_recovery_summary(self.repo))
        lines = text.split("\n")
        self.assertEqual(lines[0], recovery.RESUME_HEADER)
        warning_lines = [line for line in lines
                         if line.startswith("WARNING")]
        self.assertEqual(len(warning_lines), 1)
        self.assertIn("rec-corrupt-8h", warning_lines[0])

    def test_corrupt_line_truncates_names_beyond_five(self):
        for index in range(7):
            write_raw_state(self.repo, "rec-coro-%02d" % index,
                            "{not-json")
        text = recovery.render_resume_context(
            recovery.build_recovery_summary(self.repo))
        warning_lines = [line for line in text.split("\n")
                         if line.startswith("WARNING")]
        self.assertEqual(len(warning_lines), 1)
        self.assertIn("+2 more", warning_lines[0])
        self.assertIn("rec-coro-04", warning_lines[0])
        self.assertNotIn("rec-coro-05", warning_lines[0])


# —— 6. hooks.session_start 集成（子进程直调） ——

SESSION_START = (Path(__file__).resolve().parents[1]
                 / "plugins/glm-conductor/hooks/session_start.py")


def run_hook(stdin_text, project_dir):
    """以子进程运行 session_start.py，返回 CompletedProcess。

    显式 UTF-8 解码 + errors="replace"；ZCODE_PROJECT_DIR 指向被检仓
    库；GLM_CONDUCTOR_HOME 注入一次性空目录（隔离本机用户级状态）。
    """
    with tempfile.TemporaryDirectory(prefix="gc-recovery-v3-home-") as home:
        return subprocess.run(
            [sys.executable, str(SESSION_START)],
            input=stdin_text, text=True, capture_output=True,
            encoding="utf-8", errors="replace",
            env=dict(os.environ, ZCODE_PROJECT_DIR=str(project_dir),
                     **{"GLM_CONDUCTOR_HOME": home}))


class TestSessionStartHook(TempRepoCase):
    """恢复渲染路径经钩子进程的端到端契约（与纯 recovery 渲染逐字节一致）。"""

    def test_empty_repo_silent(self):
        result = run_hook("{}", self.repo)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, "")
        self.assertEqual(result.stderr, "")

    def test_terminal_only_silent(self):
        self.start("rec-done-9i")
        task.complete(self.repo, "rec-done-9i")
        result = run_hook("{}", self.repo)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, "")
        self.assertEqual(result.stderr, "")

    def test_active_task_injects_single_line_json(self):
        self.start("rec-hook-ak")
        self.launch_at("rec-hook-ak", "run-1", T0)
        result = run_hook('{"stub": true}', self.repo)
        self.assertEqual(result.returncode, 0, result.stderr)
        payload = parse_single_line_json(result.stdout)
        self.assertEqual(sorted(payload.keys()), ["hookSpecificOutput"])
        block = payload["hookSpecificOutput"]
        self.assertEqual(sorted(block.keys()),
                         ["additionalContext", "hookEventName"])
        self.assertEqual(block["hookEventName"], "SessionStart")
        context = block["additionalContext"]
        # 与纯 recovery 渲染逐字节一致（零噪音回归红线）
        self.assertEqual(
            context,
            recovery.render_resume_context(
                recovery.build_recovery_summary(self.repo)))
        self.assertTrue(context.startswith(recovery.RESUME_HEADER))
        self.assertIn("Task: rec-hook-ak", context)
        # 有 run 无验收记录 → wait（R1 §7 判定顺序第 2 条）；钩子输出
        # 与纯 recovery 渲染逐字节一致（上面已断言）
        self.assertIn("Next action: wait", context)


if __name__ == "__main__":
    unittest.main()
