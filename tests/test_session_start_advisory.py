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
    exit 0——旧账本事实不得在恢复面静默消失。

harness：子进程直调 session_start.py（钩子快照不热加载）+
tempfile 仓库 + UTF-8 解码；GLM_CONDUCTOR_HOME 注入 tempfile 临时
目录（隔离本机用户级状态）。任务 fixture 直写 state.json 原始字节
（读路径不做 schema 校验；不经 start_task 的 git 交付观测，零子进
程——被测钩子自身也是纯本地无 git）。仅 Python 3 标准库。
"""

import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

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


if __name__ == "__main__":
    unittest.main()
