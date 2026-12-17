#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""hooks.stop_gate 完成守卫单元测试（v3 schema）。

运行：
    cd <repo_root> && PYTHONUTF8=1 python3 -m unittest tests.test_completion_guard -v

覆盖（v3 检查序）：
    - evaluate_completion 各失败分支出对应理由（恰好一条英文、可操
      作）：writer_guard（他人持有 → 逐字报持有者 task_id /
      workflow_run_id；已记账实施 run 而守卫缺失 → missing writer
      reservation 拦截）、ownership（越界路径逐条列出 + blocks 节点
      id）、无 run 拦截（workflow_runs 为空 → check="validation" +
      detail.no_run，验收已记录也拦）、validation（failed / 编辑后
      change_id 过期）、终审（final_review=True 无 ship / fix-first /
      rethink 各用专模板 / ship 但过期）——检查按序首败即返（顺序锚定）；
    - 实施中放行（in-flight pass，先于所有权检查——v3 P1-C2 §7.2）：
      已 launch 且未验收 → 即使带越界文件仍 pass 放行、detail.in_
      flight 为 True、detail.out_of_scope 带越界清单，任务仍 active、
      守卫仍由本任务持有（未被完成、未被释放），越界路径由 Stop 外
      壳在 stderr 一行英文警告（只提示，不拦截）；已 launch、验收已
      过、终审未做 → block review（放行不得越过验收后的终审门）；钩
      子壳对 pass（实施中 / 终审进行中）各输出一行 stderr 提示、不
      输出 block JSON；
    - 终审进行中：pending 评审（change_id 与现算一致）→ pass 放行，
      任务不动、守卫不释放（pending 经 task.record_review 记账）；
    - 全过（含实施 run 记账）→ allow + task.complete（completed +
      守卫释放 + journal task_finished 事件）；final_review=False →
      无评审也 allow；零 run 的任务永不满足完成（无 run 拦截）；
    - 拒绝面：任务缺失 / state.json 损坏 → ValueError；
    - hook 外壳（子进程）：无活跃任务静默放行；waiting_user 停泊态
      放行；失败任务 stdout 恰单行 block JSON（状态不变）；全过任务
      经钩子完成 + 守卫释放；corrupt / orphaned 仅 stderr 提示不拦；
      空串 / 非法 JSON stdin 容错；
    - 双根完成门（FR-01）：账本根 A ≠ 绑定仓库根 B 时四查全链在 B
      看世界、在 A 记账、收尾把守卫从 B 释放。

