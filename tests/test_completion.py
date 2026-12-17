#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""runtime.completion 完成判定模块单元测试（终审修复块 S2）。

运行：
    cd <repo_root> && PYTHONUTF8=1 python3 -m unittest tests.test_completion -v

覆盖（判定序逐分支，直接驱动 runtime.completion.evaluate）：
    - writer_guard：被其他任务持有 → block（detail/reason 逐字报持有
      者）；已记账实施 run 而守卫缺失 → block（missing writer
      reservation）；
    - 实施中放行：已 launch 未验收 → pass（detail.in_flight 为 True、
      last_run_id 齐备、out_of_scope 为空清单），任务不动、守卫不释放
      、模块零 stderr；带越界文件时 pass 且 out_of_scope 清单逐字带回
      （判定模块不写 stderr——提示归 Stop 外壳）；
    - 无 run 拦截：零 run → block validation + {"no_run": true}；
    - validation：failed → block；编辑后 change_id 过期 → block（两侧
      change_id 都在 detail）；
    - review：final_review=True 无记录 → block（理由逐字锚定缺失模
      板）；fix-first / rethink → block（理由逐字锚定各自专模板——
      不再提示重派 glm-reviewer）；ship 过期 → block；
    - 终审进行中：pending 且 change_id 与现算一致 → pass（detail 为
      {"review_pending": True, "reviewer": ...}），任务不动、守卫不释
      放；pending 但 change_id 不一致 → block（评审已过期）；
    - 全过：ship 新鲜 → allow + 任务就地 completed + 守卫释放 +
      journal task_finished 事件（本模块唯一的写操作）；final_review=
      False → 无评审也 allow；
    - 拒绝面：任务缺失 → ValueError。

