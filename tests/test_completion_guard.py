#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""hooks.stop_gate 完成守卫端到端单元测试（v3.2 合同）。

运行：
    cd <repo_root> && PYTHONUTF8=1 python3 -m unittest tests.test_completion_guard -v

覆盖（v3.2 检查序，经 stop_gate.evaluate_completion 与钩子外壳的端到
端用例；原文件的结构性用例语义保留：守卫冲突、自持预约放行、预约缺
失、越界、验收过期、终审各分支、双仓库根）：
    - evaluate_completion 各失败分支出对应理由（恰好一条英文、可操
      作）：writer_guard（他人持有 → 点名持有者 task_id；活预约批次 +
      守卫缺失 → missing writer reservation 拦截，且该分支排序在 cancel
      之后——M4：取消未确认 + 活预约 + 无持有者 → cancel 理由，守卫
      冲突仍是第一查）、cancel / submit、
      ownership（越界路径逐条列出 + blocks 节点 id）、无 run 拦截、
      validation（缺失 / failed / 未覆盖新批次 / 交付变后过期）、终审
      （final_review=True 无 ship / fix-first / rethink 各用专模板 /
      ship 但交付已变）——检查按序首败即返（顺序锚定）；
    - 实施中放行（in-flight pass）：有 running 的 run → 即使带越界文
      件仍 pass 放行、detail 四键齐备，任务仍 active、守卫仍由本任务
      持有；越界路径由 Stop 外壳在 stderr 一行英文警告（只提示，不拦
      截）；验收后新批次有 run → 先在途放行，run 终结后验收未覆盖该
      批次被拦（取代 v3.1「验收后再 launch 又放行」的语义）；
    - 终审进行中：pending 评审（交付一致）→ pass 放行，任务不动、守
      卫不释放；
    - 全过 → allow + task.complete（completed + 守卫释放 + journal
      task_finished 事件）；final_review=False → 无评审也 allow；零
      run 的任务永不满足完成（无 run 拦截）；
    - 拒绝面：任务缺失 / state.json 损坏 → ValueError；
    - 延续性 hold（continuity，本块新增）：自动续跑任务在途未武装 →
      hold 记录恰形（decision block / check continuity / detail 恰
      {carrier_id, reason, timer} 三键）；
    - hook 外壳（子进程）：无活跃任务静默放行；waiting_user 停泊态放
      行；失败任务 stdout 恰单行 block JSON（状态不变）；全过任务经钩
      子完成 + 守卫释放；corrupt / orphaned 仅 stderr 提示不拦；空串
      / 非法 JSON stdin 容错；
    - 双根完成门：账本根 A ≠ 绑定仓库根 B 时六查全链在 B 看世界、在
      A 记账、收尾把守卫从 B 释放。

