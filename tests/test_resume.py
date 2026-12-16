#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""runtime.resume 单元测试（v3 P1-A）。

运行：
    cd <repo_root> && PYTHONUTF8=1 python3 -m unittest tests.test_resume -v

全部离线（纯函数面，零 I/O 零网络）：只对纯函数断言固定 UTC 时刻，
不触真实时钟（wake_title 的本地 HH:MM 期望值用同款 astimezone 换算
现算，不硬编码墙钟、与运行环境时区解耦）。
"""

import re
import sys
import unittest
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "plugins" / "glm-conductor"))
from runtime.resume import (
    ACTION_NOOP,
    ACTION_RESUME_CANDIDATE,
    ACTION_WAITING_USER,
    arm_instruction,
    decide,
    parse_iso_utc,
    plan_wake,
    truncate_goal,
    wake_prompt,
    wake_title,
)

NOW = datetime(2026, 9, 1, 10, 0, 0, tzinfo=timezone.utc)


def wake_title_local_hhmm(wake_at_iso):
    """期望的本地 HH:MM（与 wake_title 同款 astimezone 换算现算，
    与运行环境时区解耦）。"""
    moment = parse_iso_utc(wake_at_iso)
    return moment.astimezone().strftime("%H:%M")


class TruncateGoalTests(unittest.TestCase):
    """truncate_goal 空值与截断。"""

    def test_none_and_empty_give_placeholder(self):
        self.assertEqual(truncate_goal(None), "(no goal)")
        self.assertEqual(truncate_goal(""), "(no goal)")
        self.assertEqual(truncate_goal("   "), "(no goal)")

    def test_strips_surrounding_whitespace(self):
        self.assertEqual(truncate_goal("  hello world  "), "hello world")

    def test_truncates_over_limit_with_ellipsis(self):
        goal = "a" * 70
        self.assertEqual(truncate_goal(goal), "a" * 60 + "...")
        self.assertEqual(len(truncate_goal(goal)), 63)

    def test_explicit_limit(self):
        self.assertEqual(truncate_goal("abcdefghij", limit=5), "abcde...")

    def test_exact_limit_not_truncated(self):
        self.assertEqual(truncate_goal("a" * 60), "a" * 60)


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
    """plan_wake 正常 / None / 不可解析 / 过期 / 宽限 0。"""

    def test_normal_ceil_and_wake_at_format(self):
        # reset 10:05:30 + 5 min grace = 10:10:30；now 10:00:00 →
        # 630 s → ceil(630 / 60) = 11（向上取整，floor 会得 10）
        result = plan_wake(NOW, "2026-09-01T10:05:30Z", 5)
        self.assertEqual(result["delay_minutes"], 11)
        self.assertEqual(result["wake_at"], "2026-09-01T10:10:30.000Z")
        self.assertEqual(sorted(result), ["delay_minutes", "wake_at"])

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
        self.assertEqual(result["delay_minutes"], 30)
        self.assertEqual(result["wake_at"], "2026-09-01T10:30:00.000Z")

    def test_sub_minute_delay_ceil_to_one(self):
        # 30 秒余量 → ceil(0.5) = 1（delay 恒 >= 1）
        result = plan_wake(NOW, "2026-09-01T10:00:30Z", 0)
        self.assertEqual(result["delay_minutes"], 1)


class DecideTests(unittest.TestCase):
    """decide 四条分支（含 resume_block 为 None）。"""

    def test_terminal_status_gives_noop(self):
        for status in ("completed", "cancelled", "failed"):
            self.assertEqual(
                decide(status, {"mode": "auto", "count": 0, "max": 3}),
                ACTION_NOOP)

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

    def test_auto_budget_exhausted_gives_waiting_user(self):
        self.assertEqual(
            decide("running", {"mode": "auto", "count": 3, "max": 3}),
            ACTION_WAITING_USER)

    def test_auto_missing_count_max_defaults_zero(self):
        # count / max 缺省 0：0 < 0 不成立 → waiting_user
        self.assertEqual(
            decide("running", {"mode": "auto"}), ACTION_WAITING_USER)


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
    """arm_instruction 五种 action: none 原因 + 正常路径形状。"""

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

    def test_create_path_shape(self):
        wake_at = "2026-09-01T10:10:30.000Z"
        result = arm_instruction(**_arm({}))
        self.assertEqual(result["action"], "create")
        self.assertEqual(result["delay_minutes"], 11)
        self.assertEqual(result["wake_at"], wake_at)
        # k = count + 1 = 2 → k/N = 2/3 出现在 title 与 prompt
        self.assertEqual(
            result["title"],
            '%s resume "Ship v3" after quota reset (2/3)'
            % wake_title_local_hhmm(wake_at))
        self.assertIn("t-1", result["prompt"])
        self.assertIn("2/3", result["prompt"])
        self.assertIn("/repo", result["prompt"])
        self.assertIn("cli.py", result["prompt"])
        self.assertIn("--armed", result["prompt"])
        self.assertEqual(sorted(result),
                         ["action", "delay_minutes", "prompt", "title",
                          "wake_at"])

    def test_prompt_truncates_long_goal(self):
        goal = "g" * 100
        result = arm_instruction(**_arm(
            {"goal": goal,
             "resume_block": {"mode": "auto", "count": 2, "max": 3}}))
        self.assertEqual(result["action"], "create")
        self.assertIn("g" * 60 + "...", result["prompt"])
        self.assertNotIn(goal, result["prompt"])


class WakeTitleTests(unittest.TestCase):
    """wake_title 格式与本地时间口径。"""

    def test_title_format_and_local_hhmm(self):
        title = wake_title("Polish docs", "2026-09-01T10:10:30.000Z", 1, 3)
        self.assertTrue(
            re.match(r'^\d{2}:\d{2} resume "Polish docs" after quota reset'
                     r' \(1/3\)$', title), title)
        self.assertTrue(
            title.startswith(wake_title_local_hhmm(
                "2026-09-01T10:10:30.000Z")))

    def test_title_truncates_goal(self):
        title = wake_title("g" * 100, "2026-09-01T10:10:30.000Z", 2, 3)
        self.assertIn("g" * 60 + "...", title)


class WakePromptTests(unittest.TestCase):
    """wake_prompt 规格逐字模板头部与占位符填充。"""

    def test_template_head_and_placeholders(self):
        prompt = wake_prompt("t-9", "Polish docs", "/r", 1, 3, "cli.py")
        self.assertTrue(prompt.startswith(
            '[glm-conductor wake] task t-9 "Polish docs" auto-resume'
            " 1/3, repo /r."), prompt)
        self.assertIn("Step 1: run `python3 cli.py wake t-9 --repo /r`.",
                      prompt)
        self.assertIn("--armed <automation_id>", prompt)
        self.assertIn(
            "action=noop or action=waiting_user", prompt)

    def test_template_truncates_goal(self):
        prompt = wake_prompt("t-9", "h" * 100, "/r", 1, 3, "cli.py")
        self.assertIn("h" * 60 + "...", prompt)


if __name__ == "__main__":
    unittest.main()
