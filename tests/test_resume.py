#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""runtime.resume 单元测试。

运行：
    cd <repo_root> && PYTHONUTF8=1 python3 -m unittest tests.test_resume -v

全部离线（纯函数面，零 I/O 零网络）：只对纯函数断言固定 UTC 时刻，
不触真实时钟。覆盖面：模板逐字填充与 shell_word 引用口径（安全集
逐字、其余单引号包字面量）、含空格路径的唤醒行经 shlex.split 读回
路径完整、不安全字符路径（$ / 空格 / 反斜杠 / 非 ASCII / 单引号）
的唤醒行经 shlex.split 读回路径一个词且逐字还原、decide /
arm_instruction 对损坏预算字段（非普通 int）的类型闸。
"""

import shlex
import sys
import unittest
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "plugins" / "glm-conductor"))
from runtime.resume import (  # noqa: E402
    PEAK_UTC,
    ACTION_BUDGET_EXHAUSTED,
    ACTION_NOOP,
    ACTION_RESUME_CANDIDATE,
    ACTION_WAITING_USER,
    ARM_REASONS,
    PRE_TASK_WAKE_MESSAGE_TEMPLATE,
    WAKE_MESSAGE_TEMPLATE,
    armed_line,
    arm_instruction,
    decide,
    in_peak,
    parse_iso_utc,
    peak_end,
    plan_timer,
    plan_wake,
    pre_task_instruction,
    shell_single_quote,
    shell_word,
    shift_out_of_peak,
    wake_message,
)

NOW = datetime(2026, 9, 1, 10, 0, 0, tzinfo=timezone.utc)

# 高峰配置基准（config.DEFAULTS 的三键缺省值；2026-09-01 是星期二，
# 14:00–18:00 UTC+8 = 06:00–10:00 UTC）
PEAK_DAYS = [1, 2, 3, 4, 5]
PEAK_WINDOWS = [["14:00", "18:00"]]
PEAK_ON = {"skip_peak_hours": True, "peak_days": PEAK_DAYS,
           "peak_windows": PEAK_WINDOWS}
PEAK_OFF = {"skip_peak_hours": False, "peak_days": PEAK_DAYS,
            "peak_windows": PEAK_WINDOWS}

# 病态相邻窗口 + 全周高峰：两窗口之间只隔 5 分钟宽限、一周七天全为
# 高峰，推迟循环耗尽后时刻仍落在窗口内——无法推出高峰的契约输入
PATHOLOGICAL_PEAK = {
    "skip_peak_hours": True,
    "peak_days": [1, 2, 3, 4, 5, 6, 7],
    "peak_windows": [["00:00", "13:55"], ["14:00", "23:59"]],
}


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


class InPeakTests(unittest.TestCase):
    """in_peak 边界（左闭右开 / 周末 / peak_days 之外的星期）。"""

    def test_start_boundary_is_in_window(self):
        # 14:00 UTC+8（06:00Z）左端点算窗口内
        self.assertTrue(in_peak(
            datetime(2026, 9, 1, 6, 0, tzinfo=timezone.utc),
            PEAK_DAYS, PEAK_WINDOWS))

    def test_mid_window_true(self):
        self.assertTrue(in_peak(
            datetime(2026, 9, 1, 7, 0, tzinfo=timezone.utc),
            PEAK_DAYS, PEAK_WINDOWS))

    def test_end_boundary_is_outside_window(self):
        # 18:00 UTC+8（10:00Z）右端点不算窗口内（左闭右开）
        self.assertFalse(in_peak(
            datetime(2026, 9, 1, 10, 0, tzinfo=timezone.utc),
            PEAK_DAYS, PEAK_WINDOWS))

    def test_outside_window_hours(self):
        self.assertFalse(in_peak(
            datetime(2026, 9, 1, 5, 59, tzinfo=timezone.utc),
            PEAK_DAYS, PEAK_WINDOWS))
        self.assertFalse(in_peak(
            datetime(2026, 9, 1, 11, 0, tzinfo=timezone.utc),
            PEAK_DAYS, PEAK_WINDOWS))

    def test_weekend_not_peak(self):
        # 2026-09-05 是星期六：14:30 UTC+8 也不算高峰
        self.assertFalse(in_peak(
            datetime(2026, 9, 5, 6, 30, tzinfo=timezone.utc),
            PEAK_DAYS, PEAK_WINDOWS))

    def test_weekday_outside_peak_days(self):
        # peak_days = [3]（只星期三）：星期二不算、星期三算
        self.assertFalse(in_peak(
            datetime(2026, 9, 1, 7, 0, tzinfo=timezone.utc),
            [3], PEAK_WINDOWS))
        self.assertTrue(in_peak(
            datetime(2026, 9, 2, 7, 0, tzinfo=timezone.utc),
            [3], PEAK_WINDOWS))


class PeakEndTests(unittest.TestCase):
    """peak_end 窗口内返回结束时刻 / 窗口外返回 None。"""

    def test_returns_window_end_same_day(self):
        # 星期二 15:00 UTC+8 → 窗口结束 18:00 UTC+8（= 10:00Z，
        # PEAK_UTC 形态）
        end = peak_end(
            datetime(2026, 9, 1, 7, 0, tzinfo=timezone.utc),
            PEAK_DAYS, PEAK_WINDOWS)
        self.assertEqual(end, datetime(2026, 9, 1, 18, 0, tzinfo=PEAK_UTC))
        self.assertEqual(end,
                         datetime(2026, 9, 1, 10, 0, tzinfo=timezone.utc))
        self.assertEqual(end.utcoffset(), PEAK_UTC.utcoffset(None))

    def test_outside_window_returns_none(self):
        self.assertIsNone(peak_end(
            datetime(2026, 9, 1, 11, 0, tzinfo=timezone.utc),
            PEAK_DAYS, PEAK_WINDOWS))

    def test_weekend_returns_none(self):
        self.assertIsNone(peak_end(
            datetime(2026, 9, 5, 6, 30, tzinfo=timezone.utc),
            PEAK_DAYS, PEAK_WINDOWS))


class ShiftOutOfPeakTests(unittest.TestCase):
    """shift_out_of_peak 推迟 + skipped 标记 / 相邻窗口连续跳过 /
    无法推出高峰的 unresolved 标记。"""

    def test_shifts_to_window_end_plus_grace(self):
        # 星期二 15:00 UTC+8 → 18:05 UTC+8（窗口结束 + 5 分钟宽限）
        shifted, skipped, unresolved = shift_out_of_peak(
            datetime(2026, 9, 1, 7, 0, tzinfo=timezone.utc),
            PEAK_DAYS, PEAK_WINDOWS, 5)
        self.assertTrue(skipped)
        self.assertFalse(unresolved)
        self.assertEqual(shifted,
                         datetime(2026, 9, 1, 10, 5, tzinfo=timezone.utc))

    def test_outside_peak_unchanged(self):
        moment = datetime(2026, 9, 1, 11, 0, tzinfo=timezone.utc)
        shifted, skipped, unresolved = shift_out_of_peak(
            moment, PEAK_DAYS, PEAK_WINDOWS, 5)
        self.assertFalse(skipped)
        self.assertFalse(unresolved)
        self.assertEqual(shifted, moment)

    def test_adjacent_windows_skipped_consecutively(self):
        # 13:30 UTC+8 落在第一窗口 → 15:05 落在相邻第二窗口 → 18:05
        # 出窗；两次推迟经同一循环连续吸收，skipped 仍为 True
        shifted, skipped, unresolved = shift_out_of_peak(
            datetime(2026, 9, 1, 5, 30, tzinfo=timezone.utc),
            PEAK_DAYS,
            [["13:00", "15:00"], ["15:00", "18:00"]], 5)
        self.assertTrue(skipped)
        self.assertFalse(unresolved)
        self.assertEqual(shifted,
                         datetime(2026, 9, 1, 10, 5, tzinfo=timezone.utc))

    def test_unresolved_when_windows_chain_cannot_exit(self):
        # 病态相邻窗口（两窗口间只隔 5 分钟宽限）+ 全周高峰：正午
        # （12:00 UTC+8）经三次推迟仍在窗口内 → (时刻, True, True)，
        # 调用方据此识别为未解决
        shifted, skipped, unresolved = shift_out_of_peak(
            datetime(2026, 9, 1, 4, 0, tzinfo=timezone.utc),
            PATHOLOGICAL_PEAK["peak_days"],
            PATHOLOGICAL_PEAK["peak_windows"], 5)
        self.assertTrue(skipped)
        self.assertTrue(unresolved)
        self.assertEqual(shifted,
                         datetime(2026, 9, 2, 6, 0, tzinfo=timezone.utc))


class PlanWakePeakTests(unittest.TestCase):
    """plan_wake 的 peak 参数：关闭时逐字段同现状、启用时跳峰标记。"""

    def test_peak_none_identical_to_current(self):
        # peak=None：返回 dict 恰两键，与不跳峰逐字段一致
        result = plan_wake(NOW, "2026-09-01T10:05:30Z", 5)
        self.assertEqual(result, {"delay_seconds": 630,
                                  "wake_at": "2026-09-01T10:10:30.000Z"})

    def test_skip_disabled_identical_to_current(self):
        # skip_peak_hours 为假：同样恰两键（不带 skipped_peak）
        result = plan_wake(NOW, "2026-09-01T10:05:30Z", 5, peak=PEAK_OFF)
        self.assertEqual(result, {"delay_seconds": 630,
                                  "wake_at": "2026-09-01T10:10:30.000Z"})

    def test_enabled_in_window_shifts_and_flags(self):
        # 星期二 07:30Z（15:30 UTC+8）reset + 5 分钟宽限 = 07:35Z 落在
        # 窗口内 → 推迟到 18:05 UTC+8（10:05Z）；wake_at 晚于窗口结束
        now = datetime(2026, 9, 1, 7, 0, tzinfo=timezone.utc)
        result = plan_wake(now, "2026-09-01T07:30:00Z", 5, peak=PEAK_ON)
        self.assertEqual(result, {
            "delay_seconds": 11100,
            "wake_at": "2026-09-01T10:05:00.000Z",
            "skipped_peak": True,
            "reset_delay_seconds": 2100})
        wake_at = parse_iso_utc(result["wake_at"])
        self.assertGreater(wake_at,
                           datetime(2026, 9, 1, 10, 0,
                                    tzinfo=timezone.utc))

    def test_enabled_outside_window_skipped_false(self):
        # 启用但唤醒不在窗口内：skipped_peak 键在、值为 False
        result = plan_wake(NOW, "2026-09-01T10:05:30Z", 5, peak=PEAK_ON)
        self.assertEqual(result, {
            "delay_seconds": 630,
            "wake_at": "2026-09-01T10:10:30.000Z",
            "skipped_peak": False,
            "reset_delay_seconds": 630})

    def test_unresolvable_windows_return_peak_unresolved(self):
        # 病态相邻窗口 + 全周高峰：推迟循环耗尽后仍落在窗口内 →
        # 恰一键 {"peak_unresolved": True}（仍不返回 None）
        result = plan_wake(datetime(2026, 9, 1, 3, 30, tzinfo=timezone.utc),
                           "2026-09-01T03:55:00Z", 5,
                           peak=PATHOLOGICAL_PEAK)
        self.assertEqual(result, {"peak_unresolved": True})

    def test_expired_reset_still_none(self):
        self.assertIsNone(
            plan_wake(NOW, "2026-09-01T09:00:00Z", 5, peak=PEAK_ON))


class DecideTests(unittest.TestCase):
    """decide 五条分支（含 resume_block 为 None；waiting_user）。"""

    def test_terminal_status_gives_noop(self):
        for status in ("completed", "cancelled", "failed"):
            self.assertEqual(
                decide(status, {"mode": "auto", "count": 0, "max": 3}),
                ACTION_NOOP)

    def test_waiting_user_is_not_a_resume_candidate(self):
        # waiting_user 不是续跑候选——即使 auto 且预算有剩，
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
        # active 的 auto 任务预算用完 ≠ 已停下等用户——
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

    def test_waiting_user(self):
        # waiting_user 任务不给计时器
        result = arm_instruction(**_arm({"status": "waiting_user"}))
        self.assertEqual(result,
                         {"action": "none", "reason": "waiting_user"})

    def test_waiting_user_precedes_manual(self):
        # 排序锚：waiting_user 分支在 manual 之前——resume_block 为
        # None（mode 按 manual）时仍报 waiting_user
        result = arm_instruction(**_arm(
            {"status": "waiting_user", "resume_block": None}))
        self.assertEqual(result,
                         {"action": "none", "reason": "waiting_user"})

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
                  " wake t-1 --resume --carrier %s --repo /repo" \
                  % result["carrier_id"]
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
            ["action", "carrier_id", "command", "delay_seconds",
             "message", "wake_at"])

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


class ArmInstructionPeakTests(unittest.TestCase):
    """arm_instruction 的 peak 参数：跳峰标记、推迟后的 too-far 检查。

    基准时刻取星期二 07:00Z（15:00 UTC+8，高峰窗口内）——NOW（10:00Z
    = 18:00 UTC+8）恰在窗口右端点之外，规划出的 wake_at 会落在窗口
    外，无法覆盖跳峰路径。
    """

    def test_peak_enabled_skips_and_flags(self):
        # reset 07:30Z + 5 分钟宽限 = 07:35Z（15:35 UTC+8）在窗口内 →
        # 推迟到 10:05Z（18:05 UTC+8），输出带 skipped_peak: True
        result = arm_instruction(**_arm({
            "now": datetime(2026, 9, 1, 7, 0, tzinfo=timezone.utc),
            "reset_at": "2026-09-01T07:30:00Z",
            "peak": PEAK_ON,
        }))
        message = "[glm-conductor wake] task t-1: run python3 cli.py" \
                  " wake t-1 --resume --carrier %s --repo /repo" \
                  % result["carrier_id"]
        self.assertEqual(result["action"], "background")
        self.assertIs(result["skipped_peak"], True)
        self.assertEqual(result["delay_seconds"], 11100)
        self.assertEqual(result["wake_at"], "2026-09-01T10:05:00.000Z")
        self.assertTrue(result["command"].startswith("sleep 11100; echo "))
        self.assertTrue(result["command"].endswith("'" + message + "'"))

    def test_peak_disabled_keeps_current_shape(self):
        # skip_peak_hours 为假：不推迟、不带 skipped_peak 键（现有
        # 输出形状不变）
        result = arm_instruction(**_arm({
            "now": datetime(2026, 9, 1, 7, 0, tzinfo=timezone.utc),
            "reset_at": "2026-09-01T07:30:00Z",
            "peak": PEAK_OFF,
        }))
        self.assertEqual(result["action"], "background")
        self.assertNotIn("skipped_peak", result)
        self.assertEqual(result["delay_seconds"], 2100)
        self.assertEqual(result["wake_at"], "2026-09-01T07:35:00.000Z")

    def test_reset_too_far_after_shift(self):
        # F1 修复：六小时上限按「到重置的距离」判定——工作日 12:00
        # （UTC+8）武装、重置 14:30（UTC+8，在窗口内）→ 推迟到 18:05
        # （10:05Z），推迟后 delay 21900 s > 21600 但推迟前距离 9300 s
        # 在上限内 → 照常武装（修复前同一输入被静默取消 reset_too_
        # far）；关闭跳峰时同一输入不推迟、delay 9300 照常武装
        kwargs = {
            "now": datetime(2026, 9, 1, 4, 0, tzinfo=timezone.utc),
            "reset_at": "2026-09-01T06:30:00Z",
        }
        result = arm_instruction(**_arm(dict(kwargs, peak=PEAK_ON)))
        self.assertEqual(result["action"], "background")
        self.assertIs(result["skipped_peak"], True)
        self.assertEqual(result["wake_at"], "2026-09-01T10:05:00.000Z")
        self.assertGreater(result["delay_seconds"], 21600)
        result = arm_instruction(**_arm(dict(kwargs, peak=PEAK_OFF)))
        self.assertEqual(result["action"], "background")
        self.assertEqual(result["delay_seconds"], 9300)

    def test_reset_too_far_before_shift_exceeds_six_hours(self):
        # 推迟前的「到重置的距离」超过六小时 → reset_too_far：09:00
        # （UTC+8）武装、重置 15:30（UTC+8）→ 推迟前距离 6 小时 35 分
        # （23700 s）> 21600，与推迟无关
        result = arm_instruction(**_arm({
            "now": datetime(2026, 9, 1, 1, 0, tzinfo=timezone.utc),
            "reset_at": "2026-09-01T07:30:00Z",
            "peak": PEAK_ON,
        }))
        self.assertEqual(result,
                         {"action": "none", "reason": "reset_too_far"})

    def test_reset_too_far_absolute_cap_after_resolved_shift(self):
        # 三十小时绝对上限独立生效：单窗口 [22:00, 23:50]（全周高峰）
        # + 宽限 15 分钟——推迟后的唤醒落在次日 00:05（窗口外，推迟
        # 成功），delay 111870 s > 108000，而推迟前距离仅 21570 s（六
        # 小时闸放行）→ 仍报 reset_too_far
        absolute_cap_peak = {
            "skip_peak_hours": True,
            "peak_days": [1, 2, 3, 4, 5, 6, 7],
            "peak_windows": [["22:00", "23:50"]],
        }
        result = arm_instruction(**_arm({
            "now": datetime(2026, 8, 31, 9, 0, 30, tzinfo=timezone.utc),
            "reset_at": "2026-09-01T14:45:00Z",
            "grace_minutes": 15,
            "peak": absolute_cap_peak,
        }))
        self.assertEqual(result,
                         {"action": "none", "reason": "reset_too_far"})

    def test_peak_window_unresolved_declines_arm(self):
        # 病态相邻窗口 + 全周高峰：推迟循环耗尽后仍落在窗口内 →
        # 不武装，报 peak_window_unresolved；即便推迟前的「到重置的
        # 距离」也超六小时（reset_too_far 的条件同时成立），仍报
        # peak_window_unresolved——该判定排在 reset_too_far 两步之前
        result = arm_instruction(**_arm({
            "now": datetime(2026, 8, 31, 21, 55, tzinfo=timezone.utc),
            "reset_at": "2026-09-01T03:55:00Z",
            "peak": PATHOLOGICAL_PEAK,
        }))
        self.assertEqual(result,
                         {"action": "none",
                          "reason": "peak_window_unresolved"})

    def test_all_decline_reasons_belong_to_arm_reasons(self):
        # 全部拒绝路径的 reason 都属于 ARM_REASONS（原因码单一出处）
        cases = [
            ({"status": "completed"}, PEAK_ON),
            ({"status": "waiting_user"}, PEAK_ON),
            ({"resume_block": None}, PEAK_ON),
            ({"resume_block": {"mode": "auto", "count": 0, "max": 0}},
             PEAK_ON),
            ({"resume_block": {"mode": "auto", "count": 3, "max": 3}},
             PEAK_ON),
            ({"reset_at": None}, PEAK_ON),
            ({"reset_at": "2026-09-01T16:06:00Z"}, PEAK_ON),
        ]
        for overrides, peak in cases:
            result = arm_instruction(**_arm(dict(overrides, peak=peak)))
            self.assertEqual(result["action"], "none")
            self.assertIn(result["reason"], ARM_REASONS)
        # 第 8 条拒绝路径：病态窗口 → peak_window_unresolved
        result = arm_instruction(**_arm({
            "now": datetime(2026, 9, 1, 3, 30, tzinfo=timezone.utc),
            "reset_at": "2026-09-01T03:55:00Z",
            "peak": PATHOLOGICAL_PEAK,
        }))
        self.assertEqual(result["action"], "none")
        self.assertEqual(result["reason"], "peak_window_unresolved")
        self.assertIn("peak_window_unresolved", ARM_REASONS)

    def test_nine_adjacent_windows_all_skipped(self):
        # 首尾相接的 9 个窗口被连续跳过：循环上限 len(windows) + 1
        # 恰够吸收整条链，结果落在所有窗口之外（18:05 UTC+8 = 10:05Z）
        windows = [["%02d:00" % hour, "%02d:00" % (hour + 2)]
                   for hour in range(0, 18, 2)]
        shifted, skipped, unresolved = shift_out_of_peak(
            datetime(2026, 8, 31, 16, 30, tzinfo=timezone.utc),
            [1, 2, 3, 4, 5, 6, 7], windows, 5)
        self.assertTrue(skipped)
        self.assertFalse(unresolved)
        self.assertEqual(shifted,
                         datetime(2026, 9, 1, 10, 5, tzinfo=timezone.utc))


class ArmCarrierTests(unittest.TestCase):
    """唤醒载体标识：background 结果带 carrier_id 且进消息与命令。"""

    def test_background_result_carries_carrier_id(self):
        # carrier_id = uuid4().hex：32 位十六进制小写
        result = arm_instruction(**_arm({}))
        self.assertEqual(result["action"], "background")
        self.assertEqual(len(result["carrier_id"]), 32)
        int(result["carrier_id"], 16)
        self.assertEqual(result["carrier_id"],
                         result["carrier_id"].lower())

    def test_message_and_command_carry_carrier_flag(self):
        # message 与 command 都含 "--resume --carrier <该 id>"
        result = arm_instruction(**_arm({}))
        carrier = result["carrier_id"]
        self.assertIn("--resume --carrier " + carrier, result["message"])
        self.assertIn("--resume --carrier " + carrier, result["command"])

    def test_consecutive_plans_mint_distinct_carriers(self):
        # 同一任务连续两次规划 → 不同的 carrier_id（每次武装重新 mint）
        first = arm_instruction(**_arm({}))
        second = arm_instruction(**_arm({}))
        self.assertEqual(first["action"], "background")
        self.assertEqual(second["action"], "background")
        self.assertNotEqual(first["carrier_id"], second["carrier_id"])

    def test_none_results_have_no_carrier_id_key(self):
        # 非 background 的结果不带 carrier_id 键（拒绝路径恒两键）
        for overrides in (
                {"status": "completed"},
                {"status": "waiting_user"},
                {"resume_block": None},
                {"resume_block": {"mode": "auto", "count": 0, "max": 0}},
                {"reset_at": None},
        ):
            result = arm_instruction(**_arm(dict(overrides)))
            self.assertEqual(result["action"], "none")
            self.assertNotIn("carrier_id", result)


class BudgetTypeGuardTests(unittest.TestCase):
    """损坏预算字段（非普通 int）不抛 TypeError：decide → noop、
    arm_instruction → none + budget_zero（坏 max）/ budget_exhausted
    （坏 count）。"""

    def test_decide_bad_count_gives_noop(self):
        for count in ("1", None, 1.5, True):
            self.assertEqual(
                decide("running", {"mode": "auto", "count": count,
                                   "max": 3}),
                ACTION_NOOP, repr(count))

    def test_decide_bad_max_gives_noop(self):
        for maximum in ("3", None, 1.5, True):
            self.assertEqual(
                decide("running", {"mode": "auto", "count": 0,
                                   "max": maximum}),
                ACTION_NOOP, repr(maximum))

    def test_arm_bad_max_gives_budget_zero(self):
        for maximum in ("3", None, 1.5, True):
            result = arm_instruction(**_arm(
                {"resume_block": {"mode": "auto", "count": 0,
                                  "max": maximum}}))
            self.assertEqual(
                result, {"action": "none", "reason": "budget_zero"},
                repr(maximum))

    def test_arm_bad_count_gives_budget_exhausted(self):
        for count in ("1", None, 1.5, True):
            result = arm_instruction(**_arm(
                {"resume_block": {"mode": "auto", "count": count,
                                  "max": 3}}))
            self.assertEqual(
                result, {"action": "none", "reason": "budget_exhausted"},
                repr(count))

    def test_arm_plain_int_budget_still_arms_and_exhausts(self):
        # 普通 int 预算：既有判定逐字不变（0/3 仍武装；3/3 仍 exhausted）
        armed = arm_instruction(**_arm(
            {"resume_block": {"mode": "auto", "count": 0, "max": 3}}))
        self.assertEqual(armed["action"], "background")
        exhausted = arm_instruction(**_arm(
            {"resume_block": {"mode": "auto", "count": 3, "max": 3}}))
        self.assertEqual(exhausted,
                         {"action": "none", "reason": "budget_exhausted"})

    def test_negative_plain_int_keeps_today_behavior(self):
        # 负的普通 int 不在本块的范围规则内：max=-1 走既有 max <= 0 闸
        result = arm_instruction(**_arm(
            {"resume_block": {"mode": "auto", "count": 0, "max": -1}}))
        self.assertEqual(result,
                         {"action": "none", "reason": "budget_zero"})
        self.assertEqual(
            decide("running", {"mode": "auto", "count": -2, "max": 3}),
            ACTION_RESUME_CANDIDATE)

    def test_none_and_non_dict_block_keep_today_values(self):
        # None / 非 dict 块：mode 按 manual、缺省 count/max 为普通 int
        # 0 —— 返回值与既有完全一致
        self.assertEqual(
            arm_instruction(**_arm({"resume_block": None})),
            {"action": "none", "reason": "manual"})
        self.assertEqual(
            arm_instruction(**_arm({"resume_block": "garbage"})),
            {"action": "none", "reason": "manual"})
        self.assertEqual(decide("running", "garbage"), ACTION_NOOP)


class SpacedPathWakeLineTests(unittest.TestCase):
    """含空格路径的唤醒行（L9）：shlex.split 读回后路径仍是完整一词，
    command 仍是 "sleep <n>; echo <单引号字面量>"。"""

    CLI_PATH = "C:/Users/Me Myself/z/cli.py"
    SPACED_REPO = "/r repo"

    def test_arm_message_splits_back_with_path_intact(self):
        result = arm_instruction(**_arm({"repo_root": self.SPACED_REPO,
                                         "cli_path": self.CLI_PATH}))
        self.assertEqual(result["action"], "background")
        parts = shlex.split(result["message"])
        self.assertEqual(
            parts,
            ["[glm-conductor", "wake]", "task", "t-1:", "run", "python3",
             self.CLI_PATH, "wake", "t-1", "--resume", "--carrier",
             result["carrier_id"], "--repo", self.SPACED_REPO])
        self.assertEqual(
            result["command"],
            "sleep %d; echo %s" % (result["delay_seconds"],
                                   shell_single_quote(result["message"])))

    def test_pre_task_message_splits_back_with_path_intact(self):
        plan = pre_task_instruction(self.CLI_PATH, self.SPACED_REPO,
                                    now=NOW,
                                    reset_at="2026-09-01T10:05:30Z",
                                    grace_minutes=5, auto=True,
                                    max_resumes=3)
        self.assertEqual(plan["action"], "background")
        parts = shlex.split(plan["message"])
        self.assertEqual(
            parts,
            ["[glm-conductor", "wake]", "pre-task", "timer:", "run",
             "python3", self.CLI_PATH, "wake", "--pre-task", "--carrier",
             plan["carrier_id"], "--repo", self.SPACED_REPO])
        self.assertEqual(
            plan["command"],
            "sleep %d; echo %s" % (plan["delay_seconds"],
                                   shell_single_quote(plan["message"])))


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


class ShellWordTests(unittest.TestCase):
    """shell_word：安全集原样返回、其余包成单引号字面量。"""

    def test_safe_words_pass_through_unchanged(self):
        # 安全集（字母数字 _ . / : @ % + = , -）逐字原样返回：今天在用
        # 的路径（cli.py / /repo / C:/repo 形态）全在其中
        for text in ("cli.py", "/repo", "C:/repo", "a-b_c.d:e@f%g+h=i,j"):
            self.assertEqual(shell_word(text), text, text)

    def test_path_with_space_is_single_quoted(self):
        self.assertEqual(shell_word("C:/Users/Me Myself/z/cli.py"),
                         "'C:/Users/Me Myself/z/cli.py'")

    def test_embedded_single_quote_becomes_quote_form(self):
        # 路径内嵌单引号 → '"'"' 转写形态
        self.assertEqual(shell_word("/o'brien/repo"),
                         "'/o'\"'\"'brien/repo'")

    def test_empty_string_becomes_empty_literal(self):
        self.assertEqual(shell_word(""), "''")

    def test_unsafe_characters_are_quoted(self):
        # $、括号、反斜杠、非 ASCII 都不在安全集 → 单引号字面量
        for text in ("/a$(boom)", "/a(b)", "C:\\repo", "/仓库"):
            self.assertEqual(shell_word(text), shell_single_quote(text))

    def test_wake_line_splits_back_unsafe_path_as_one_word(self):
        # L9 收尾：不安全字符路径（$ / 空格 / 反斜杠 / 非 ASCII / 单引
        # 号）包成单引号字面量后，整条唤醒行经 shlex.split 读回时路径
        # 仍是一个词、逐字还原（不丢空格、不做变量展开、不裂词）。
        # cli_path 与 repo_root 两个槽位逐一验证。
        for path in ("$HOME/x y", "C:\\repo", "/仓库", "/o'brien"):
            for slot in ("cli_path", "repo_root"):
                if slot == "cli_path":
                    line = wake_message("t-9", "/r", path, "c0ffee01")
                else:
                    line = wake_message("t-9", path, "cli.py", "c0ffee01")
                parts = shlex.split(line)
                self.assertEqual(parts.count(path), 1,
                                 (slot, path, parts))
                self.assertIn(path, parts, (slot, path, parts))


class WakeMessageTests(unittest.TestCase):
    """wake_message 规格逐字模板与占位符填充（载体标识进消息）。"""

    def test_template_is_spec_verbatim(self):
        self.assertEqual(
            WAKE_MESSAGE_TEMPLATE,
            "[glm-conductor wake] task {task_id}: run python3"
            " {cli_path} wake {task_id} --resume --carrier"
            " {carrier_id} --repo {repo_root}")

    def test_placeholders_filled_verbatim(self):
        self.assertEqual(
            wake_message("t-9", "/r", "cli.py", "c0ffee01"),
            "[glm-conductor wake] task t-9: run python3 cli.py"
            " wake t-9 --resume --carrier c0ffee01 --repo /r")

    def test_spaced_paths_quoted_rest_of_line_unchanged(self):
        # L9：含空格的 cli_path / repo_root 单引号包字面量，行的其余
        # 部分与既有输出一致
        self.assertEqual(
            wake_message("t-9", "/r repo",
                         "C:/Users/Me Myself/z/cli.py", "c0ffee01"),
            "[glm-conductor wake] task t-9: run python3"
            " 'C:/Users/Me Myself/z/cli.py' wake t-9 --resume --carrier"
            " c0ffee01 --repo '/r repo'")

    def test_quote_inside_path_becomes_quote_form(self):
        # 路径内嵌单引号 → '"'"' 转写；command 的 echo 参数经
        # shell_single_quote 整体包字面量后引号逐字保真
        self.assertEqual(
            wake_message("t-9", "/o'brien", "cli.py", "c0ffee01"),
            "[glm-conductor wake] task t-9: run python3 cli.py"
            " wake t-9 --resume --carrier c0ffee01"
            " --repo '/o'\"'\"'brien'")


class PlanTimerTests(unittest.TestCase):
    """plan_timer 与 arm_instruction 第 8-11 步的逐字对齐（parity）。"""

    def test_no_reset_at_parity(self):
        # reset_at=None：arm 给 none/no_reset_at，plan_timer 给
        # (None, "no_reset_at")
        armed = arm_instruction(**_arm({"reset_at": None}))
        self.assertEqual(armed, {"action": "none", "reason": "no_reset_at"})
        planned, reason = plan_timer(NOW, None, 5)
        self.assertIsNone(planned)
        self.assertEqual(reason, "no_reset_at")

    def test_unparseable_reset_parity(self):
        armed = arm_instruction(**_arm({"reset_at": "whenever"}))
        self.assertEqual(armed, {"action": "none", "reason": "no_reset_at"})
        self.assertEqual(plan_timer(NOW, "whenever", 5),
                         (None, "no_reset_at"))

    def test_expired_reset_parity(self):
        armed = arm_instruction(**_arm(
            {"reset_at": "2026-09-01T09:00:00Z",
             "resume_block": {"mode": "auto", "count": 0, "max": 3}}))
        self.assertEqual(armed, {"action": "none", "reason": "no_reset_at"})
        self.assertEqual(
            plan_timer(NOW, "2026-09-01T09:00:00Z", 5),
            (None, "no_reset_at"))

    def test_peak_window_unresolved_parity(self):
        # 病态窗口：arm 报 peak_window_unresolved，plan_timer 同因
        kwargs = {
            "now": datetime(2026, 8, 31, 21, 55, tzinfo=timezone.utc),
            "reset_at": "2026-09-01T03:55:00Z",
            "peak": PATHOLOGICAL_PEAK,
        }
        armed = arm_instruction(**_arm(kwargs))
        self.assertEqual(armed,
                         {"action": "none",
                          "reason": "peak_window_unresolved"})
        self.assertEqual(plan_timer(kwargs["now"], kwargs["reset_at"], 5,
                                    peak=PATHOLOGICAL_PEAK),
                         (None, "peak_window_unresolved"))

    def test_reset_too_far_parity_two_inputs(self):
        # 两条 reset_too_far 输入（既有用例的两条路径）：
        # (1) 无峰推迟、delay 22260 > 21600；
        # (2) 有峰推迟、推迟前「到重置的距离」23700 > 21600
        armed = arm_instruction(**_arm(
            {"reset_at": "2026-09-01T16:06:00Z"}))
        self.assertEqual(armed, {"action": "none", "reason": "reset_too_far"})
        self.assertEqual(plan_timer(NOW, "2026-09-01T16:06:00Z", 5),
                         (None, "reset_too_far"))
        armed = arm_instruction(**_arm({
            "now": datetime(2026, 9, 1, 1, 0, tzinfo=timezone.utc),
            "reset_at": "2026-09-01T07:30:00Z",
            "peak": PEAK_ON,
        }))
        self.assertEqual(armed, {"action": "none", "reason": "reset_too_far"})
        self.assertEqual(
            plan_timer(datetime(2026, 9, 1, 1, 0, tzinfo=timezone.utc),
                       "2026-09-01T07:30:00Z", 5, peak=PEAK_ON),
            (None, "reset_too_far"))

    def test_armable_parity(self):
        # 可武装输入：plan_timer 给出与 arm 的 background 对象相同的
        # delay_seconds 与 wake_at
        armed = arm_instruction(**_arm({}))
        self.assertEqual(armed["action"], "background")
        planned, reason = plan_timer(NOW, "2026-09-01T10:05:30Z", 5)
        self.assertIsNone(reason)
        self.assertEqual(planned["delay_seconds"],
                         armed["delay_seconds"])
        self.assertEqual(planned["wake_at"], armed["wake_at"])

    def test_validation_mirrors_plan_wake(self):
        # now / grace_minutes 的校验与 plan_wake 同款（英文 ValueError）
        with self.assertRaises(ValueError):
            plan_timer("not-a-datetime", "2026-09-01T10:05:30Z", 5)
        with self.assertRaises(ValueError):
            plan_timer(NOW, "2026-09-01T10:05:30Z", -1)
        with self.assertRaises(ValueError):
            plan_timer(NOW, "2026-09-01T10:05:30Z", True)  # bool 不算 int


class PreTaskInstructionTests(unittest.TestCase):
    """pre_task_instruction：manual / budget_zero / no_reset_at / 背景
    对象 / skipped_peak。"""

    def test_manual(self):
        self.assertEqual(
            pre_task_instruction("cli.py", "/repo", now=NOW, reset_at=None,
                                 grace_minutes=5, auto=False),
            {"action": "none", "reason": "manual"})

    def test_budget_zero(self):
        self.assertEqual(
            pre_task_instruction("cli.py", "/repo", now=NOW, reset_at=None,
                                 grace_minutes=5, auto=True, max_resumes=0),
            {"action": "none", "reason": "budget_zero"})

    def test_no_reset_at(self):
        self.assertEqual(
            pre_task_instruction("cli.py", "/repo", now=NOW, reset_at=None,
                                 grace_minutes=5, auto=True, max_resumes=3),
            {"action": "none", "reason": "no_reset_at"})

    def test_background_object_shape(self):
        plan = pre_task_instruction("cli.py", "/repo", now=NOW,
                                    reset_at="2026-09-01T10:05:30Z",
                                    grace_minutes=5, auto=True,
                                    max_resumes=3)
        self.assertEqual(plan["action"], "background")
        self.assertEqual(
            sorted(plan),
            ["action", "carrier_id", "command", "delay_seconds",
             "message", "wake_at"])
        expected_message = PRE_TASK_WAKE_MESSAGE_TEMPLATE.format(
            cli_path="cli.py", carrier_id=plan["carrier_id"],
            repo_root="/repo")
        self.assertEqual(plan["message"], expected_message)
        self.assertIn(plan["carrier_id"], plan["message"])
        self.assertEqual(
            plan["command"],
            "sleep %d; echo %s" % (plan["delay_seconds"],
                                   shell_single_quote(plan["message"])))
        self.assertEqual(plan["wake_at"], "2026-09-01T10:10:30.000Z")

    def test_message_template_text(self):
        self.assertEqual(
            PRE_TASK_WAKE_MESSAGE_TEMPLATE,
            "[glm-conductor wake] pre-task timer: run python3 {cli_path}"
            " wake --pre-task --carrier {carrier_id} --repo {repo_root}")

    def test_skipped_peak_flag_after_postponement(self):
        # 星期二 07:00Z（15:00 UTC+8）武装、重置 07:30Z 在窗口内 →
        # 推迟到 10:05Z（18:05 UTC+8）——background 对象带 skipped_peak
        plan = pre_task_instruction(
            "cli.py", "/repo", now=datetime(2026, 9, 1, 7, 0,
                                            tzinfo=timezone.utc),
            reset_at="2026-09-01T07:30:00Z", grace_minutes=5,
            auto=True, max_resumes=3, peak=PEAK_ON)
        self.assertEqual(plan["action"], "background")
        self.assertIs(plan.get("skipped_peak"), True)
        self.assertEqual(plan["wake_at"], "2026-09-01T10:05:00.000Z")

    def test_validation_raises_value_error(self):
        with self.assertRaises(ValueError):
            pre_task_instruction("cli.py", "/repo", now="not-a-datetime",
                                 reset_at=None, grace_minutes=5)
        with self.assertRaises(ValueError):
            pre_task_instruction("cli.py", "/repo", now=NOW, reset_at=None,
                                 grace_minutes=-1)


class ArmedLineTests(unittest.TestCase):
    """armed_line 两种形态（纯字符串拼接）。"""

    def test_task_form(self):
        self.assertEqual(
            armed_line("cli.py", "t-1", "cid", "iso"),
            "python3 cli.py wake t-1 --armed cid --wake-at iso")

    def test_pre_task_form(self):
        self.assertEqual(
            armed_line("cli.py", "t-1", "cid", "iso", pre_task=True),
            "python3 cli.py wake --pre-task --armed cid --wake-at iso")


if __name__ == "__main__":
    unittest.main()
