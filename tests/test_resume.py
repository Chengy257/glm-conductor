#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""runtime.resume 单元测试（v3 P1-A / P1-C2）。

运行：
    cd <repo_root> && PYTHONUTF8=1 python3 -m unittest tests.test_resume -v

全部离线（纯函数面，零 I/O 零网络）：只对纯函数断言固定 UTC 时刻，
不触真实时钟。
"""

import sys
import unittest
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "plugins" / "glm-conductor"))
from runtime.resume import (  # noqa: E402
    ACTION_BUDGET_EXHAUSTED,
    ACTION_NOOP,
    ACTION_RESUME_CANDIDATE,
    ACTION_WAITING_USER,
    WAKE_MESSAGE_TEMPLATE,
    arm_instruction,
    decide,
    parse_iso_utc,
    plan_wake,
    shell_single_quote,
    wake_message,
)

NOW = datetime(2026, 9, 1, 10, 0, 0, tzinfo=timezone.utc)


class ParseIsoUtcTests(unittest.TestCase):
    """parse_iso_utc 三种输入形态与失败形态。"""

    def test_z_suffix_form(self):
        moment = parse_iso_utc("2026-09-01T10:00:00Z")
        self.assertEqual(moment, datetime(2026, 9, 1, 10, 0, 0,
                                          tzinfo=timezone.utc))

    def test_offset_form_converts_to_utc(self):
        moment = parse_iso_utc("2026-09-01T12:00:00+02:00")
        self.assertEqual(moment, datetime(2026, 9, 1, 10, 0, 0,
                                          tzinfo=timezone.utc))

    def test_naive_form_treated_as_utc(self):
        moment = parse_iso_utc("2026-09-01T10:00:00")
        self.assertEqual(moment, datetime(2026, 9, 1, 10, 0, 0,
                                          tzinfo=timezone.utc))

    def test_failure_shapes_return_none(self):
        self.assertIsNone(parse_iso_utc(None))
        self.assertIsNone(parse_iso_utc(""))
        self.assertIsNone(parse_iso_utc("not-a-date"))
        self.assertIsNone(parse_iso_utc(123))


class PlanWakeTests(unittest.TestCase):
    """plan_wake 整秒上取整 / None / 不可解析 / 过期 / 宽限 0。"""

    def test_normal_seconds_and_wake_at_format(self):
        # reset 10:05:30 + 5 min grace = 10:10:30；now 10:00:00 → 630 s
        result = plan_wake(NOW, "2026-09-01T10:05:30Z", 5)
        self.assertEqual(result["delay_seconds"], 630)
        self.assertEqual(result["wake_at"], "2026-09-01T10:10:30.000Z")
        self.assertEqual(sorted(result), ["delay_seconds", "wake_at"])

    def test_reset_at_none_returns_none(self):
        self.assertIsNone(plan_wake(NOW, None, 5))

    def test_unparseable_reset_returns_none(self):
        self.assertIsNone(plan_wake(NOW, "yesterday", 5))

    def test_expired_reset_returns_none(self):
        self.assertIsNone(plan_wake(NOW, "2026-09-01T09:00:00Z", 5))

    def test_wake_at_equal_now_returns_none(self):
        # wake_at <= now 边界：恰好相等也判过期
        self.assertIsNone(plan_wake(NOW, "2026-09-01T09:55:00Z", 5))

    def test_grace_zero_keeps_reset_as_wake_at(self):
        result = plan_wake(NOW, "2026-09-01T10:30:00Z", 0)
        self.assertEqual(result["delay_seconds"], 1800)
        self.assertEqual(result["wake_at"], "2026-09-01T10:30:00.000Z")

    def test_fractional_second_ceil_to_one(self):
        # 0.5 秒余量 → ceil(0.5) = 1（delay_seconds 恒 >= 1）
        result = plan_wake(NOW, "2026-09-01T10:00:00.500Z", 0)
        self.assertEqual(result["delay_seconds"], 1)


class DecideTests(unittest.TestCase):
    """decide 五条分支（含 resume_block 为 None；R1 §2 waiting_user）。"""

    def test_terminal_status_gives_noop(self):
        for status in ("completed", "cancelled", "failed"):
            self.assertEqual(
                decide(status, {"mode": "auto", "count": 0, "max": 3}),
                ACTION_NOOP)

    def test_waiting_user_is_not_a_resume_candidate(self):
        # R1 §2：waiting_user 不是续跑候选——即使 auto 且预算有剩，
        # 等用户期间计时器到点也不得判成 resume_candidate
        self.assertEqual(
            decide("waiting_user", {"mode": "auto", "count": 0, "max": 3}),
            ACTION_WAITING_USER)

    def test_manual_mode_gives_noop(self):
        self.assertEqual(
            decide("running", {"mode": "manual", "count": 0, "max": 3}),
            ACTION_NOOP)

    def test_resume_block_none_gives_noop(self):
        self.assertEqual(decide("running", None), ACTION_NOOP)

    def test_auto_under_budget_gives_candidate(self):
        self.assertEqual(
            decide("running", {"mode": "auto", "count": 1, "max": 3}),
            ACTION_RESUME_CANDIDATE)

    def test_auto_budget_exhausted_gives_budget_exhausted(self):
        # S1 §3：active 的 auto 任务预算用完 ≠ 已停下等用户——
        # budget_exhausted（wake --resume 据此停泊进 waiting_user）
        self.assertEqual(
            decide("running", {"mode": "auto", "count": 3, "max": 3}),
            ACTION_BUDGET_EXHAUSTED)

    def test_auto_missing_count_max_defaults_zero(self):
        # count / max 缺省 0：0 < 0 不成立 → budget_exhausted
        self.assertEqual(
            decide("running", {"mode": "auto"}), ACTION_BUDGET_EXHAUSTED)


def _arm(kwargs):
    """arm_instruction 参数包（t-1 / Ship v3 / /repo / cli.py 基准）。"""
    base = {
        "task_id": "t-1",
        "goal": "Ship v3",
        "status": "running",
        "resume_block": {"mode": "auto", "count": 1, "max": 3},
        "repo_root": "/repo",
        "cli_path": "cli.py",
        "now": NOW,
        "reset_at": "2026-09-01T10:05:30Z",
        "grace_minutes": 5,
    }
    base.update(kwargs)
    return base


class ArmInstructionTests(unittest.TestCase):
    """arm_instruction 的 none 原因 + background 分支形状。"""

    def test_terminal(self):
        result = arm_instruction(**_arm({"status": "completed"}))
        self.assertEqual(result, {"action": "none", "reason": "terminal"})

    def test_manual_mode(self):
        result = arm_instruction(**_arm(
            {"resume_block": {"mode": "manual", "count": 0, "max": 3}}))
        self.assertEqual(result, {"action": "none", "reason": "manual"})

    def test_resume_block_none_counts_as_manual(self):
        result = arm_instruction(**_arm({"resume_block": None}))
        self.assertEqual(result, {"action": "none", "reason": "manual"})

    def test_budget_zero(self):
        result = arm_instruction(**_arm(
            {"resume_block": {"mode": "auto", "count": 0, "max": 0}}))
        self.assertEqual(result, {"action": "none", "reason": "budget_zero"})

    def test_budget_exhausted(self):
        result = arm_instruction(**_arm(
            {"resume_block": {"mode": "auto", "count": 3, "max": 3}}))
        self.assertEqual(result, {"action": "none",
                                  "reason": "budget_exhausted"})

    def test_no_reset_at_for_none_reset(self):
        result = arm_instruction(**_arm({"reset_at": None}))
        self.assertEqual(result, {"action": "none", "reason": "no_reset_at"})

    def test_no_reset_at_for_unparseable_reset(self):
        result = arm_instruction(**_arm({"reset_at": "whenever"}))
        self.assertEqual(result, {"action": "none", "reason": "no_reset_at"})

    def test_no_reset_at_for_expired_reset(self):
        result = arm_instruction(**_arm(
            {"reset_at": "2026-09-01T09:00:00Z",
             "resume_block": {"mode": "auto", "count": 0, "max": 3}}))
        self.assertEqual(result, {"action": "none", "reason": "no_reset_at"})

    def test_background_path_shape(self):
        wake_at = "2026-09-01T10:10:30.000Z"
        result = arm_instruction(**_arm({}))
        message = "[glm-conductor wake] task t-1: run python3 cli.py" \
                  " wake t-1 --repo /repo"
        self.assertEqual(result["action"], "background")
        self.assertEqual(result["delay_seconds"], 630)
        self.assertEqual(result["wake_at"], wake_at)
        self.assertEqual(result["message"], message)
        self.assertEqual(
            result["command"],
            "sleep 630; echo %s" % shell_single_quote(message))
        # command 以 "sleep <n>; echo " 开头、以单引号包裹的 message 结尾
        self.assertTrue(result["command"].startswith("sleep 630; echo "))
        self.assertTrue(result["command"].endswith("'" + message + "'"))
        self.assertEqual(
            sorted(result),
            ["action", "command", "delay_seconds", "message", "wake_at"])

    def test_reset_too_far(self):
        # wake_at = 16:11:00 → delay = 22260 > 21600 → 不武装
        result = arm_instruction(**_arm(
            {"reset_at": "2026-09-01T16:06:00Z"}))
        self.assertEqual(result, {"action": "none", "reason": "reset_too_far"})

    def test_reset_too_far_boundary_is_exactly_six_hours(self):
        # 恰 21600 秒（6 小时）不算 too far → 照常武装
        result = arm_instruction(**_arm(
            {"reset_at": "2026-09-01T15:55:00Z"}))
        self.assertEqual(result["action"], "background")
        self.assertEqual(result["delay_seconds"], 21600)


class ShellSingleQuoteTests(unittest.TestCase):
    """shell_single_quote 三种路径。"""

    def test_plain_text(self):
        self.assertEqual(shell_single_quote("hello"), "'hello'")

    def test_embedded_single_quote(self):
        self.assertEqual(shell_single_quote("it's"),
                         "'it'\"'\"'s'")

    def test_double_quotes_and_dollar_pass_through(self):
        self.assertEqual(shell_single_quote('say "$x" ok'),
                         '\'say "$x" ok\'')


class WakeMessageTests(unittest.TestCase):
    """wake_message 规格逐字模板与占位符填充。"""

    def test_template_is_spec_verbatim(self):
        self.assertEqual(
            WAKE_MESSAGE_TEMPLATE,
            "[glm-conductor wake] task {task_id}: run python3"
            " {cli_path} wake {task_id} --repo {repo_root}")

    def test_placeholders_filled_verbatim(self):
        self.assertEqual(
            wake_message("t-9", "/r", "cli.py"),
            "[glm-conductor wake] task t-9: run python3 cli.py"
            " wake t-9 --repo /r")


if __name__ == "__main__":
    unittest.main()