全部离线：git fixture 在 tempfile.TemporaryDirectory 内（仅 git
init，unborn 基线，绝不提交、绝不触碰仓库内 .glm-conductor/ 真实账
本）；环境无 git 可执行时依赖门判定的用例自动 skipTest。仅 Python 3
标准库（unittest + subprocess + tempfile），零第三方依赖。
"""

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "plugins" / "glm-conductor"))
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "plugins" / "glm-conductor" / "hooks"))

from runtime import completion, journal, state, task, work_unit, writer_guard  # noqa: E402
import stop_gate  # noqa: E402

# 理由文案断言与 runtime.completion 模板单源对齐（派生稳定短语，不在
# 测试内复刻运行时文案；stop_gate 外壳的 runtime 导入已改为函数内，
# 不再在模块层转出口）。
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

WORKER_MODEL = "account:team-a/GLM-5.3-Flash"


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


class CompletionGuardCase(unittest.TestCase):
    """每测试隔离的临时仓库根与 v3 任务装置。"""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.repo = self._tmp.name
        self.tid = "guard-task-a1b2c"

    # —— 装置助手 ——

    def init_git(self):
        """在临时仓库 git init（unborn 基线）；无 git 可执行时 skipTest。"""
        try:
            proc = subprocess.run(
                ["git", "init", "-q"], cwd=self.repo,
                stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        except FileNotFoundError:
            self.skipTest("环境无 git 可执行")
        if proc.returncode != 0:
            raise AssertionError(
                "测试装置 git init 失败（returncode=%d）：%s"
                % (proc.returncode,
                   proc.stderr.decode("utf-8", errors="replace")))

    def write_file(self, rel, text="内容\n"):
        """写入仓库相对路径文本文件，父目录自动创建。"""
        target = Path(self.repo) / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding="utf-8")
        return target

    def node(self, node_id="build", ownership=None):
        """构造合法静态节点（经 work_unit.new_node 正门）。"""
        if ownership is None:
            ownership = ("src/%s.py" % node_id,)
        return work_unit.new_node(
            node_id, "实现 %s 节点" % node_id, ownership=ownership)

    def make_task(self, task_id=None, blocks=None, final_review=True):
        """在临时仓库创建活动任务（task.start_task 正门），返回状态 dict。"""
        return task.start_task(
            self.repo, task_id or self.tid, "验证 v3 完成守卫",
            blocks if blocks is not None else [self.node()],
            {"worker_model": WORKER_MODEL, "final_review": final_review})

    def gate_ready(self, final_review=True):
        """可过门基座：git init + 在 blocks ownership 范围内落一个文件。"""
        self.init_git()
        self.write_file("src/build.py")
        self.make_task(final_review=final_review)

    def load(self, task_id=None):
        return state.load_state(self.repo, task_id or self.tid)

    def bound_root(self, task_id=None):
        """任务的生效仓库根（守卫 acquire / inspect 用同一形态）。"""
        return state.resolve_repository_root(
            self.load(task_id), self.repo)

    def events(self, task_id=None):
        """按文件顺序读取临时仓库里该任务的全部 journal 事件。"""
        return journal.read_events(self.repo, task_id or self.tid)

    def acquire_guard(self, holder, run_id="run-9", task_id=None):
        """为 holder 取得本仓库写者守卫（取任务绑定根，形态一致）。"""
        outcome = writer_guard.acquire(
            self.bound_root(task_id), holder, run_id)
        self.assertTrue(outcome["ok"])
        return outcome

    def launch(self, run_id="run-1", task_id=None):
        """实施 run 记账（task.record_launch 正门：守卫 + workflow_runs）。"""
        return task.record_launch(
            self.repo, task_id or self.tid, run_id)

    def evaluate(self, task_id=None):
        """驱动被测入口 evaluate_completion（缺省任务）。"""
        return stop_gate.evaluate_completion(
            self.repo, task_id or self.tid)


# —— 1. 查 1：writer_guard ——

class TestGuardCheck(CompletionGuardCase):

    def test_guard_held_by_other_blocks_with_holder_ids(self):
        """守卫被他人持有 → 阻断并逐字报持有者 task_id / workflow_run_id。"""
        self.gate_ready(final_review=False)
        self.acquire_guard("other-task", "run-9")
        result = self.evaluate()
        self.assertEqual(result["decision"], "block")
        self.assertEqual(result["check"], "writer_guard")
        self.assertEqual(result["detail"]["holder_task_id"], "other-task")
        self.assertEqual(
            result["detail"]["holder_workflow_run_id"], "run-9")
        self.assertIn("other-task", result["reason"])
        self.assertIn("run-9", result["reason"])
        # 失败路径零副作用：状态不变、守卫不被误动
        self.assertEqual(self.load()["status"], "active")
        self.assertEqual(
            writer_guard.inspect(self.bound_root())["task_id"], "other-task")

    def test_self_held_guard_passes_check1(self):
        """守卫被本任务持有 → 查 1 放行（完成门就是释放点），继续后续查。"""
        self.gate_ready(final_review=False)
        self.acquire_guard(self.tid, "run-self")
        result = self.evaluate()
        # 本任务零 run、无验证记录 → 拦在无 run 拦截（check 名复用
        # "validation"，而非查 1 的持有者理由）
        self.assertEqual(result["decision"], "block")
        self.assertEqual(result["check"], "validation")
        self.assertEqual(result["detail"], {"no_run": True})
        self.assertNotEqual(result["check"], "writer_guard")

    def test_missing_reservation_blocks_when_runs_recorded(self):
        """已记账实施 run 而守卫缺失 → 查 1 拦截（missing writer reservation）。"""
        self.gate_ready(final_review=False)
        self.launch("run-reg-1")
        writer_guard.release(self.bound_root(), self.tid)
        result = self.evaluate()
        self.assertEqual(result["decision"], "block")
        self.assertEqual(result["check"], "writer_guard")
        self.assertTrue(result["detail"]["missing_writer_reservation"])
        self.assertEqual(result["detail"]["workflow_run_id"], "run-reg-1")
        # 理由点名任务与末次 run id，并携带 missing writer reservation 口径
        self.assertIn("missing writer reservation", result["reason"])
        self.assertIn(self.tid, result["reason"])
        self.assertIn("run-reg-1", result["reason"])
        # 失败路径零副作用：状态不变、守卫仍缺失
        self.assertEqual(self.load()["status"], "active")
        self.assertIsNone(writer_guard.inspect(self.bound_root()))

    def test_no_run_task_is_refused_validation_and_still_blocks(self):
        """零 run 记账 → 无 run 拦截；任务层对零 run 任务的验收记账
        拒绝，守卫仍然拦截。"""
        self.gate_ready(final_review=False)
        result = self.evaluate()
        self.assertEqual(result["decision"], "block")
        self.assertEqual(result["check"], "validation")
        self.assertEqual(result["detail"], {"no_run": True})
        self.assertIn("no workflow run", result["reason"])
        # 任务层拒绝零 run 任务的验收记账（消息含 workflow run）
        with self.assertRaises(ValueError) as cm:
            task.record_validation(self.repo, self.tid, "passed")
        self.assertIn("workflow run", str(cm.exception))
        # 再评估一次：守卫仍然拦截（block / validation / no_run）
        result = self.evaluate()
        self.assertEqual(result["decision"], "block")
        self.assertEqual(result["check"], "validation")
        self.assertEqual(result["detail"], {"no_run": True})
        self.assertEqual(self.load()["status"], "active")


# —— 2. 查 2：ownership ——

class TestOwnershipCheck(CompletionGuardCase):

    def test_out_of_scope_blocks_with_block_ids(self):
        """越界路径逐条列出并带 blocks 节点 id；查 2 先于查 3（顺序锚定）。"""
        self.gate_ready(final_review=False)
        self.write_file("stray.txt")
        result = self.evaluate()
        self.assertEqual(result["decision"], "block")
        self.assertEqual(result["check"], "ownership")
        self.assertEqual(result["detail"]["out_of_scope"], ["stray.txt"])
        self.assertEqual(result["detail"]["block_ids"], ["build"])
        self.assertIn("- stray.txt", result["reason"])
        self.assertIn("build", result["reason"])
        self.assertEqual(self.load()["status"], "active")

    def test_out_of_scope_edit_is_ownership_block_not_stale(self):
        """scope 外改动属 ownership 失败面：即使记录仍新鲜也先拦查 2。"""
        self.gate_ready(final_review=False)
        self.launch("run-1")
        task.record_validation(self.repo, self.tid, "passed")
        self.write_file("stray.txt", "越界改动\n")
        result = self.evaluate()
        self.assertEqual(result["decision"], "block")
        self.assertEqual(result["check"], "ownership")
        self.assertEqual(result["detail"]["out_of_scope"], ["stray.txt"])
        # 不是查 3 的新鲜度面：不带过期分支的话术
        self.assertNotIn(VALIDATION_STALE_PHRASE, result["reason"])


# —— 3. 查 3：validation ——

class TestValidationCheck(CompletionGuardCase):

    def test_zero_runs_no_validation_lands_on_no_run_block(self):
        """零 run + 无验证记录 → 首败在无 run 拦截（检查序第 4 步先于
        验收），不再是验证缺失理由（零 run 的任务永不满足完成）。"""
        self.gate_ready(final_review=False)
        result = self.evaluate()
        self.assertEqual(result["decision"], "block")
        self.assertEqual(result["check"], "validation")
        self.assertEqual(result["detail"], {"no_run": True})
        self.assertIn("no workflow run", result["reason"])
        self.assertNotIn(
            completion.VALIDATION_MISSING_REASON_TEMPLATE
            % (self.tid, None, self.tid), result["reason"])

    def test_validation_failed_blocks(self):
        """validation.status=failed 同样不满足「passed」。"""
        self.gate_ready(final_review=False)
        self.launch("run-1")
        task.record_validation(self.repo, self.tid, "failed")
        result = self.evaluate()
        self.assertEqual(result["decision"], "block")
        self.assertEqual(result["check"], "validation")
        self.assertIn(completion.VALIDATION_MISSING_REASON_TEMPLATE
                      % (self.tid, "failed", self.tid), result["reason"])

    def test_stale_change_id_after_edit_blocks(self):
        """编辑后 change_id 过期 → 阻断（记录与当前 change_id 都在理由里）。"""
        self.gate_ready(final_review=False)
        self.launch("run-1")
        task.record_validation(self.repo, self.tid, "passed")
        self.write_file("src/build.py", "编辑后的内容\n")
        result = self.evaluate()
        self.assertEqual(result["decision"], "block")
        self.assertEqual(result["check"], "validation")
        self.assertIn(VALIDATION_STALE_PHRASE, result["reason"])
        self.assertIsNotNone(result["detail"]["recorded_change_id"])
        self.assertNotEqual(
            result["detail"]["recorded_change_id"],
            result["detail"]["current_change_id"])

    def gate_with_scope(self, ownership, rel, text="初版内容\n"):
        """指定 scope 形状的可过门基座：git init + owned 文件 + 实施
        run 记账 + passed 验证。"""
        self.init_git()
        self.write_file(rel, text)
        node = work_unit.new_node(
            "build", "实现 build 节点", ownership=ownership)
        self.make_task(blocks=[node], final_review=False)
        self.launch("run-1")
        task.record_validation(self.repo, self.tid, "passed")

    def assert_validation_stale_block(self):
        """断言当前求值拦在查 3 的过期分支（decision/check/理由/两侧 id）。"""
        result = self.evaluate()
        self.assertEqual(result["decision"], "block")
        self.assertEqual(result["check"], "validation")
        self.assertIn(VALIDATION_STALE_PHRASE, result["reason"])
        self.assertNotEqual(
            result["detail"]["recorded_change_id"],
            result["detail"]["current_change_id"])

    def test_stale_after_directory_prefix_edit_blocks(self):
        """目录前缀 scope（src/auth）内编辑 → validation stale 阻断。"""
        self.gate_with_scope(("src/auth",), "src/auth/login.py")
        self.write_file("src/auth/login.py", "编辑后的内容\n")
        self.assert_validation_stale_block()

    def test_stale_after_owned_glob_edit_blocks(self):
        """glob scope（src/**）内编辑 → stale 阻断（scope 不被当字面路径哈希）。"""
        self.gate_with_scope(("src/**",), "src/parser/core.py")
        self.write_file("src/parser/core.py", "编辑后的内容\n")
        self.assert_validation_stale_block()

    def test_stale_after_owned_glob_new_file_blocks(self):
        """glob（src/**）下新增 owned 文件（文件集变化）→ validation stale 阻断。"""
        self.gate_with_scope(("src/**",), "src/parser/core.py")
        self.write_file("src/parser/extra.py", "新增文件\n")
        self.assert_validation_stale_block()

    def test_stale_after_nested_glob_edit_blocks(self):
        """嵌套 glob（a/**/b）内文件编辑 → validation stale 阻断。"""
        self.gate_with_scope(("a/**/b",), "a/x/y/b")
        self.write_file("a/x/y/b", "编辑后的内容\n")
        self.assert_validation_stale_block()


# —— 4. 查 4：终审（final_review） ——

class TestFinalReviewCheck(CompletionGuardCase):

    def test_final_review_true_without_ship_blocks(self):
        """final_review=True 无 ship 评审（verdict=None）→ 阻断且理由点名 ship。"""
        self.gate_ready(final_review=True)
        self.launch("run-1")
        task.record_validation(self.repo, self.tid, "passed")
        result = self.evaluate()
        self.assertEqual(result["decision"], "block")
        self.assertEqual(result["check"], "review")
        self.assertIn("ship", result["reason"])
        self.assertIn(completion.REVIEW_MISSING_REASON_TEMPLATE
                      % (self.tid, None, self.tid), result["reason"])

    def test_final_review_fix_first_blocks(self):
        """fix-first 永不满足完成；理由逐字等于 fix-first 专模板插值。"""
        self.gate_ready(final_review=True)
        self.launch("run-1")
        task.record_validation(self.repo, self.tid, "passed")
        task.record_review(self.repo, self.tid, "glm-reviewer", "fix-first")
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
        self.gate_ready(final_review=True)
        self.launch("run-1")
        task.record_validation(self.repo, self.tid, "passed")
        task.record_review(self.repo, self.tid, "glm-reviewer", "rethink")
        result = self.evaluate()
        self.assertEqual(result["decision"], "block")
        self.assertEqual(result["check"], "review")
        self.assertEqual(
            result["reason"],
            completion.RETHINK_REASON_TEMPLATE % self.tid)
        self.assertIn("rethink", result["reason"])
        self.assertIn("Go back to analysis", result["reason"])

    def test_final_review_pending_allows_turn_end(self):
        """pending 且 change_id 新鲜 → pass 放行不完成（终审进行中）。

        pending 记录经 task.record_review 记账（verdict="pending"：
        findings 恒 None、不改 fix_rounds，随后的最终裁决会覆盖此记
        录），change_id 由 record_review 现场现算。
        """
        self.gate_ready(final_review=True)
        self.launch("run-1")
        task.record_validation(self.repo, self.tid, "passed")
        task.record_review(self.repo, self.tid, "glm-reviewer", "pending")
        result = self.evaluate()
        self.assertEqual(result["decision"], "pass")
        self.assertIsNone(result["check"])
        self.assertIsNone(result["reason"])
        self.assertEqual(
            result["detail"],
            {"review_pending": True, "reviewer": "glm-reviewer"})
        # 放行不完成：任务仍 active、守卫仍由本任务持有
        self.assertEqual(self.load()["status"], "active")
        self.assertEqual(
            writer_guard.inspect(self.bound_root())["task_id"], self.tid)

    def test_final_review_ship_stale_blocks(self):
        """ship 评审后相关文件又有变化（重验不重审）→ 评审过期阻断。"""
        self.gate_ready(final_review=True)
        self.launch("run-1")
        task.record_validation(self.repo, self.tid, "passed")
        task.record_review(self.repo, self.tid, "glm-reviewer", "ship")
        self.write_file("src/build.py", "评审后编辑\n")
        # 刷新验证（查 3 重新新鲜），评审未刷新 → 拦在查 4 的过期分支
        task.record_validation(self.repo, self.tid, "passed")
        result = self.evaluate()
        self.assertEqual(result["decision"], "block")
        self.assertEqual(result["check"], "review")
        self.assertIn(REVIEW_STALE_PHRASE, result["reason"])

    def test_ship_fresh_allows_and_completes(self):
        """final_review=True + 新鲜 ship 终审 → allow 并自动完成任务。"""
        self.gate_ready(final_review=True)
        self.launch("run-1")
        task.record_validation(self.repo, self.tid, "passed")
        task.record_review(self.repo, self.tid, "glm-reviewer", "ship")
        result = self.evaluate()
        self.assertEqual(result["decision"], "allow")
        self.assertEqual(self.load()["status"], "completed")
        self.assertEqual(self.events()[-1]["event"], "task_finished")
        self.assertEqual(self.events()[-1]["outcome"], "completed")

    def test_final_review_false_allows_without_review(self):
        """final_review=False → 无评审也 allow 并自动完成任务。"""
        self.gate_ready(final_review=False)
        self.launch("run-1")
        task.record_validation(self.repo, self.tid, "passed")
        result = self.evaluate()
        self.assertEqual(result["decision"], "allow")
        self.assertEqual(self.load()["status"], "completed")


# —— 5. 实施中放行（in-flight allow） ——

class TestInFlightAllow(CompletionGuardCase):

    def test_launched_task_allows_turn_end(self):
        """已 launch 且未验收 → 即使带越界文件仍 pass 放行（实施中放行
        先于所有权检查——v3 P1-C2 §7.2）、in_flight=True、越界清单进
        detail、状态与守卫均不动。"""
        self.gate_ready(final_review=False)
        self.launch("run-1")
        # 越界文件（scope 外改动）：放行不被它拦截，清单进 detail
        #（警告归 Stop 外壳的 stderr）
        self.write_file("stray.txt")
        result = self.evaluate()
        self.assertEqual(result["decision"], "pass")
        self.assertIsNone(result["check"])
        self.assertIsNone(result["reason"])
        self.assertEqual(
            result["detail"], {"in_flight": True, "last_run_id": "run-1",
                               "out_of_scope": ["stray.txt"]})
        self.assertEqual(self.load()["status"], "active")
        # 写者守卫仍由本任务持有（未被完成、未被释放）
        self.assertEqual(
            writer_guard.inspect(self.bound_root())["task_id"], self.tid)

    def test_inflight_out_of_scope_warns_on_stderr(self):
        """实施中放行时越界路径在 stderr 一行英文警告（只提示，不拦截）。

        S2 起判定模块自身零 stderr（越界清单走返回 detail）——警告由
        Stop 外壳打印，本用例驱动钩子子进程验收该职责。
        """
        self.gate_ready(final_review=False)
        self.launch("run-1")
        self.write_file("stray.txt")
        proc = run_gate("{}", self.repo)
        self.assertEqual(proc.returncode, 0)
        self.assertEqual(proc.stdout, "")
        stderr_text = proc.stderr
        self.assertIn("out-of-scope", stderr_text)
        self.assertIn("stray.txt", stderr_text)
        self.assertIn(self.tid, stderr_text)
        self.assertNotIn("ENFORCEMENT DEGRADED", stderr_text)
        self.assertEqual(self.load()["status"], "active")

    def test_inflight_does_not_bypass_post_validation_review_gate(self):
        """已 launch、验收已过、终审未做 → block review（放行不越过终审门）。"""
        self.gate_ready(final_review=True)
        self.launch("run-1")
        task.record_validation(self.repo, self.tid, "passed")
        result = self.evaluate()
        self.assertEqual(result["decision"], "block")
        self.assertEqual(result["check"], "review")
        # 任务未完成、守卫未被释放
        self.assertEqual(self.load()["status"], "active")
        self.assertEqual(
            writer_guard.inspect(self.bound_root())["task_id"], self.tid)

    def test_relaunched_after_validation_allows_again(self):
        """验收后又 launch 新 run → 实施中放行重新生效（pass + in_flight）。"""
        self.gate_ready(final_review=True)
        self.launch("run-1")
        task.record_validation(self.repo, self.tid, "passed")
        self.launch("run-2")
        result = self.evaluate()
        self.assertEqual(result["decision"], "pass")
        self.assertEqual(
            result["detail"], {"in_flight": True, "last_run_id": "run-2",
                               "out_of_scope": []})
        self.assertEqual(self.load()["status"], "active")


# —— 6. 全过 → completed + 守卫释放 ——

class TestCompletionSuccess(CompletionGuardCase):

    def test_all_pass_completes_and_releases_guard(self):
        """四查全过（含实施 run 记账）→ allow + completed + 守卫释放 +
        task_finished 事件。"""
        self.gate_ready(final_review=False)
        self.launch("run-1")
        task.record_validation(self.repo, self.tid, "passed")
        result = self.evaluate()
        self.assertEqual(
            result, {"decision": "allow", "check": None, "detail": None,
                     "reason": None})
        self.assertEqual(self.load()["status"], "completed")
        self.assertIsNone(writer_guard.inspect(self.bound_root()))
        self.assertEqual(
            [item.get("event") for item in self.events()],
            ["task_started", "workflow_started", "validation_recorded",
             "task_finished"])
        self.assertEqual(self.events()[-1]["outcome"], "completed")

    def test_all_pass_with_ship_review_completes(self):
        """final_review + 新鲜 ship 终审 → 同样放行收尾。"""
        self.gate_ready(final_review=True)
        self.launch("run-1")
        task.record_validation(self.repo, self.tid, "passed")
        task.record_review(self.repo, self.tid, "glm-reviewer", "ship")
        result = self.evaluate()
        self.assertEqual(result["decision"], "allow")
        self.assertEqual(self.load()["status"], "completed")
        self.assertEqual(self.events()[-1]["event"], "task_finished")

    def test_bookkeeping_only_change_still_completes(self):
        """仅 .glm-conductor/ 记账改动 → 不入相关文件集、记录不过期 → 照常收尾。"""
        self.gate_ready(final_review=False)
        self.launch("run-1")
        task.record_validation(self.repo, self.tid, "passed")
        self.write_file(".glm-conductor/notes/cache.json", "{}\n")
        result = self.evaluate()
        self.assertEqual(
            result, {"decision": "allow", "check": None, "detail": None,
                     "reason": None})
        self.assertEqual(self.load()["status"], "completed")
        self.assertIsNone(writer_guard.inspect(self.bound_root()))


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


# —— 8. hook 外壳（子进程冒烟） ——

class TestHookShell(CompletionGuardCase):
    """驱动 hooks/stop_gate.py 子进程（ZCODE_PROJECT_DIR 指向临时仓库）。"""

    def test_no_active_task_silent_allow(self):
        """无活跃 conductor 任务 → 静默放行（退出码 0，stdout 全空）。"""
        self.write_file("src/build.py")  # 仓库有文件但无任务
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
        self.gate_ready(final_review=False)
        task.set_status(self.repo, self.tid, "waiting_user")
        proc = run_gate("{}", self.repo)
        self.assertEqual(proc.returncode, 0)
        self.assertEqual(proc.stdout, "")
        self.assertEqual(self.load()["status"], "waiting_user")

    def test_failing_task_blocks_single_line_json(self):
        """失败任务 → stdout 恰单行 block JSON（理由为英文文案），状态不变。

        零 run、无验证记录的任务首败在无 run 拦截（检查序第 4 步先于
        验收）——理由说明任务还没有任何实施 run、实施必须交给工作流。
        """
        self.gate_ready(final_review=False)
        proc = run_gate("", self.repo)
        self.assertEqual(proc.returncode, 0)
        lines = proc.stdout.splitlines()
        self.assertEqual(len(lines), 1)
        decision = json.loads(lines[0])
        self.assertEqual(decision["decision"], "block")
        self.assertIn("no workflow run at all", decision["reason"])
        self.assertIn("CreateWorkflow", decision["reason"])
        self.assertIn("launch", decision["reason"])
        self.assertEqual(self.load()["status"], "active")

    def test_all_pass_completes_via_hook(self):
        """全过任务经钩子就地完成：stdout 全空 + completed + 守卫释放。"""
        self.gate_ready(final_review=False)
        self.launch("run-1")
        task.record_validation(self.repo, self.tid, "passed")
        proc = run_gate("{}", self.repo)
        self.assertEqual(proc.returncode, 0)
        self.assertEqual(proc.stdout, "")
        self.assertEqual(self.load()["status"], "completed")
        self.assertIsNone(writer_guard.inspect(self.bound_root()))
        self.assertEqual(self.events()[-1]["event"], "task_finished")

    def test_inflight_task_via_hook_gets_stderr_note(self):
        """实施中放行经钩子：stderr 一行提示（任务 id + run id），零 block JSON。"""
        self.gate_ready(final_review=False)
        self.launch("run-1")
        proc = run_gate("{}", self.repo)
        self.assertEqual(proc.returncode, 0)
        self.assertEqual(proc.stdout, "")
        self.assertIn(self.tid, proc.stderr)
        self.assertIn("run-1", proc.stderr)
        self.assertIn("run validate once it reports", proc.stderr)
        self.assertNotIn("ENFORCEMENT DEGRADED", proc.stderr)
        self.assertEqual(self.load()["status"], "active")
        self.assertEqual(
            writer_guard.inspect(self.bound_root())["task_id"], self.tid)

    def test_stdin_tolerance(self):
        """stdin 空串 / 非法 JSON → 按空对象容错，照常求值与拦截。"""
        self.gate_ready(final_review=False)
        for stdin_text in ("", "不是 JSON"):
            proc = run_gate(stdin_text, self.repo)
            self.assertEqual(proc.returncode, 0)
            decision = json.loads(proc.stdout.splitlines()[0])
            self.assertEqual(decision["decision"], "block")


# —— 9. 双根完成门（FR-01 决定性回归：账本根 A ≠ 绑定仓库根 B） ——

class TestTwoRootCompletion(CompletionGuardCase):
    """账本根 A 与绑定仓库根 B 物理分离时的四查全链与收尾释放位置。

    夹具（两物理目录，绝不 mock）：
        A = <tmp>/ledger  任务账本（state.json / events.jsonl）
        B = <tmp>/repo    git 仓库 + 本任务写者守卫 + owned 改动
    经正门构造：start_task 在 A 建任务 → bind_repository_root 重绑
    到 B → save_state 落盘。守卫在 B、改动在 B、change_id 在 B 求值，
    evaluate_completion 以 A 为账本根驱动——全部检查必须在 B 上看
    世界、在 A 上记账、完成收尾把守卫从 B 释放。
    """

    def setUp(self):
        super().setUp()
        self.ledger = os.path.join(self._tmp.name, "ledger")
        self.bound = os.path.join(self._tmp.name, "repo")
        os.makedirs(self.ledger)
        os.makedirs(self.bound)

    def init_git_bound(self):
        """在绑定仓库根 git init（unborn 基线）；无 git 可执行时 skipTest。"""
        try:
            proc = subprocess.run(
                ["git", "init", "-q"], cwd=self.bound,
                stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        except FileNotFoundError:
            self.skipTest("环境无 git 可执行")
        if proc.returncode != 0:
            raise AssertionError(
                "测试装置 git init 失败（returncode=%d）：%s"
                % (proc.returncode,
                   proc.stderr.decode("utf-8", errors="replace")))

    def bound_node(self):
        """构造缺省静态节点。"""
        return work_unit.new_node(
            "build", "实现 build 节点", ownership=("src/build.py",))

    def test_two_root_gate_allows_and_releases_bound_guard(self):
        """四查全过（含实施 run 记账）→ allow + completed；守卫从 B 消失；
        A 零守卫文件。"""
        self.init_git_bound()
        target = Path(self.bound) / "src" / "build.py"
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text("内容\n", encoding="utf-8")
        st = task.start_task(
            self.ledger, self.tid, "验证双根完成门", [self.bound_node()],
            {"worker_model": WORKER_MODEL, "final_review": False})
        state.bind_repository_root(st, self.bound)
        state.save_state(self.ledger, st)
        # 实施 run 记账正门：守卫取得在生效根 B，run 记账在账本根 A
        task.record_launch(self.ledger, self.tid, "run-self")
        task.record_validation(self.ledger, self.tid, "passed")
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
             for item in journal.read_events(self.ledger, self.tid)],
            ["task_started", "workflow_started", "validation_recorded",
             "task_finished"])


if __name__ == "__main__":
    unittest.main()