pending 记录经 task.record_review 记账（"pending" 在裁决词汇内：
findings 恒 None、不改 fix_rounds，随后的最终裁决会覆盖该记录），
不需要任何 mock。
全部离线：git fixture 在 tempfile.TemporaryDirectory 内（仅 git init
，unborn 基线）；环境无 git 可执行时依赖门判定的用例自动 skipTest。
仅 Python 3 标准库，3.7 兼容语法。
"""

import io
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stderr
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "plugins" / "glm-conductor"))

from runtime import completion, journal, state, task, work_unit, writer_guard  # noqa: E402

WORKER_MODEL = "account:team-a/GLM-5.3-Flash"

# 评审过期理由的稳定短语（与 runtime.completion 模板单源对齐）
REVIEW_STALE_PHRASE = (
    completion.REVIEW_STALE_REASON_TEMPLATE.split(" — ")[0]
    .split("blocked: ", 1)[1])


class CompletionCase(unittest.TestCase):
    """每测试隔离的临时仓库根与 v3 任务装置。"""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.repo = self._tmp.name
        self.tid = "completion-a1b2c"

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

    def make_task(self, task_id=None, final_review=True):
        """在临时仓库创建活动任务（task.start_task 正门）。"""
        return task.start_task(
            self.repo, task_id or self.tid, "验证完成判定模块",
            [self.node()],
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

    def acquire_guard(self, holder, run_id="run-9"):
        """为 holder 取得本仓库写者守卫（取任务绑定根，形态一致）。"""
        outcome = writer_guard.acquire(self.bound_root(), holder, run_id)
        self.assertTrue(outcome["ok"])
        return outcome

    def launch(self, run_id="run-1"):
        """实施 run 记账（task.record_launch 正门：守卫 + workflow_runs）。"""
        return task.record_launch(self.repo, self.tid, run_id)

    def validate_passed(self):
        """记录 passed 验收（task.record_validation 正门）。"""
        return task.record_validation(self.repo, self.tid, "passed")

    def record_pending_review(self, task_id=None, reviewer="glm-reviewer"):
        """经 task.record_review 正门记账 pending（终审进行中登记）。

        "pending" 在裁决词汇内（findings 恒 None、不改 fix_rounds，
        随后的最终裁决会覆盖此记录），change_id 由 record_review 现场
        现算，不需要任何 mock。
        """
        return task.record_review(
            self.repo, task_id or self.tid, reviewer, "pending")

    def evaluate(self, task_id=None):
        """驱动被测入口 runtime.completion.evaluate，并顺带断言判定模
        块自身零 stderr（提示归调用外壳——S2 的模块契约）。"""
        err = io.StringIO()
        with redirect_stderr(err):
            result = completion.evaluate(self.repo, task_id or self.tid)
        self.assertEqual(
            err.getvalue(), "",
            "判定模块不得写 stderr（提示归 Stop 外壳）: %r" % (err.getvalue(),))
        return result


# —— 1. writer_guard ——

class TestWriterGuardBranch(CompletionCase):

    def test_guard_conflict_blocks_with_holder_ids(self):
        """守卫被他人持有 → block writer_guard，逐字报持有者两侧 id。"""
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
        self.assertEqual(self.load()["status"], "active")

    def test_missing_reservation_blocks(self):
        """已记账实施 run 而守卫缺失 → block（missing writer reservation）。"""
        self.gate_ready(final_review=False)
        self.launch("run-reg-1")
        writer_guard.release(self.bound_root(), self.tid)
        result = self.evaluate()
        self.assertEqual(result["decision"], "block")
        self.assertEqual(result["check"], "writer_guard")
        self.assertTrue(result["detail"]["missing_writer_reservation"])
        self.assertEqual(result["detail"]["workflow_run_id"], "run-reg-1")
        self.assertIn("missing writer reservation", result["reason"])


# —— 2. 实施中放行 ——

class TestInFlightPass(CompletionCase):

    def test_in_flight_pass_with_clean_detail(self):
        """已 launch 未验收 → pass；detail 三键齐备；状态与守卫不动。"""
        self.gate_ready(final_review=False)
        self.launch("run-1")
        result = self.evaluate()
        self.assertEqual(result["decision"], "pass")
        self.assertIsNone(result["check"])
        self.assertIsNone(result["reason"])
        self.assertEqual(
            result["detail"],
            {"in_flight": True, "last_run_id": "run-1",
             "out_of_scope": []})
        self.assertEqual(self.load()["status"], "active")
        self.assertEqual(
            writer_guard.inspect(self.bound_root())["task_id"], self.tid)

    def test_in_flight_pass_carries_out_of_scope_in_detail(self):
        """实施中放行带越界文件 → out_of_scope 清单进 detail，不拦截。"""
        self.gate_ready(final_review=False)
        self.launch("run-1")
        self.write_file("stray.txt")
        result = self.evaluate()
        self.assertEqual(result["decision"], "pass")
        self.assertEqual(result["detail"]["out_of_scope"], ["stray.txt"])
        self.assertEqual(self.load()["status"], "active")


# —— 3. 无 run 拦截 ——

class TestNoRunBlock(CompletionCase):

    def test_zero_runs_blocks_as_validation_no_run(self):
        """零 run → block validation + {"no_run": true}（check 名复用）。"""
        self.gate_ready(final_review=False)
        result = self.evaluate()
        self.assertEqual(result["decision"], "block")
        self.assertEqual(result["check"], "validation")
        self.assertEqual(result["detail"], {"no_run": True})
        self.assertIn("no workflow run", result["reason"])


# —— 4. validation ——

class TestValidationBranch(CompletionCase):

    def test_validation_failed_blocks(self):
        """validation.status=failed → block validation（点名 status）。"""
        self.gate_ready(final_review=False)
        self.launch("run-1")
        task.record_validation(self.repo, self.tid, "failed")
        result = self.evaluate()
        self.assertEqual(result["decision"], "block")
        self.assertEqual(result["check"], "validation")
        self.assertEqual(result["detail"]["status"], "failed")

    def test_validation_stale_blocks_with_both_change_ids(self):
        """编辑后 change_id 过期 → block validation（两侧 change_id 都在）。"""
        self.gate_ready(final_review=False)
        self.launch("run-1")
        self.validate_passed()
        self.write_file("src/build.py", "编辑后的内容\n")
        result = self.evaluate()
        self.assertEqual(result["decision"], "block")
        self.assertEqual(result["check"], "validation")
        self.assertIsNotNone(result["detail"]["recorded_change_id"])
        self.assertNotEqual(
            result["detail"]["recorded_change_id"],
            result["detail"]["current_change_id"])


# —— 5. review ——

class TestReviewBranch(CompletionCase):

    def test_review_missing_blocks(self):
        """final_review=True 无评审记录 → block review（verdict=None）；
        理由逐字等于缺失模板插值（与改前逐字相同）。"""
        self.gate_ready(final_review=True)
        self.launch("run-1")
        self.validate_passed()
        result = self.evaluate()
        self.assertEqual(result["decision"], "block")
        self.assertEqual(result["check"], "review")
        self.assertIsNone(result["detail"]["verdict"])
        self.assertIn("ship", result["reason"])
        self.assertEqual(
            result["reason"],
            completion.REVIEW_MISSING_REASON_TEMPLATE
            % (self.tid, None, self.tid))

    def test_review_fix_first_blocks_with_dedicated_reason(self):
        """fix-first 裁决 → block review；理由逐字等于 fix-first 专模板。"""
        self.gate_ready(final_review=True)
        self.launch("run-1")
        self.validate_passed()
        task.record_review(self.repo, self.tid, "glm-reviewer", "fix-first")
        result = self.evaluate()
        self.assertEqual(result["decision"], "block")
        self.assertEqual(result["check"], "review")
        self.assertEqual(
            result["reason"],
            completion.FIX_FIRST_REASON_TEMPLATE % (self.tid, self.tid))

    def test_review_rethink_blocks_with_dedicated_reason(self):
        """rethink 裁决 → block review；理由逐字等于 rethink 专模板。"""
        self.gate_ready(final_review=True)
        self.launch("run-1")
        self.validate_passed()
        task.record_review(self.repo, self.tid, "glm-reviewer", "rethink")
        result = self.evaluate()
        self.assertEqual(result["decision"], "block")
        self.assertEqual(result["check"], "review")
        self.assertEqual(
            result["reason"],
            completion.RETHINK_REASON_TEMPLATE % self.tid)

    def test_ship_stale_blocks(self):
        """ship 评审后相关文件又有变化（重验不重审）→ block review。"""
        self.gate_ready(final_review=True)
        self.launch("run-1")
        self.validate_passed()
        task.record_review(self.repo, self.tid, "glm-reviewer", "ship")
        self.write_file("src/build.py", "评审后编辑\n")
        task.record_validation(self.repo, self.tid, "passed")
        result = self.evaluate()
        self.assertEqual(result["decision"], "block")
        self.assertEqual(result["check"], "review")
        self.assertIn(REVIEW_STALE_PHRASE, result["reason"])

    def test_pending_review_with_matching_change_id_passes(self):
        """pending 且 change_id 与现算一致 → pass 放行（终审进行中）。"""
        self.gate_ready(final_review=True)
        self.launch("run-1")
        self.validate_passed()
        self.record_pending_review()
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

    def test_pending_review_with_stale_change_id_blocks(self):
        """pending 但 change_id 与现算不一致 → block（评审已过期）。"""
        self.gate_ready(final_review=True)
        self.launch("run-1")
        self.validate_passed()
        self.record_pending_review()
        # pending 落记后相关文件再变（评审记录停留在旧 change_id），
        # 重验刷新验收面：验证新鲜、评审过期 → 首败在评审过期分支
        self.write_file("src/build.py", "评审后编辑\n")
        self.validate_passed()
        result = self.evaluate()
        self.assertEqual(result["decision"], "block")
        self.assertEqual(result["check"], "review")
        self.assertEqual(result["detail"]["verdict"], "pending")
        self.assertIn(REVIEW_STALE_PHRASE, result["reason"])
        self.assertEqual(self.load()["status"], "active")


# —— 6. 全过 → allow（就地完成） ——

class TestAllowBranch(CompletionCase):

    def test_ship_fresh_allows_and_completes(self):
        """新鲜 ship → allow + 任务就地 completed + 守卫释放 + 事件。"""
        self.gate_ready(final_review=True)
        self.launch("run-1")
        self.validate_passed()
        task.record_review(self.repo, self.tid, "glm-reviewer", "ship")
        result = self.evaluate()
        self.assertEqual(
            result, {"decision": "allow", "check": None, "detail": None,
                     "reason": None})
        self.assertEqual(self.load()["status"], "completed")
        self.assertIsNone(writer_guard.inspect(self.bound_root()))
        self.assertEqual(self.events()[-1]["event"], "task_finished")
        self.assertEqual(self.events()[-1]["outcome"], "completed")

    def test_final_review_false_allows_and_completes(self):
        """final_review=False → 无评审也 allow + completed + 守卫释放。"""
        self.gate_ready(final_review=False)
        self.launch("run-1")
        self.validate_passed()
        result = self.evaluate()
        self.assertEqual(result["decision"], "allow")
        self.assertEqual(self.load()["status"], "completed")
        self.assertIsNone(writer_guard.inspect(self.bound_root()))


# —— 7. 拒绝面 ——

class TestRefusals(CompletionCase):

    def test_missing_task_raises(self):
        """任务不存在 → ValueError（完成门无法评估）。"""
        with self.assertRaises(ValueError):
            completion.evaluate(self.repo, "no-such-task")


if __name__ == "__main__":
    unittest.main()
