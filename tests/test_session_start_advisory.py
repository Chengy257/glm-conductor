#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""hooks/session_start.py 回归测试（v3.2 恢复面）。

运行：
    cd <repo-root> && PYTHONUTF8=1 python3 -m unittest \
        tests.test_session_start_advisory -v

覆盖（规格逐项）：
  - 空账本 / 只有终态任务 → 钩子完全静默（exit 0 且 stdout / stderr
    均空）；
  - active 任务 → stdout 单行 JSON hookSpecificOutput（顶层仅
    hookSpecificOutput，内层仅 additionalContext / hookEventName 两
    键），additionalContext 含 RESUME_HEADER，且与纯 recovery 渲染
    逐字节一致（输出仍只含恢复文本——advisory 词汇是禁现词汇）；
  - 只有旧账本（needs_migration 桶）→ 仍注入（含 NOTE: 行）且
    exit 0——旧账本事实不得在恢复面静默消失；
  - M14：两个会话并发写见证（进程内双线程多轮）→ 文件恒为合法单行
    JSON、键序 session_id → updated_at（durable_io.atomic_write_json
    唯一临时名）；
  - M11：stdin 超过 1 MiB 不影响注入；deadline 已过 → stdout 空、
    stderr 一行 ENFORCEMENT DEGRADED、exit 0、build_recovery_summary
    不被调用（时钟打桩）。