全部离线：git fixture 在 tempfile.TemporaryDirectory 内（git init +
首次提交，绝不触碰仓库内真实账本）；环境无 git 可执行时依赖 git 的
用例自动 skipTest。仅 Python 3 标准库，3.7 兼容语法。
"""

import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parents[1]
                       / "plugins" / "glm-conductor"))
sys.path.insert(0, str(Path(__file__).resolve().parents[1]
                       / "plugins" / "glm-conductor" / "hooks"))

from tests import support_v32 as support  # noqa: E402
from runtime import completion, state, task, writer_guard  # noqa: E402
from runtime import config, continuity  # noqa: E402
from runtime.quota import resolver  # noqa: E402
import stop_gate  # noqa: E402

# 理由文案断言与 runtime.completion 模板单源对齐（派生稳定短语，不在
# 测试内复刻运行时文案）。
VALIDATION_STALE_PHRASE = (
    completion.VALIDATION_STALE_REASON_TEMPLATE.split(" — ")[0]
    .split("blocked: ", 1)[1])
REVIEW_STALE_PHRASE = (
    completion.REVIEW_STALE_REASON_TEMPLATE.split(" — ")[0]
    .split("blocked: ", 1)[1])
COMPLETION_GATE_SKIPS_PHRASE = (
    stop_gate.CORRUPT_TASK_WARNING_TEMPLATE.split("; ")[1])

# 被测钩子脚本：仓库根 plugins/glm-conductor/hooks/stop_gate.py
STOP_GATE = (Path(__file__).resolve().parents[1]
             / "plugins/glm-conductor/hooks/stop_gate.py")


def run_gate(stdin_text, project_dir):
    """以子进程运行 stop_gate.py，返回 CompletedProcess。

    text=True + 显式 encoding="utf-8"：钩子按运行时契约恒以 UTF-8 字节
    写 stdout / stderr，父进程必须按 UTF-8 解码；ZCODE_PROJECT_DIR 指
    向被检仓库（钩子据此发现任务），其余环境变量原样继承。
    """
    return subprocess.run(
        [sys.executable, str(STOP_GATE)],
        input=stdin_text, text=True, capture_output=True,
        encoding="utf-8", errors="replace",
        env=dict(os.environ, ZCODE_PROJECT_DIR=str(project_dir)))


class CompletionGuardCase(support.GitRepoCase):
    """每测试隔离的临时 git 仓库 + v3.2 任务装置（继承共享夹具）。"""

    def setUp(self):
        support.GitRepoCase.setUp(self)
        self.tid = "guard-task-a1b2c"

    # —— 装置助手 ——

    def node(self, node_id="build", ownership=None):
        return support.node(node_id, ownership)

    def make_task(self, task_id=None, nodes=None, final_review=True):
        return support.make_task(
            self.repo, task_id or self.tid,
            nodes=nodes if nodes is not None else [self.node()],
            final_review=final_review)

    def run_batch(self, task_id=None, nodes=("build",), run_id="run-1",
                  run_state="completed", blocks=None):
        """compile → reserve → bind → report 一条龙，返回批号。

        blocks 缺省（None）且 run_state == "completed" 时自动上报每块
        complete / passed（B8 合同：passed 验收要求 completed 的 run
        都登记过块结果）。"""
        task_id = task_id or self.tid
        number = support.compile_batch(
            self.repo, task_id, [self.node(n) for n in nodes])
        support.reserve(self.repo, task_id, number)
        support.bind(self.repo, task_id, number, run_id)
        reported = ({n: {"status": "complete", "gate": "passed"}
                     for n in nodes}
                    if (blocks is None and run_state == "completed")
                    else blocks)
        support.report(self.repo, task_id, number, run_id, run_state,
                       blocks=reported)
        return number

    def validated_task(self, run_id="run-1"):
        number = self.run_batch(run_id=run_id, run_state="completed")
        support.validate(self.repo, self.tid, "passed")
        return number

    def evaluate(self, task_id=None):
        """驱动被测入口 stop_gate.evaluate_completion（缺省任务）。"""
        return stop_gate.evaluate_completion(self.repo, task_id or self.tid)

    def events(self, task_id=None):
        return journal_read(self.repo, task_id or self.tid)


def journal_read(repo, task_id):
    """journal.read_events 的模块级转发（import 面收敛）。"""
    from runtime import journal
    return journal.read_events(repo, task_id)


# —— 1. 查 1：writer_guard ——

class TestGuardCheck(CompletionGuardCase):

    def test_guard_held_by_other_blocks_with_holder_id(self):
        """守卫被他人持有 → 阻断并点名持有者 task_id。"""
        self.make_task(final_review=False)
        support.acquire_guard(self.bound_root(self.tid), "other-task")
        result = self.evaluate()
        self.assertEqual(result["decision"], "block")
        self.assertEqual(result["check"], "writer_guard")
        self.assertEqual(result["detail"], {"holder_task_id": "other-task"})
        self.assertIn("other-task", result["reason"])
        # 失败路径零副作用：状态不变、守卫不被误动
        self.assertEqual(self.load(self.tid)["status"], "active")
        self.assertEqual(
            writer_guard.inspect(self.bound_root(self.tid))["task_id"],
            "other-task")
        support.release_guard(self.bound_root(self.tid), "other-task")

    def test_cancel_pending_beats_missing_reservation(self):
        """取消未确认 + 活预约批次 + 守卫缺失 → cancel 分支先于 missing
        writer reservation 分支（M4：取消中的任务不被告知重新拿预约）。"""
        self.make_task(final_review=False)
        number = support.compile_batch(self.repo, self.tid, [self.node()])
        support.reserve(self.repo, self.tid, number)
        support.release_guard(self.bound_root(self.tid), self.tid)
        support.request_cancel(self.repo, self.tid)
        result = self.evaluate()
        self.assertEqual(result["decision"], "block")
        self.assertEqual(result["check"], "cancel")
        self.assertEqual(result["detail"], {"batches": [number]})
        self.assertIn("finish %s cancel" % self.tid, result["reason"])
        self.assertNotIn("missing writer reservation", result["reason"])

    def test_guard_conflict_precedes_cancel_and_missing_reservation(self):
        """持有者是别的任务 → 仍是第一查：即使取消未确认且守卫缺失。"""
        self.make_task(final_review=False)
        number = support.compile_batch(self.repo, self.tid, [self.node()])
        support.reserve(self.repo, self.tid, number)
        support.release_guard(self.bound_root(self.tid), self.tid)
        support.acquire_guard(self.bound_root(self.tid), "other-task")
        support.request_cancel(self.repo, self.tid)
        result = self.evaluate()
        self.assertEqual(result["decision"], "block")
        self.assertEqual(result["check"], "writer_guard")
        self.assertEqual(result["detail"], {"holder_task_id": "other-task"})
        self.assertIn("other-task", result["reason"])
        support.release_guard(self.bound_root(self.tid), "other-task")

    def test_self_held_reservation_passes_check1(self):
        """守卫由本任务持有（活预约批次）→ 查 1 放行，继续后续查（拦
        在 submit——已预约未提交）。"""
        self.make_task(final_review=False)
        number = support.compile_batch(self.repo, self.tid, [self.node()])
        support.reserve(self.repo, self.tid, number)
        result = self.evaluate()
        self.assertEqual(result["decision"], "block")
        self.assertEqual(result["check"], "submit")
        self.assertEqual(result["detail"], {"batches": [number]})
        self.assertNotEqual(result["check"], "writer_guard")

    def test_missing_reservation_blocks_when_reserved(self):
        """活预约批次 + 守卫缺失 → 查 1 拦截（missing writer
        reservation；detail 带批次号）。"""
        self.make_task(final_review=False)
        number = support.compile_batch(self.repo, self.tid, [self.node()])
        support.reserve(self.repo, self.tid, number)
        support.release_guard(self.bound_root(self.tid), self.tid)
        result = self.evaluate()
        self.assertEqual(result["decision"], "block")
        self.assertEqual(result["check"], "writer_guard")
        self.assertEqual(
            result["detail"],
            {"missing_writer_reservation": True, "batches": [number]})
        self.assertIn("missing writer reservation", result["reason"])
        # 失败路径零副作用：状态不变、守卫仍缺失
        self.assertEqual(self.load(self.tid)["status"], "active")
        self.assertIsNone(writer_guard.inspect(self.bound_root(self.tid)))

    def test_no_run_task_is_refused_validation_and_still_blocks(self):
        """零 run 记账 → 无 run 拦截；任务层对零 run 任务的验收记账拒
        绝，守卫仍然拦截。"""
        self.make_task(final_review=False)
        support.compile_batch(self.repo, self.tid, [self.node()])
        result = self.evaluate()
        self.assertEqual(result["decision"], "block")
        self.assertEqual(result["check"], "validation")
        self.assertEqual(result["detail"], {"no_run": True})
        self.assertIn("no workflow run at all", result["reason"])
        # 任务层拒绝零 run 任务的验收记账（消息含 workflow run）
        with self.assertRaises(ValueError) as cm:
            task.record_validation(self.repo, self.tid, "passed")
        self.assertIn("workflow run", str(cm.exception))
        # 再评估一次：仍然拦在无 run 拦截
        result = self.evaluate()
        self.assertEqual(result["decision"], "block")
        self.assertEqual(result["check"], "validation")
        self.assertEqual(result["detail"], {"no_run": True})
        self.assertEqual(self.load(self.tid)["status"], "active")


# —— 2. 查 5：ownership ——

class TestOwnershipCheck(CompletionGuardCase):

    def test_out_of_scope_blocks_with_block_ids(self):
        """越界路径逐条列出并带 blocks 节点 id。"""
        self.make_task(final_review=False)
        support.compile_batch(self.repo, self.tid, [self.node()])
        self.write("stray.txt")
        result = self.evaluate()
        self.assertEqual(result["decision"], "block")
        self.assertEqual(result["check"], "ownership")
        self.assertEqual(result["detail"]["out_of_scope"], ["stray.txt"])
        self.assertEqual(result["detail"]["block_ids"], ["build"])
        self.assertIn("- stray.txt", result["reason"])
        self.assertEqual(self.load(self.tid)["status"], "active")

    def test_out_of_scope_edit_is_ownership_block_not_validation_stale(self):
        """scope 外改动属 ownership 失败面：先于查 7（不是验收过期面）。"""
        self.make_task(final_review=False)
        self.validated_task()
        self.write("stray.txt", "越界改动\n".encode("utf-8"))
        result = self.evaluate()
        self.assertEqual(result["decision"], "block")
        self.assertEqual(result["check"], "ownership")
        self.assertEqual(result["detail"]["out_of_scope"], ["stray.txt"])
        # 不是查 7 的过期面：不带过期分支的话术
        self.assertNotIn(VALIDATION_STALE_PHRASE, result["reason"])


# —— 3. 查 7：validation ——

class TestValidationCheck(CompletionGuardCase):

    def test_validation_failed_blocks(self):
        """validation.status=failed 同样不满足「passed」。"""
        self.make_task(final_review=False)
        self.run_batch(run_id="run-1", run_state="completed")
        support.validate(self.repo, self.tid, "failed")
        result = self.evaluate()
        self.assertEqual(result["decision"], "block")
        self.assertEqual(result["check"], "validation")
        self.assertIn(
            completion.VALIDATION_MISSING_REASON_TEMPLATE
            % (self.tid, "failed", self.tid), result["reason"])

    def test_validation_blocks_not_passed_named(self):
        """验收因块未成功被拦：块结果里确有未成功块 → 拦截并逐块点名
        （detail blocks_not_passed + 理由给修复操作说明）。"""
        self.make_task(final_review=False)
        self.run_batch(run_id="run-1", run_state="completed",
                       blocks={"build": {"status": "partial",
                                         "gate": "failed"}})
        support.validate(self.repo, self.tid, "failed")
        result = self.evaluate()
        self.assertEqual(result["decision"], "block")
        self.assertEqual(result["check"], "validation")
        self.assertEqual(
            result["detail"],
            {"status": "failed",
             "blocks_not_passed": [{"id": "build", "status": "partial",
                                    "gate": "failed"}]})
        self.assertIn("build: status=partial gate=failed", result["reason"])
        self.assertIn("--kind fix", result["reason"])

    def test_stale_after_edit_blocks(self):
        """验收后 owned 文件编辑（交付身份变了）→ 阻断（过期分支理由）。"""
        self.make_task(final_review=False)
        self.validated_task()
        self.write("src/build.py", b"edited after validation\n")
        result = self.evaluate()
        self.assertEqual(result["decision"], "block")
        self.assertEqual(result["check"], "validation")
        self.assertIn(VALIDATION_STALE_PHRASE, result["reason"])
        self.assertEqual(result["detail"], {"stale": True})

    def gate_with_scope(self, ownership, rel, text=b"init content\n"):
        """指定 scope 形状的可过门基座：git init + owned 文件 + 实施批
        次 + passed 验证。"""
        target = self.write(rel, text)
        node = support.node("build", ownership=ownership)
        self.make_task(nodes=[node], final_review=False)
        support.compile_batch(self.repo, self.tid, [node])
        support.reserve(self.repo, self.tid, 1)
        support.bind(self.repo, self.tid, 1, "run-1")
        support.report(self.repo, self.tid, 1, "run-1", "completed",
                       blocks={"build": {"status": "complete",
                                         "gate": "passed"}})
        support.validate(self.repo, self.tid, "passed")
        return target

    def assert_validation_stale_block(self):
        """断言当前求值拦在查 7 的过期分支（check / 理由 / detail）。"""
        result = self.evaluate()
        self.assertEqual(result["decision"], "block")
        self.assertEqual(result["check"], "validation")
        self.assertIn(VALIDATION_STALE_PHRASE, result["reason"])
        self.assertEqual(result["detail"], {"stale": True})

    def test_stale_after_directory_prefix_edit_blocks(self):
        """目录前缀 scope（src/auth）内编辑 → validation stale 阻断。"""
        self.gate_with_scope(("src/auth",), "src/auth/login.py")
        self.write("src/auth/login.py", b"edited\n")
        self.assert_validation_stale_block()

    def test_stale_after_owned_glob_new_file_blocks(self):
        """glob（src/**）下新增 owned 文件（交付身份变了）→ stale 阻断。"""
        self.gate_with_scope(("src/**",), "src/parser/core.py")
        self.write("src/parser/extra.py", b"new file\n")
        self.assert_validation_stale_block()


# —— 4. 查 8：终审（final_review） ——

class TestFinalReviewCheck(CompletionGuardCase):

    def test_final_review_true_without_ship_blocks(self):
        """final_review=True 无 ship 评审（verdict=None）→ 阻断且理由点
        名 ship。"""
        self.make_task(final_review=True)
        self.validated_task()
        result = self.evaluate()
        self.assertEqual(result["decision"], "block")
        self.assertEqual(result["check"], "review")
        self.assertIn("ship", result["reason"])
        self.assertIn(
            completion.REVIEW_MISSING_REASON_TEMPLATE
            % (self.tid, None, self.tid), result["reason"])

    def test_final_review_fix_first_blocks(self):
        """fix-first 永不满足完成；理由逐字等于 fix-first 专模板插值。"""
        self.make_task(final_review=True)
        self.validated_task()
        support.review(self.repo, self.tid, "fix-first")
        result = self.evaluate()
        self.assertEqual(result["decision"], "block")
        self.assertEqual(result["check"], "review")
        self.assertEqual(
            result["reason"],
            completion.FIX_FIRST_REASON_TEMPLATE % (self.tid, self.tid))
        self.assertIn("fix-first", result["reason"])
        self.assertIn("a new glm-reviewer", result["reason"])

    def test_final_review_rethink_blocks(self):
        """rethink 永不满足完成；理由逐字等于 rethink 专模板插值。"""
        self.make_task(final_review=True)
        self.validated_task()
        support.review(self.repo, self.tid, "rethink")
        result = self.evaluate()
        self.assertEqual(result["decision"], "block")
        self.assertEqual(result["check"], "review")
        self.assertEqual(
            result["reason"],
            completion.RETHINK_REASON_TEMPLATE % self.tid)
        self.assertIn("rethink", result["reason"])
        self.assertIn("Go back to analysis", result["reason"])

    def test_final_review_pending_allows_turn_end(self):
        """pending 且交付一致 → pass 放行不完成（终审进行中）；任务不
        动、守卫不释放。"""
        self.make_task(final_review=True)
        self.validated_task()
        support.review(self.repo, self.tid, "pending",
                       dispatch_agent="agent-7")
        result = self.evaluate()
        self.assertEqual(result["decision"], "pass")
        self.assertIsNone(result["check"])
        self.assertIsNone(result["reason"])
        self.assertEqual(
            result["detail"],
            {"review_pending": True, "reviewer": "glm-reviewer"})
        self.assertEqual(self.load(self.tid)["status"], "active")
        self.assertEqual(
            writer_guard.inspect(self.bound_root(self.tid))["task_id"],
            self.tid)

    def test_final_review_ship_stale_blocks(self):
        """ship 评审后 owned 文件再变（重验不重审）→ 评审过期阻断。"""
        self.make_task(final_review=True)
        self.validated_task()
        support.review(self.repo, self.tid, "ship")
        self.write("src/build.py", b"edited after ship\n")
        support.validate(self.repo, self.tid, "passed")
        result = self.evaluate()
        self.assertEqual(result["decision"], "block")
        self.assertEqual(result["check"], "review")
        self.assertIn(REVIEW_STALE_PHRASE, result["reason"])
        self.assertEqual(
            result["detail"], {"verdict": "ship", "stale": True})

    def test_ship_fresh_allows_and_completes(self):
        """final_review=True + 新鲜 ship 终审 → allow 并自动完成任务。"""
        self.make_task(final_review=True)
        self.validated_task()
        support.review(self.repo, self.tid, "ship")
        result = self.evaluate()
        self.assertEqual(result["decision"], "allow")
        self.assertEqual(self.load(self.tid)["status"], "completed")
        self.assertEqual(self.events()[-1]["event"], "task_finished")
        self.assertEqual(self.events()[-1]["outcome"], "completed")

    def test_final_review_false_allows_without_review(self):
        """final_review=False → 无评审也 allow 并自动完成任务。"""
        self.make_task(final_review=False)
        self.validated_task()
        result = self.evaluate()
        self.assertEqual(result["decision"], "allow")
        self.assertEqual(self.load(self.tid)["status"], "completed")

    def test_fix_first_extra_round_legal_path_completes(self):
        """extra_round 之后的合法路径：fix-first ×2 → 上限停泊 →
        extra_round 授权登记第三轮 → 修复 → 重新验收 → ship → 完成判
        定 allow + completed。"""
        self.make_task(final_review=True)
        self.validated_task()
        support.review(self.repo, self.tid, "fix-first")
        self.write("src/build.py", b"fix 1\n")
        self.run_batch(nodes=("build",), run_id="run-2",
                       run_state="completed")
        support.validate(self.repo, self.tid, "passed")
        support.review(self.repo, self.tid, "fix-first")
        self.write("src/build.py", b"fix 2\n")
        self.run_batch(nodes=("build",), run_id="run-3",
                       run_state="completed")
        support.validate(self.repo, self.tid, "passed")
        with self.assertRaises(ValueError) as cm:
            support.review(self.repo, self.tid, "fix-first")
        self.assertIn("fix round cap (2) reached", str(cm.exception))
        self.assertEqual(self.load(self.tid)["status"], "waiting_user")
        task.record_review(self.repo, self.tid, "glm-reviewer",
                           "fix-first", extra_round=True)
        st = self.load(self.tid)
        self.assertEqual(st["status"], "active")
        self.assertEqual(st["fix_rounds"], 3)
        self.write("src/build.py", b"fix 3\n")
        self.run_batch(nodes=("build",), run_id="run-4",
                       run_state="completed")
        support.validate(self.repo, self.tid, "passed")
        support.review(self.repo, self.tid, "ship")
        result = self.evaluate()
        self.assertEqual(result["decision"], "allow")
        self.assertEqual(self.load(self.tid)["status"], "completed")
        self.assertIsNone(writer_guard.inspect(self.bound_root(self.tid)))


# —— 5. 实施中放行（in-flight pass） ——

class TestInFlightAllow(CompletionGuardCase):

    def test_running_run_allows_turn_end_with_out_of_scope(self):
        """running 的 run → 即使带越界文件仍 pass 放行、detail 四键齐
        备，状态与守卫均不动。"""
        self.make_task(final_review=False)
        number = self.run_batch(run_id="run-1", run_state="running")
        self.write("stray.txt")
        result = self.evaluate()
        self.assertEqual(result["decision"], "pass")
        self.assertIsNone(result["check"])
        self.assertIsNone(result["reason"])
        self.assertEqual(
            result["detail"],
            {"in_flight": True, "batches": [number],
             "run_ids": ["run-1"], "out_of_scope": ["stray.txt"]})
        self.assertEqual(self.load(self.tid)["status"], "active")
        self.assertEqual(
            writer_guard.inspect(self.bound_root(self.tid))["task_id"],
            self.tid)

    def test_inflight_out_of_scope_warns_on_stderr(self):
        """实施中放行时越界路径在 stderr 一行英文警告（只提示，不拦截）。

        判定模块自身零 stderr（越界清单走返回 detail）——警告由 Stop
        外壳打印，本用例驱动钩子子进程验收该职责。"""
        self.make_task(final_review=False)
        self.run_batch(run_id="run-1", run_state="running")
        self.write("stray.txt")
        proc = run_gate("{}", self.repo)
        self.assertEqual(proc.returncode, 0)
        self.assertEqual(proc.stdout, "")
        stderr_text = proc.stderr
        self.assertIn("out-of-scope", stderr_text)
        self.assertIn("stray.txt", stderr_text)
        self.assertIn(self.tid, stderr_text)
        self.assertNotIn("ENFORCEMENT DEGRADED", stderr_text)
        self.assertEqual(self.load(self.tid)["status"], "active")

    def test_inflight_does_not_bypass_post_validation_review_gate(self):
        """验收已过、终审未做（无在途 run）→ block review（放行不越过
        终审门）。"""
        self.make_task(final_review=True)
        self.validated_task()
        result = self.evaluate()
        self.assertEqual(result["decision"], "block")
        self.assertEqual(result["check"], "review")
        self.assertEqual(self.load(self.tid)["status"], "active")
        self.assertEqual(
            writer_guard.inspect(self.bound_root(self.tid))["task_id"],
            self.tid)

    def test_new_batch_after_validation_passes_then_uncovered(self):
        """验收后新批次有 run → 先在途放行（pass + in_flight）；run 终
        结后验收未覆盖该批次被拦（取代 v3.1「验收后再 launch 又放行」
        的语义）。"""
        self.make_task(final_review=True)
        self.validated_task(run_id="run-1")
        number = self.run_batch(nodes=("build",), run_id="run-2",
                                run_state="running")
        result = self.evaluate()
        self.assertEqual(result["decision"], "pass")
        self.assertEqual(
            result["detail"],
            {"in_flight": True, "batches": [number],
             "run_ids": ["run-2"], "out_of_scope": []})
        # run 终结后：验收未覆盖新批次 → block
        support.report(self.repo, self.tid, number, "run-2", "completed")
        result = self.evaluate()
        self.assertEqual(result["decision"], "block")
        self.assertEqual(result["check"], "validation")
        self.assertEqual(
            result["detail"], {"uncovered_batches": [number]})
        self.assertEqual(self.load(self.tid)["status"], "active")


# —— 6. 全过 → completed + 守卫释放 ——

class TestCompletionSuccess(CompletionGuardCase):

    def test_all_pass_completes_and_releases_guard(self):
        """六查全过 → allow + completed + 守卫释放 + task_finished 事件
        （journal 序列锚定）。"""
        self.make_task(final_review=False)
        self.validated_task()
        result = self.evaluate()
        self.assertEqual(
            result, {"decision": "allow", "check": None, "detail": None,
                     "reason": None})
        self.assertEqual(self.load(self.tid)["status"], "completed")
        self.assertIsNone(writer_guard.inspect(self.bound_root(self.tid)))
        self.assertEqual(
            [item.get("event") for item in self.events()],
            ["task_started", "batch_compiled", "batch_reserved",
             "run_bound", "run_recorded", "validation_recorded",
             "task_finished"])
        self.assertEqual(self.events()[-1]["outcome"], "completed")

    def test_all_pass_with_ship_review_completes(self):
        """final_review + 新鲜 ship 终审 → 同样放行收尾。"""
        self.make_task(final_review=True)
        self.validated_task()
        support.review(self.repo, self.tid, "ship")
        result = self.evaluate()
        self.assertEqual(result["decision"], "allow")
        self.assertEqual(self.load(self.tid)["status"], "completed")
        self.assertEqual(self.events()[-1]["event"], "task_finished")

    def test_bookkeeping_only_change_still_completes(self):
        """仅 .glm-conductor/ 记账改动 → 不入交付观测（该目录被观测剔
        除）→ 记录不过期 → 照常收尾。"""
        self.make_task(final_review=False)
        self.validated_task()
        self.write(".glm-conductor/notes/cache.json", b"{}\n")
        result = self.evaluate()
        self.assertEqual(
            result, {"decision": "allow", "check": None, "detail": None,
                     "reason": None})
        self.assertEqual(self.load(self.tid)["status"], "completed")
        self.assertIsNone(writer_guard.inspect(self.bound_root(self.tid)))


# —— 7. 拒绝面 ——

class TestEvaluateRefusals(CompletionGuardCase):

    def test_missing_task_raises(self):
        """任务不存在 → ValueError（完成门无法评估）。"""
        with self.assertRaises(ValueError):
            stop_gate.evaluate_completion(self.repo, "no-such-task")

    def test_corrupt_state_raises(self):
        """state.json JSON 损坏 → ValueError（load_state 不静默）。"""
        path = state.state_path(self.repo, "corrupt-task")
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("{不是 JSON", encoding="utf-8")
        with self.assertRaises(ValueError):
            stop_gate.evaluate_completion(self.repo, "corrupt-task")


# —— 7b. 延续性 hold（continuity）：放行前的延续性闸 —— 

def _iso_ahead(seconds):
    """当前 UTC 时刻偏移 seconds 秒的 ISO8601 串（毫秒精度 Z 形态）。"""
    moment = datetime.now(timezone.utc) + timedelta(seconds=seconds)
    return "%s.%03dZ" % (moment.strftime("%Y-%m-%dT%H:%M:%S"),
                         moment.microsecond // 1000)


class TestContinuityHold(CompletionGuardCase):
    """continuity hold 记录形状：block + check continuity + detail 恰
    {carrier_id, reason, timer} 三键。

    夹具照 tests/test_completion.py 的 ContinuityHoldCase 口径：ENV_HOME
    隔离 + cached_reset_at 注入一小时后的未来 reset；自动任务经
    start_task 正门建（resume={"mode": "auto", "max": 3}），reserve 以
    豁免 verdict 放行（not_required(STATE_WAIVED, "test")）。
    """

    def setUp(self):
        CompletionGuardCase.setUp(self)
        home = tempfile.mkdtemp(prefix="glm-guardcont-home-")
        self.addCleanup(shutil.rmtree, home, True)
        env_patch = mock.patch.dict(os.environ, {config.ENV_HOME: home})
        env_patch.start()
        self.addCleanup(env_patch.stop)
        reset_patch = mock.patch.object(resolver, "cached_reset_at",
                                        return_value=_iso_ahead(3600))
        reset_patch.start()
        self.addCleanup(reset_patch.stop)

    def test_hold_record_has_three_key_detail(self):
        """自动任务在途未武装 → hold 记录 decision block / check
        continuity / detail 恰三键 {carrier_id, reason, timer}。"""
        options = {"policy": support.policy(),
                   "roles": support.roles(),
                   "resume": {"mode": "auto", "max": 3}}
        task.start_task(self.repo, self.tid, "延续性 hold 形状测试任务",
                        [self.node()], options)
        number = support.compile_batch(self.repo, self.tid, [self.node()])
        task.reserve(self.repo, self.tid, number,
                     continuity=continuity.not_required(
                         continuity.STATE_WAIVED, "test"))
        support.bind(self.repo, self.tid, number, "run-1")
        support.report(self.repo, self.tid, number, "run-1", "running")
        result = self.evaluate()
        self.assertEqual(result["decision"], "block")
        self.assertEqual(result["check"], "continuity")
        self.assertEqual(
            set(result["detail"]), {"carrier_id", "reason", "timer"})
        self.assertEqual(result["detail"]["timer"], "not armed")
        self.assertIsNone(result["detail"]["carrier_id"])
        self.assertEqual(result["detail"]["reason"], "not_armed")


# —— 8. hook 外壳（子进程冒烟） ——

class TestHookShell(CompletionGuardCase):
    """驱动 hooks/stop_gate.py 子进程（ZCODE_PROJECT_DIR 指向临时仓库）。"""

    def test_no_active_task_silent_allow(self):
        """无活跃 conductor 任务 → 静默放行（退出码 0，stdout 全空）。"""
        self.write("src/build.py")  # 仓库有文件但无任务
        proc = run_gate("{}", self.repo)
        self.assertEqual(proc.returncode, 0)
        self.assertEqual(proc.stdout, "")

    def test_corrupt_task_stderr_only(self):
        """corrupt state.json → 仅 stderr 提示（完成门跳过），不拦会话。"""
        path = state.state_path(self.repo, "corrupt-task")
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("{不是 JSON", encoding="utf-8")
        proc = run_gate("{}", self.repo)
        self.assertEqual(proc.returncode, 0)
        self.assertEqual(proc.stdout, "")
        self.assertIn(COMPLETION_GATE_SKIPS_PHRASE, proc.stderr)

    def test_waiting_user_task_allowed_silently(self):
        """waiting_user 停泊态是有意停止点 → 静默放行，不要求收尾。"""
        self.make_task(final_review=False)
        support.set_status(self.repo, self.tid, "waiting_user")
        proc = run_gate("{}", self.repo)
        self.assertEqual(proc.returncode, 0)
        self.assertEqual(proc.stdout, "")
        self.assertEqual(self.load(self.tid)["status"], "waiting_user")

    def test_failing_task_blocks_single_line_json(self):
        """失败任务 → stdout 恰单行 block JSON（理由为英文文案），状态不
        变。零 run、无验证记录的任务首败在无 run 拦截——理由说明任务还
        没有任何实施 run、实施必须交给工作流（compile → reserve → 提交
        → launch）。"""
        self.make_task(final_review=False)
        support.compile_batch(self.repo, self.tid, [self.node()])
        proc = run_gate("", self.repo)
        self.assertEqual(proc.returncode, 0)
        lines = proc.stdout.splitlines()
        self.assertEqual(len(lines), 1)
        decision = json.loads(lines[0])
        self.assertEqual(decision["decision"], "block")
        self.assertIn("no workflow run at all", decision["reason"])
        self.assertIn("reserve", decision["reason"])
        self.assertIn("launch", decision["reason"])
        self.assertEqual(self.load(self.tid)["status"], "active")

    def test_all_pass_completes_via_hook(self):
        """全过任务经钩子就地完成：stdout 全空 + completed + 守卫释放。"""
        self.make_task(final_review=False)
        self.validated_task()
        proc = run_gate("{}", self.repo)
        self.assertEqual(proc.returncode, 0)
        self.assertEqual(proc.stdout, "")
        self.assertEqual(self.load(self.tid)["status"], "completed")
        self.assertIsNone(writer_guard.inspect(self.bound_root(self.tid)))
        self.assertEqual(self.events()[-1]["event"], "task_finished")

    def test_inflight_task_via_hook_gets_stderr_note(self):
        """实施中放行经钩子：stderr 一行提示（任务 id + 批次号 + run
        id），零 block JSON。"""
        self.make_task(final_review=False)
        self.run_batch(run_id="run-1", run_state="running")
        proc = run_gate("{}", self.repo)
        self.assertEqual(proc.returncode, 0)
        self.assertEqual(proc.stdout, "")
        self.assertIn(self.tid, proc.stderr)
        self.assertIn("run-1", proc.stderr)
        self.assertIn("run validate once it reports", proc.stderr)
        self.assertNotIn("ENFORCEMENT DEGRADED", proc.stderr)
        self.assertEqual(self.load(self.tid)["status"], "active")
        self.assertEqual(
            writer_guard.inspect(self.bound_root(self.tid))["task_id"],
            self.tid)

    def test_stdin_tolerance(self):
        """stdin 空串 / 非法 JSON → 按空对象容错，照常求值与拦截。"""
        self.make_task(final_review=False)
        support.compile_batch(self.repo, self.tid, [self.node()])
        for stdin_text in ("", "不是 JSON"):
            proc = run_gate(stdin_text, self.repo)
            self.assertEqual(proc.returncode, 0)
            decision = json.loads(proc.stdout.splitlines()[0])
            self.assertEqual(decision["decision"], "block")


# —— 9. 双根完成门（决定性回归：账本根 A ≠ 绑定仓库根 B） ——

class TestTwoRootCompletion(support.TempRepoCase):
    """账本根 A 与绑定仓库根 B 物理分离时的六查全链与收尾释放位置。

    夹具（两物理目录，绝不 mock）：
        A = <tmp>/ledger  任务账本（state.json / events.jsonl；git init
                          使 start_task 的基线观测可用）
        B = <tmp>/bound   git 仓库 + 本任务守卫与 owned 改动（A 之外，
                          使 A 的基线观测不把 B 当未跟踪嵌套仓库）
    经正门构造后把 repository 块重绑到 B（root / branch / start_head /
    dirty_at_start 全部取 B 的事实）；守卫在 B 取得、改动在 B、交付观
    测在 B 求值，evaluate_completion 以 A 为账本根驱动——全部检查必须
    在 B 上看世界、在 A 上记账、完成收尾把守卫从 B 释放。
    """

    def setUp(self):
        support.TempRepoCase.setUp(self)
        if support.GIT_MISSING:
            self.skipTest("no git executable; skip git fixture tests")
        self.tid = "guard-task-a1b2c"
        self.repo = self._tmp.name  # case 级 helper（load / events）用账本根
        self.ledger = os.path.join(self._tmp.name, "ledger")
        self.bound = os.path.join(self._tmp.name, "bound")
        os.makedirs(self.ledger)
        os.makedirs(self.bound)

    def init_git_in(self, directory):
        """在给定目录 git init + 首次提交。"""
        support.run_git(directory, "init")
        for key, value in (("user.email", "support@example.com"),
                           ("user.name", "Support Fixture"),
                           ("core.autocrlf", "false")):
            support.run_git(directory, "config", key, value)
        Path(directory, "base.txt").write_bytes(b"base content\n")
        support.run_git(directory, "add", ".")
        support.run_git(directory, "commit", "-m", "init")

    def make_two_root_task(self):
        """A 建任务 → repository 块整体重绑到 B（B 的事实基线）。"""
        self.init_git_in(self.ledger)
        self.init_git_in(self.bound)
        bound_head = support.run_git(self.bound, "rev-parse", "HEAD").strip()
        bound_branch = support.run_git(
            self.bound, "symbolic-ref", "--short", "HEAD").strip()
        bound_node = support.node("build", ("src/build.py",))
        support.make_task(self.ledger, self.tid, nodes=[bound_node],
                          final_review=False)

        def _mutate(current):
            current["repository"] = {
                "root": self.bound,
                "branch": bound_branch,
                "start_head": bound_head,
                "dirty_at_start": [],
                "worktree": None,
            }
            return current

        state.update_task_state(self.ledger, self.tid, _mutate)
        return bound_node

    def test_two_root_gate_allows_and_releases_bound_guard(self):
        """六查全过 → allow + completed；守卫从 B 消失；A 零守卫记录。"""
        bound_node = self.make_two_root_task()
        # 批次生命周期全部经账本根 A 正门；生效根解析到 B
        support.compile_batch(self.ledger, self.tid, [bound_node])
        support.reserve(self.ledger, self.tid, 1)
        support.bind(self.ledger, self.tid, 1, "run-self")
        support.report(self.ledger, self.tid, 1, "run-self", "completed",
                       blocks={"build": {"status": "complete",
                                         "gate": "passed"}})
        support.validate(self.ledger, self.tid, "passed")
        result = stop_gate.evaluate_completion(self.ledger, self.tid)
        self.assertEqual(
            result, {"decision": "allow", "check": None, "detail": None,
                     "reason": None})
        self.assertEqual(
            state.load_state(self.ledger, self.tid)["status"], "completed")
        self.assertIsNone(writer_guard.inspect(self.bound))
        self.assertFalse(os.path.exists(
            os.path.join(self.ledger, ".glm-conductor",
                         "writer_guard.json")))
        self.assertEqual(
            [item.get("event")
             for item in journal_read(self.ledger, self.tid)],
            ["task_started", "batch_compiled", "batch_reserved",
             "run_bound", "run_recorded", "validation_recorded",
             "task_finished"])


if __name__ == "__main__":
    unittest.main()