harness：子进程直调 session_start.py（钩子快照不热加载）+
tempfile 仓库 + UTF-8 解码；GLM_CONDUCTOR_HOME 注入 tempfile 临时
目录（隔离本机用户级状态）。任务 fixture 直写 state.json 原始字节
（读路径不做 schema 校验；不经 start_task 的 git 交付观测，零子进
程——被测钩子自身也是纯本地无 git）。仅 Python 3 标准库。
"""

import importlib.util
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "plugins" / "glm-conductor"))

from runtime import recovery  # noqa: E402

# 被测钩子脚本：仓库根 plugins/glm-conductor/hooks/session_start.py
SESSION_START = (Path(__file__).resolve().parents[1]
                 / "plugins/glm-conductor/hooks/session_start.py")

LEGACY_TID = "advisory-legacy-1a"
ACTIVE_TID = "advisory-active-2b"


def task_state(task_id, status="active", schema=True):
    """最小任务状态 fixture（schema=False 时构造无 schema 键旧账本）。"""
    raw = {}
    if schema:
        raw["schema"] = 3
    raw.update({
        "task_id": task_id,
        "goal": "advisory 冒烟测试目标",
        "status": status,
    })
    return raw


class AdvisoryCase(unittest.TestCase):
    """基座：tempfile home（GLM_CONDUCTOR_HOME 注入）+ tempfile repo。"""

    def setUp(self):
        self.home = tempfile.mkdtemp(prefix="glm-advisory-home-")
        self.addCleanup(shutil.rmtree, self.home, True)
        self.repo = tempfile.mkdtemp(prefix="glm-advisory-repo-")
        self.addCleanup(shutil.rmtree, self.repo, True)

    # —— fixture 与执行装置 ——

    def write_state_file(self, task_id, st):
        """直写 state.json 原始字节（读路径不做 schema 校验）。"""
        path = (Path(self.repo) / ".glm-conductor" / "tasks" / task_id
                / "state.json")
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(json.dumps(st).encode("utf-8"))
        return path

    def run_hook(self, stdin_text="{}"):
        """子进程直调 session_start.py（UTF-8 解码 + home 隔离）。"""
        return subprocess.run(
            [sys.executable, str(SESSION_START)],
            input=stdin_text, text=True, capture_output=True,
            encoding="utf-8", errors="replace",
            env=dict(os.environ,
                     ZCODE_PROJECT_DIR=str(self.repo),
                     **{"GLM_CONDUCTOR_HOME": self.home}))

    def assert_silent(self, result):
        """钩子完全安静契约：exit 0 且 stdout / stderr 均空。"""
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, "")
        self.assertEqual(result.stderr, "")

    def hook_context(self):
        """取钩子注入的 additionalContext（单行 JSON 形态闸 + 键集闸）。"""
        result = self.run_hook()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stderr, "")
        stripped = result.stdout.strip()
        self.assertNotEqual(stripped, "")
        if "\n" in stripped:
            self.fail("stdout 不是单行 JSON: %r" % result.stdout)
        payload = json.loads(stripped)
        self.assertEqual(sorted(payload.keys()), ["hookSpecificOutput"])
        block = payload["hookSpecificOutput"]
        self.assertEqual(sorted(block.keys()),
                         ["additionalContext", "hookEventName"])
        self.assertEqual(block["hookEventName"], "SessionStart")
        return block["additionalContext"]


class SilenceTest(AdvisoryCase):
    """零噪音面：空账本 / 只有终态 → 恒静默（stdout 恒空）。"""

    def test_empty_repo_silent(self):
        self.assert_silent(self.run_hook())

    def test_terminal_only_silent(self):
        # 只有终态任务（terminal 桶）→ 不注入
        self.write_state_file("advisory-done-3c",
                              task_state("advisory-done-3c",
                                         status="completed"))
        self.assert_silent(self.run_hook())


class InjectTest(AdvisoryCase):
    """注入面：active 任务 → 单行 JSON 注入，输出仍只含恢复文本。"""

    def test_active_task_injects_single_line_json(self):
        self.write_state_file(ACTIVE_TID, task_state(ACTIVE_TID))
        ctx = self.hook_context()
        # 含 RESUME_HEADER；与纯 recovery 渲染逐字节一致（零噪音红线）
        self.assertTrue(ctx.startswith(recovery.RESUME_HEADER))
        self.assertEqual(
            ctx,
            recovery.render_resume_context(
                recovery.build_recovery_summary(self.repo)))
        self.assertIn("Task: " + ACTIVE_TID, ctx)
        self.assertIn("Next action: await_submit", ctx)
        self.assertNotIn("QUOTA CLOCK ADVISORY", ctx)

    def test_active_task_hint_is_actionable(self):
        self.write_state_file(ACTIVE_TID, task_state(ACTIVE_TID))
        ctx = self.hook_context()
        # 每个下一步动作都有可操作提示：fresh 任务 → await_submit 提示
        self.assertIn(
            "Hint: No batch has been compiled yet", ctx)
        self.assertIn(
            "reserve " + ACTIVE_TID + " --batch 1", ctx)


class LegacyOnlyTest(AdvisoryCase):
    """旧账本面：只有 needs_migration 盘面也注入（NOTE: 行）。"""

    def test_legacy_only_injects_with_note_line(self):
        # 无 schema 键 → pre-3.2 旧账本：needs_migration 桶，不进
        # tasks；钩子仍注入（NOTE: 行）且 exit 0
        self.write_state_file(LEGACY_TID, task_state(LEGACY_TID,
                                                     schema=False))
        ctx = self.hook_context()
        self.assertTrue(ctx.startswith(recovery.RESUME_HEADER))
        self.assertIn("NOTE: 1 ledger(s) from an earlier version", ctx)
        self.assertIn(LEGACY_TID, ctx)
        self.assertNotIn("Task: ", ctx)
        # 与纯 recovery 渲染逐字节一致（输出仍只含恢复文本）
        self.assertEqual(
            ctx,
            recovery.render_resume_context(
                recovery.build_recovery_summary(self.repo)))

    def test_legacy_plus_active_task_both_reported(self):
        # 旧账本 + active 任务同盘：任务小节与 NOTE 行并存
        self.write_state_file(LEGACY_TID, task_state(LEGACY_TID,
                                                     schema=False))
        self.write_state_file(ACTIVE_TID, task_state(ACTIVE_TID))
        ctx = self.hook_context()
        self.assertIn("Task: " + ACTIVE_TID, ctx)
        self.assertIn("NOTE: 1 ledger(s) from an earlier version", ctx)
        self.assertIn(LEGACY_TID, ctx)


class WitnessConcurrencyTest(AdvisoryCase):
    """M14 会话见证并发写（进程内装置：importlib 直装钩子模块）。

    写入经 runtime.durable_io.atomic_write_json：每次调用唯一临时名
    （pid + uuid4）+ os.replace——两个会话同时启动不再共抢固定临时
    名，读者只见完整旧文或完整新文；文件仍为单行 JSON 且 session_id
    键在前。多轮并发验证（M14 回归锚）。
    """

    def setUp(self):
        AdvisoryCase.setUp(self)
        spec = importlib.util.spec_from_file_location(
            "session_start_under_test", str(SESSION_START))
        self.hook = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(self.hook)

    def test_two_threads_leave_valid_single_line_witness(self):
        # 两线程并发写见证（每线程写五轮），读回永远是合法单行 JSON，
        # 键序 session_id → updated_at
        for _round in range(5):
            results = []

            def writer(sid):
                with mock.patch.dict(
                        os.environ, {"ZCODE_PROJECT_DIR": self.repo}):
                    self.hook.write_session_witness(sid)
                results.append(sid)

            threads = [threading.Thread(
                target=writer, args=("sess_concurrent-%d" % index,))
                for index in range(2)]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join()
            self.assertEqual(len(results), 2)
            witness_path = (Path(self.repo) / ".glm-conductor"
                            / "session-witness.json")
            raw = witness_path.read_text(encoding="utf-8")
            self.assertNotIn("\n", raw)
            payload = json.loads(raw)
            self.assertEqual(list(payload.keys()),
                             ["session_id", "updated_at"])
            self.assertTrue(payload["session_id"].startswith("sess_"))


class BudgetExhaustedTest(AdvisoryCase):
    """M11 预算耗尽的注入截停（进程内装置：时钟打桩）。

    deadline = 首调 time.monotonic() + 4.4s；恢复发现前再查时钟已超
    界 → stderr 一行 ENFORCEMENT DEGRADED、stdout 恒空、exit 0，
    build_recovery_summary 不被调用（注入整段跳过）。
    """

    def setUp(self):
        AdvisoryCase.setUp(self)
        spec = importlib.util.spec_from_file_location(
            "session_start_under_test", str(SESSION_START))
        self.hook = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(self.hook)

    def test_deadline_passed_skips_injection(self):
        self.write_state_file(ACTIVE_TID, task_state(ACTIVE_TID))
        clock = iter([0.0] + [10.0] * 8)
        err = io.StringIO()
        out = io.StringIO()
        with mock.patch.dict(
                os.environ,
                {"ZCODE_PROJECT_DIR": self.repo,
                 "GLM_CONDUCTOR_HOME": tempfile.mkdtemp(
                     prefix="glm-advisory-budget-")}), \
                mock.patch.object(sys, "stdin", new=io.StringIO("")), \
                mock.patch.object(sys, "stdout", new=out), \
                mock.patch.object(sys, "stderr", new=err), \
                mock.patch("time.monotonic",
                           side_effect=lambda: next(clock)), \
                mock.patch.object(recovery, "build_recovery_summary",
                                  side_effect=AssertionError(
                                      "budget check must precede recovery")):
            code = self.hook.main()
        self.assertEqual(code, 0)
        self.assertEqual(out.getvalue(), "")
        self.assertEqual(
            err.getvalue(),
            "ENFORCEMENT DEGRADED: session_start skipped the resume "
            "context: hook budget exhausted\n")

    def test_stdin_over_one_mib_does_not_disturb_hook(self):
        # M11：stdin 超过 1 MiB 只读前 MAX+1 字节、不拖垮钩子——恢复
        # 注入照常（与默认 stdin 的注入逐字节一致）
        self.write_state_file(ACTIVE_TID, task_state(ACTIVE_TID))
        huge = "x" * (1024 * 1024 + 123)
        ctx = json.loads(self.run_hook(huge).stdout.strip())[
            "hookSpecificOutput"]["additionalContext"]
        self.assertTrue(ctx.startswith(recovery.RESUME_HEADER))
        self.assertIn("Task: " + ACTIVE_TID, ctx)


if __name__ == "__main__":
    unittest.main()
