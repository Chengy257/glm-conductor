#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""runtime.continuity 单元测试。

运行：
    cd <repo_root> && python3 -X utf8 -m unittest tests.test_continuity -v

除 evaluate_task / task_owning_carrier 两组（tempdir 或临时 git 仓库
+ 隔离配置 + mock 探针）外全部离线纯函数面，只对纯函数断言固定 UTC
时刻；evaluate_task 组零网络（reset_at 显式注入，或经真实缓存文件读
reset），进程探针一律 mock 注入，绝不 spawn 真实进程表查询；
task_owning_carrier 组经共享夹具（tests.support_v32）走 task 正门在
临时 git 仓库构造武装任务——同样零网络（额度解析走离线口径）。
PlanForTests / PreTaskPlanTests 另覆盖含空格检出路径（L9）的唤醒行
引用：repo 单引号包字面量、shlex.split 读回路径完整。
"""

import os
import pathlib
import shlex
import sys
import tempfile
import time
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "plugins" / "glm-conductor"))
from tests import support_v32 as support  # noqa: E402
from runtime import config, task  # noqa: E402
from runtime.resume import shell_single_quote  # noqa: E402
from runtime.continuity import (  # noqa: E402
    CONTINUITY_STATES,
    DEFAULT_PROBE_TIMEOUT_SECONDS,
    PRE_TASK_FILE_NAME,
    PRE_TASK_KEYS,
    PROBE_RESERVE_SECONDS,
    REASON_CARRIER_NOT_RUNNING,
    REASON_CONFIG_ERROR,
    REASON_EXPIRED,
    REASON_NO_PLAN,
    REASON_NOT_ARMED,
    STATE_ARMED,
    STATE_NOT_APPLICABLE,
    STATE_OFF,
    STATE_UNARMED,
    STATE_WAIVED,
    VERDICT_KEYS,
    WORK_ACTIONS,
    _probe_allowed,
    clear_pre_task,
    clear_probe_deadline,
    cli_path_posix,
    evaluate,
    evaluate_task,
    load_pre_task,
    not_required,
    plan_for,
    pre_task_path,
    pre_task_plan,
    record_pre_task,
    repo_path_posix,
    set_probe_deadline,
    take_pre_task,
    task_owning_carrier,
    verdict_ok,
)

NOW = datetime(2026, 9, 1, 10, 0, 0, tzinfo=timezone.utc)
FUTURE_WAKE = "2026-09-01T11:00:00.000Z"   # NOW + 1h：未来的 wake_at
PAST_WAKE = "2026-09-01T09:00:00.000Z"     # NOW - 1h：已过期的 wake_at
RESET_AHEAD = "2026-09-01T10:05:30Z"       # NOW + 5.5 分钟（可武装区间）
CARRIER = "c0ffee01"                       # 武装任务样例的载体标识

# 离线缓存夹具：有效 status / fetched_at + snapshot 恰含一个未来
# five_hour 窗口（reset 在 NOW 之后 5 小时——cached_reset_at 的接线
# 用例经它读出 reset）
GOOD_CACHE = {
    "provider": "zai",
    "fetched_at": "2026-09-01T09:59:59Z",
    "status": "PRESSURE",
    "snapshot": {
        "provider": "zai", "plan_generation": "v3", "plan_level": None,
        "fetched_at": "2026-09-01T09:59:59Z", "status": None,
        "windows": [{"kind": "five_hour", "used_percent": 50.0,
                     "remaining_percent": 50.0,
                     "reset_at": "2026-09-01T15:00:00Z"}],
    },
}


def _st(overrides=None, **resume_overrides):
    """手搭任务状态 dict（evaluate 最小读 status 与 resume 两键）。"""
    block = {"mode": "auto", "count": 0, "max": 3}
    block.update(resume_overrides)
    state = {
        "task_id": "t-1",
        "goal": "Ship v3",
        "status": "running",
        "resume": block,
    }
    if overrides:
        state.update(overrides)
    return state


class VocabularyTests(unittest.TestCase):
    """词汇表与数值常量（规格逐字接口面）。"""

    def test_states_vocabulary(self):
        self.assertEqual(
            CONTINUITY_STATES,
            ("off", "not_applicable", "armed", "unarmed", "waived"))
        self.assertEqual(STATE_OFF, "off")
        self.assertEqual(STATE_NOT_APPLICABLE, "not_applicable")
        self.assertEqual(STATE_ARMED, "armed")
        self.assertEqual(STATE_UNARMED, "unarmed")
        self.assertEqual(STATE_WAIVED, "waived")

    def test_reason_vocabulary(self):
        self.assertEqual(REASON_NOT_ARMED, "not_armed")
        self.assertEqual(REASON_EXPIRED, "expired")
        self.assertEqual(REASON_CARRIER_NOT_RUNNING, "carrier_not_running")
        self.assertEqual(REASON_CONFIG_ERROR, "config_error")
        self.assertEqual(REASON_NO_PLAN, "no_plan")

    def test_work_actions_exactly_six(self):
        self.assertEqual(
            WORK_ACTIONS,
            ("await_submit", "verify_submit", "unknown", "await_accept",
             "await_review", "review_verify"))

    def test_pre_task_record_shape(self):
        self.assertEqual(PRE_TASK_FILE_NAME, "pre-task-timer.json")
        self.assertEqual(PRE_TASK_KEYS, ("armed_at", "carrier_id", "wake_at"))

    def test_verdict_keys(self):
        self.assertEqual(
            VERDICT_KEYS,
            ("carrier_id", "liveness", "reason", "required", "state",
             "wake", "wake_at"))

    def test_probe_constants(self):
        self.assertEqual(DEFAULT_PROBE_TIMEOUT_SECONDS, 2.0)
        self.assertEqual(PROBE_RESERVE_SECONDS, 1.0)


class EvaluateTests(unittest.TestCase):
    """evaluate 决策表逐行 + 边界（首中即返）。"""

    def test_row1_terminal_and_waiting_user_not_applicable(self):
        for status in ("completed", "cancelled", "failed", "waiting_user"):
            verdict = evaluate(_st({"status": status}), now=NOW,
                               plan={"action": "background"})
            self.assertEqual(
                verdict,
                {"required": False, "state": "not_applicable",
                 "reason": None, "carrier_id": None, "wake_at": None,
                 "liveness": None, "wake": None}, status)

    def test_row2_manual_mode_off(self):
        for block in (None, {"mode": "manual", "count": 0, "max": 3}):
            verdict = evaluate(_st({"resume": block}), now=NOW,
                               plan={"action": "background"})
            self.assertEqual(
                verdict,
                {"required": False, "state": "off", "reason": None,
                 "carrier_id": None, "wake_at": None, "liveness": None,
                 "wake": None}, block)

    def test_row3_armed_future_alive_gives_armed(self):
        for liveness in (None,
                         {"state": "running", "method": "cim", "pids": [1]},
                         {"state": "unknown", "method": "none", "pids": []}):
            verdict = evaluate(
                _st(wake_state="armed", carrier_id=CARRIER,
                    wake_at=FUTURE_WAKE),
                now=NOW, plan=None, liveness=liveness)
            self.assertEqual(verdict["state"], STATE_ARMED)
            self.assertIsNone(verdict["reason"])
            self.assertIsNone(verdict["wake"])
            self.assertFalse(verdict["required"])
            self.assertEqual(verdict["carrier_id"], CARRIER)
            self.assertEqual(verdict["wake_at"], FUTURE_WAKE)
            self.assertEqual(verdict["liveness"],
                             liveness["state"] if liveness else None)

    def test_row4_armed_absent_with_background_plan(self):
        plan = {"action": "background", "carrier_id": "fresh01",
                "delay_seconds": 600}
        verdict = evaluate(
            _st(wake_state="armed", carrier_id=CARRIER, wake_at=FUTURE_WAKE),
            now=NOW, plan=plan,
            liveness={"state": "absent", "method": "cim", "pids": []})
        self.assertTrue(verdict["required"])
        self.assertEqual(verdict["state"], STATE_UNARMED)
        self.assertEqual(verdict["reason"], "carrier_not_running")
        self.assertEqual(verdict["wake"], plan)
        self.assertEqual(verdict["carrier_id"], CARRIER)   # 任务自己的载体
        self.assertEqual(verdict["wake_at"], FUTURE_WAKE)
        self.assertEqual(verdict["liveness"], "absent")

    def test_row5_armed_absent_without_plan_waived_with_plan_reason(self):
        verdict = evaluate(
            _st(wake_state="armed", carrier_id=CARRIER, wake_at=FUTURE_WAKE),
            now=NOW, plan=None,
            liveness={"state": "absent", "method": "cim", "pids": []})
        self.assertFalse(verdict["required"])
        self.assertEqual(verdict["state"], STATE_WAIVED)
        self.assertEqual(verdict["reason"], REASON_NO_PLAN)
        # 计划 dict（action none）→ 用计划自带的拒绝原因
        verdict = evaluate(
            _st(wake_state="armed", carrier_id=CARRIER, wake_at=FUTURE_WAKE),
            now=NOW, plan={"action": "none", "reason": "budget_exhausted"},
            liveness={"state": "absent", "method": "cim", "pids": []})
        self.assertEqual(verdict["state"], STATE_WAIVED)
        self.assertEqual(verdict["reason"], "budget_exhausted")

    def test_row6_background_plan_not_armed_vs_expired(self):
        # wake_state 非 armed（none / fired / 缺失）→ not_armed
        for wake_state in (None, "none", "fired"):
            verdict = evaluate(
                _st(wake_state=wake_state),
                now=NOW, plan={"action": "background"},
                liveness=None)
            self.assertTrue(verdict["required"])
            self.assertEqual(verdict["state"], STATE_UNARMED)
            self.assertEqual(verdict["reason"], REASON_NOT_ARMED)
            self.assertEqual(verdict["wake"]["action"], "background")
        # wake_state 为 armed 但 wake_at 已过 → expired
        verdict = evaluate(
            _st(wake_state="armed", carrier_id=CARRIER, wake_at=PAST_WAKE),
            now=NOW, plan={"action": "background"}, liveness=None)
        self.assertTrue(verdict["required"])
        self.assertEqual(verdict["state"], STATE_UNARMED)
        self.assertEqual(verdict["reason"], REASON_EXPIRED)
        self.assertEqual(verdict["carrier_id"], CARRIER)
        self.assertEqual(verdict["wake_at"], PAST_WAKE)

    def test_row6_unparseable_wake_at_is_not_armed_and_future(self):
        # armed 但 wake_at 不可解析 → 不算 armed-且-未来（expired 语义：
        # wake_state 是 armed，照 expired 报）
        verdict = evaluate(
            _st(wake_state="armed", wake_at="yesterday"),
            now=NOW, plan={"action": "background"}, liveness=None)
        self.assertEqual(verdict["state"], STATE_UNARMED)
        self.assertEqual(verdict["reason"], REASON_EXPIRED)

    def test_row7_no_plan_gives_waived(self):
        for plan in (None, {"action": "none", "reason": "no_reset_at"},
                     {"action": "none", "reason": "budget_zero"}):
            verdict = evaluate(_st(), now=NOW, plan=plan, liveness=None)
            self.assertFalse(verdict["required"])
            self.assertEqual(verdict["state"], STATE_WAIVED)
            self.assertEqual(
                verdict["reason"],
                plan.get("reason") if plan else REASON_NO_PLAN)
            self.assertIsNone(verdict["wake"])

    def test_row7_waived_carries_task_own_carrier_id_and_wake_at(self):
        # 武装但 wake_at 已过期 + 规划不出计时器（budget 耗尽）→
        # waived：verdict 照带任务自己的 carrier_id / wake_at（waived
        # 行不再产全空 verdict；第 1 / 2 行仍是全空）
        verdict = evaluate(
            _st(wake_state="armed", carrier_id=CARRIER, wake_at=PAST_WAKE),
            now=NOW, plan={"action": "none", "reason": "budget_exhausted"},
            liveness=None)
        self.assertFalse(verdict["required"])
        self.assertEqual(verdict["state"], STATE_WAIVED)
        self.assertEqual(verdict["carrier_id"], CARRIER)
        self.assertEqual(verdict["wake_at"], PAST_WAKE)

    def test_verdict_keys_are_exactly_verdict_keys(self):
        for verdict in (
                evaluate(_st({"status": "completed"}), now=NOW, plan=None),
                evaluate(_st(), now=NOW,
                         plan={"action": "none", "reason": "manual"}),
                evaluate(_st(wake_state="armed", wake_at=FUTURE_WAKE),
                         now=NOW, plan={"action": "background"}),
        ):
            self.assertEqual(sorted(verdict), sorted(VERDICT_KEYS))

    def test_wake_at_equal_now_is_not_future(self):
        # 严格在未来：恰好等于 now 不算 armed-且-未来
        verdict = evaluate(
            _st(wake_state="armed", wake_at="2026-09-01T10:00:00.000Z"),
            now=NOW, plan={"action": "background"}, liveness=None)
        self.assertEqual(verdict["state"], STATE_UNARMED)
        self.assertEqual(verdict["reason"], REASON_EXPIRED)


class ProbeAllowedTests(unittest.TestCase):
    """_probe_allowed 预算门：探针连自身超时加保留量都放得进剩余预算才发起。"""

    def test_boundary_with_deadline(self):
        """deadline 2.5 秒后：1 秒超时放得进（→True），2 秒超时放不进（→False）。"""
        set_probe_deadline(time.monotonic() + 2.5)
        self.addCleanup(clear_probe_deadline)
        self.assertTrue(_probe_allowed(1.0))
        self.assertFalse(_probe_allowed(2.0))

    def test_no_deadline_always_allows(self):
        """未设 deadline → 恒允许（任意超时值）。"""
        clear_probe_deadline()
        self.assertTrue(_probe_allowed(1.0))
        self.assertTrue(_probe_allowed(2.0))

    def test_no_argument_call_keeps_working(self):
        """无参调用（缺省超时）保持可用——接口面。"""
        clear_probe_deadline()
        self.assertTrue(_probe_allowed())
        set_probe_deadline(time.monotonic() + 10)
        self.addCleanup(clear_probe_deadline)
        self.assertTrue(_probe_allowed())


class VerdictOkTests(unittest.TestCase):
    """verdict_ok 形状防守（键集合 / 类型 / required 双向约束）。"""

    def test_all_empty_verdict_is_ok(self):
        self.assertTrue(verdict_ok(not_required(STATE_OFF)))
        self.assertTrue(verdict_ok(not_required(STATE_WAIVED,
                                                REASON_CONFIG_ERROR)))
        self.assertTrue(verdict_ok(not_required(STATE_NOT_APPLICABLE)))

    def test_unarmed_verdict_with_plan_is_ok(self):
        verdict = {
            "required": True, "state": "unarmed", "reason": "not_armed",
            "carrier_id": None, "wake_at": None, "liveness": None,
            "wake": {"action": "background"},
        }
        self.assertTrue(verdict_ok(verdict))

    def test_non_dict_is_not_ok(self):
        self.assertFalse(verdict_ok(None))
        self.assertFalse(verdict_ok("unarmed"))
        self.assertFalse(verdict_ok([]))

    def test_missing_key_rejected(self):
        verdict = not_required(STATE_OFF)
        del verdict["carrier_id"]
        self.assertFalse(verdict_ok(verdict))

    def test_extra_key_rejected(self):
        verdict = not_required(STATE_OFF)
        verdict["extra"] = 1
        self.assertFalse(verdict_ok(verdict))

    def test_required_not_bool_rejected(self):
        verdict = dict(not_required(STATE_OFF), required=1)
        self.assertFalse(verdict_ok(verdict))
        verdict = dict(not_required(STATE_OFF), required="yes")
        self.assertFalse(verdict_ok(verdict))

    def test_unknown_state_rejected(self):
        verdict = dict(not_required(STATE_OFF), state="bogus")
        self.assertFalse(verdict_ok(verdict))

    def test_required_true_with_armed_rejected(self):
        verdict = dict(not_required(STATE_ARMED), required=True)
        self.assertFalse(verdict_ok(verdict))

    def test_required_false_with_unarmed_rejected(self):
        verdict = {
            "required": False, "state": "unarmed", "reason": "not_armed",
            "carrier_id": None, "wake_at": None, "liveness": None,
            "wake": None,
        }
        self.assertFalse(verdict_ok(verdict))

    def test_non_string_reason_rejected(self):
        verdict = dict(not_required(STATE_WAIVED), reason=5)
        self.assertFalse(verdict_ok(verdict))
        verdict = dict(not_required(STATE_WAIVED), reason=["no_plan"])
        self.assertFalse(verdict_ok(verdict))

    def test_empty_string_reason_rejected(self):
        verdict = dict(not_required(STATE_WAIVED), reason="")
        self.assertFalse(verdict_ok(verdict))

    def test_non_dict_wake_rejected(self):
        verdict = dict(not_required(STATE_UNARMED), required=True,
                       reason="not_armed", wake="background")
        self.assertFalse(verdict_ok(verdict))


class NotRequiredTests(unittest.TestCase):
    """not_required 全空 verdict 形状与未知状态拒绝。"""

    def test_shape_is_all_empty_seven_keys(self):
        verdict = not_required(STATE_OFF)
        self.assertEqual(sorted(verdict), sorted(VERDICT_KEYS))
        self.assertIs(verdict["required"], False)
        self.assertIsNone(verdict["reason"])
        self.assertIsNone(verdict["carrier_id"])
        self.assertIsNone(verdict["wake_at"])
        self.assertIsNone(verdict["liveness"])
        self.assertIsNone(verdict["wake"])

    def test_reason_passthrough(self):
        self.assertEqual(not_required(STATE_WAIVED, "no_plan")["reason"],
                         "no_plan")
        self.assertIsNone(not_required(STATE_ARMED)["reason"])

    def test_unknown_state_raises(self):
        for bad in ("bogus", None, 1):
            with self.assertRaises(ValueError):
                not_required(bad)


class PlanForTests(unittest.TestCase):
    """plan_for：真实 arm_instruction 的决策面（固定 cfg）。"""

    def setUp(self):
        self.cfg = dict(config.DEFAULTS)
        self.repo = "C:/repo"

    def test_background_plan_with_real_reset(self):
        plan = plan_for(self.repo, "t-1", _st(), self.cfg, RESET_AHEAD,
                        now=NOW)
        self.assertEqual(plan["action"], "background")
        self.assertTrue(plan["command"].startswith("sleep "))
        self.assertEqual(plan["delay_seconds"], 630)
        self.assertEqual(plan["wake_at"], "2026-09-01T10:10:30.000Z")

    def test_no_reset_gives_none_no_reset_at(self):
        self.assertEqual(
            plan_for(self.repo, "t-1", _st(), self.cfg, None, now=NOW),
            {"action": "none", "reason": "no_reset_at"})

    def test_manual_task_gives_none_manual(self):
        st = _st({"resume": {"mode": "manual", "count": 0, "max": 3}})
        self.assertEqual(
            plan_for(self.repo, "t-1", st, self.cfg, RESET_AHEAD, now=NOW),
            {"action": "none", "reason": "manual"})

    def test_iso_now_and_bad_now(self):
        plan = plan_for(self.repo, "t-1", _st(), self.cfg, RESET_AHEAD,
                        now="2026-09-01T10:00:00Z")
        self.assertEqual(plan["delay_seconds"], 630)
        with self.assertRaises(ValueError):
            plan_for(self.repo, "t-1", _st(), self.cfg, RESET_AHEAD,
                     now="whenever")

    def test_now_none_uses_real_clock_in_future_window(self):
        # now=None 取当前时钟：reset_at 取「真实当前时刻 + 1 小时」
        # （1 小时 < 六小时上限），delay 必然 >= 1 且 command 以 sleep
        # 开头
        reset_at = (datetime.now(timezone.utc)
                    + timedelta(hours=1)).strftime("%Y-%m-%dT%H:%M:%SZ")
        plan = plan_for(self.repo, "t-1", _st(), self.cfg, reset_at)
        self.assertEqual(plan["action"], "background")
        self.assertGreaterEqual(plan["delay_seconds"], 1)

    def test_now_none_uses_real_clock_past_reset_gives_none(self):
        plan = plan_for(self.repo, "t-1", _st(), self.cfg,
                        "2020-09-01T10:05:30Z")
        self.assertEqual(plan, {"action": "none", "reason": "no_reset_at"})

    def test_spaced_repo_still_plans_background(self):
        # L9：含空格的检出路径照常规划出后台计时器——唤醒行里的 repo
        # 单引号包字面量，shlex.split 读回后路径完整一词；command 仍是
        # "sleep <n>; echo <单引号字面量>"
        spaced = os.path.join(os.path.abspath("repo"), "with space")
        expected = repo_path_posix(spaced)
        plan = plan_for(spaced, "t-1", _st(), self.cfg, RESET_AHEAD,
                        now=NOW)
        self.assertEqual(plan["action"], "background")
        self.assertIn(" --repo '%s'" % expected, plan["message"])
        self.assertIn(expected, shlex.split(plan["message"]))
        self.assertEqual(
            plan["command"],
            "sleep %d; echo %s" % (plan["delay_seconds"],
                                   shell_single_quote(plan["message"])))


class PreTaskPlanTests(unittest.TestCase):
    """pre_task_plan：任务前计时器的规划面（repo 夹具取平台中立的
    绝对路径，唤醒消息里的 repo 经 repo_path_posix 归一正斜杠）。"""

    def setUp(self):
        self.cfg = dict(config.DEFAULTS)
        self.repo = pathlib.Path(os.path.abspath("repo")).as_posix()

    def test_background_message_and_command(self):
        plan = pre_task_plan(self.repo, self.cfg, RESET_AHEAD, now=NOW)
        self.assertEqual(plan["action"], "background")
        self.assertTrue(
            plan["message"].startswith(
                "[glm-conductor wake] pre-task timer: run python3"))
        self.assertIn(" --carrier %s " % plan["carrier_id"],
                      plan["message"])
        self.assertIn(" --repo %s" % self.repo, plan["message"])
        # command 恰为 "sleep <delay>; echo '<message>'"（消息无单引号，
        # shell_single_quote 即前后加单引号）
        self.assertEqual(
            plan["command"],
            "sleep %d; echo '%s'" % (plan["delay_seconds"],
                                     plan["message"]))
        self.assertEqual(plan["wake_at"], "2026-09-01T10:10:30.000Z")

    def test_auto_resume_false_gives_manual(self):
        cfg = dict(config.DEFAULTS, auto_resume=False)
        self.assertEqual(
            pre_task_plan(self.repo, cfg, RESET_AHEAD, now=NOW),
            {"action": "none", "reason": "manual"})

    def test_max_resumes_zero_gives_budget_zero(self):
        cfg = dict(config.DEFAULTS, max_resumes=0)
        self.assertEqual(
            pre_task_plan(self.repo, cfg, RESET_AHEAD, now=NOW),
            {"action": "none", "reason": "budget_zero"})

    def test_no_reset_gives_no_reset_at(self):
        self.assertEqual(
            pre_task_plan(self.repo, self.cfg, None, now=NOW),
            {"action": "none", "reason": "no_reset_at"})

    def test_bad_now_raises(self):
        with self.assertRaises(ValueError):
            pre_task_plan(self.repo, self.cfg, RESET_AHEAD, now="bogus")

    def test_spaced_repo_message_splits_back_to_one_word(self):
        # L9：含空格的检出路径——任务前唤醒行里的 repo 单引号包字面量，
        # shlex.split 读回后路径完整一词
        spaced = os.path.join(os.path.abspath("repo"), "with space")
        expected = repo_path_posix(spaced)
        plan = pre_task_plan(spaced, self.cfg, RESET_AHEAD, now=NOW)
        self.assertEqual(plan["action"], "background")
        self.assertIn(" --repo '%s'" % expected, plan["message"])
        self.assertIn(expected, shlex.split(plan["message"]))
        self.assertEqual(
            plan["command"],
            "sleep %d; echo %s" % (plan["delay_seconds"],
                                   shell_single_quote(plan["message"])))


class EvaluateTaskTests(unittest.TestCase):
    """evaluate_task：tempdir + 隔离配置（ENV_HOME）+ mock 探针。"""

    def setUp(self):
        home = tempfile.mkdtemp()
        self.addCleanup(_rmtree, home)
        self.home = home
        env_patch = mock.patch.dict(os.environ, {config.ENV_HOME: home})
        env_patch.start()
        self.addCleanup(env_patch.stop)
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.repo = self._tmp.name
        self.addCleanup(clear_probe_deadline)

    def _write_user_config(self, payload_text):
        path = Path(self.home) / "config.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(payload_text, encoding="utf-8")

    def _arm(self, carrier_id=CARRIER, wake_at=FUTURE_WAKE):
        return _st(wake_state="armed", carrier_id=carrier_id,
                   wake_at=wake_at)

    def test_unarmed_auto_task_with_reset_ahead_gives_unarmed(self):
        verdict = evaluate_task(self.repo, _st(), now=NOW,
                                reset_at="2026-09-01T11:00:00Z")
        self.assertTrue(verdict["required"])
        self.assertEqual(verdict["state"], STATE_UNARMED)
        self.assertEqual(verdict["reason"], REASON_NOT_ARMED)
        self.assertEqual(verdict["wake"]["action"], "background")
        self.assertIsNone(verdict["liveness"])  # 未武装：不探针

    def test_no_reset_gives_waived_no_reset_at(self):
        # reset_at=None → 经 cached_reset_at 读缓存（空仓库无缓存 →
        # None）→ plan_for(None) → none/no_reset_at → waived
        verdict = evaluate_task(self.repo, _st(), now=NOW, reset_at=None)
        self.assertFalse(verdict["required"])
        self.assertEqual(verdict["state"], STATE_WAIVED)
        self.assertEqual(verdict["reason"], "no_reset_at")

    def test_reset_at_resolved_from_cache_file(self):
        # reset_at=None 且仓库有有效缓存 → 从缓存读出未来 reset，
        # 规划出后台计时器（离线口径的接线证明）
        os.makedirs(os.path.join(self.repo, ".glm-conductor"), exist_ok=True)
        cache_path = os.path.join(self.repo, ".glm-conductor",
                                  "quota-cache.json")
        Path(cache_path).write_text(
            json_cache(GOOD_CACHE), encoding="utf-8")
        verdict = evaluate_task(self.repo, _st(), now=NOW, reset_at=None)
        self.assertEqual(verdict["wake"]["action"], "background")

    def test_armed_absent_probe_gives_unarmed_carrier_not_running(self):
        with mock.patch("runtime.timer_probe.running",
                        return_value={"state": "absent", "method": "cim",
                                      "pids": []}) as probe:
            verdict = evaluate_task(self.repo, self._arm(), now=NOW,
                                    reset_at="2026-09-01T11:00:00Z")
        probe.assert_called_once()
        self.assertEqual(probe.call_args[1].get("timeout"), 2.0)
        self.assertTrue(verdict["required"])
        self.assertEqual(verdict["state"], STATE_UNARMED)
        self.assertEqual(verdict["reason"], "carrier_not_running")
        self.assertEqual(verdict["wake"]["action"], "background")
        self.assertEqual(verdict["carrier_id"], CARRIER)

    def test_armed_verify_false_skips_probe_gives_armed(self):
        with mock.patch("runtime.timer_probe.running") as probe:
            verdict = evaluate_task(self.repo, self._arm(), now=NOW,
                                    reset_at="2026-09-01T11:00:00Z",
                                    verify=False)
        probe.assert_not_called()
        self.assertEqual(verdict["state"], STATE_ARMED)
        self.assertIsNone(verdict["liveness"])

    def test_armed_probe_exception_gives_liveness_none(self):
        # 探针任何异常 → liveness=None（不因探针炸掉判定）→ armed
        with mock.patch("runtime.timer_probe.running",
                        side_effect=OSError("boom")) as probe:
            verdict = evaluate_task(self.repo, self._arm(), now=NOW,
                                    reset_at="2026-09-01T11:00:00Z")
        probe.assert_called_once()
        self.assertEqual(verdict["state"], STATE_ARMED)
        self.assertIsNone(verdict["liveness"])

    def test_verify_carrier_false_config_skips_probe(self):
        # 项目配置 verify_carrier=false：探针不发起，armed 照常
        self._write_project_config({"verify_carrier": False})
        with mock.patch("runtime.timer_probe.running") as probe:
            verdict = evaluate_task(self.repo, self._arm(), now=NOW,
                                    reset_at="2026-09-01T11:00:00Z")
        probe.assert_not_called()
        self.assertEqual(verdict["state"], STATE_ARMED)

    def test_corrupt_user_config_gives_waived_config_error(self):
        self._write_user_config("{ broken json")
        verdict = evaluate_task(self.repo, _st(), now=NOW,
                                reset_at="2026-09-01T11:00:00Z")
        self.assertFalse(verdict["required"])
        self.assertEqual(verdict["state"], STATE_WAIVED)
        self.assertEqual(verdict["reason"], REASON_CONFIG_ERROR)

    def test_probe_deadline_exhausted_skips_probe_until_cleared(self):
        probe = mock.patch("runtime.timer_probe.running",
                           return_value={"state": "absent", "method": "cim",
                                         "pids": []}).start()
        self.addCleanup(probe.stop)
        set_probe_deadline(time.monotonic() - 1)
        verdict = evaluate_task(self.repo, self._arm(), now=NOW,
                                reset_at="2026-09-01T11:00:00Z")
        probe.assert_not_called()   # 余量不足：探针被跳过
        self.assertEqual(verdict["state"], STATE_ARMED)  # 无探针 → armed
        clear_probe_deadline()
        verdict = evaluate_task(self.repo, self._arm(), now=NOW,
                                reset_at="2026-09-01T11:00:00Z")
        probe.assert_called()       # clear 之后恢复探针
        self.assertEqual(verdict["state"], STATE_UNARMED)

    def test_probe_deadline_with_reserve_left_still_probes(self):
        # deadline 在 10 秒后：预留 1 秒仍够 → 照常探针
        probe = mock.patch("runtime.timer_probe.running",
                           return_value={"state": "running", "method": "cim",
                                         "pids": [1]}).start()
        self.addCleanup(probe.stop)
        set_probe_deadline(time.monotonic() + 10)
        try:
            verdict = evaluate_task(self.repo, self._arm(), now=NOW,
                                    reset_at="2026-09-01T11:00:00Z")
            probe.assert_called_once()
            self.assertEqual(verdict["state"], STATE_ARMED)
        finally:
            clear_probe_deadline()

    def test_probe_deadline_gates_by_probe_timeout(self):
        """deadline 2.5 秒后：probe_timeout=2.0 放不进预算（探针被跳过
        → armed）；probe_timeout=0.5 放得进（探针恰好一次）。"""
        probe = mock.patch("runtime.timer_probe.running",
                           return_value={"state": "running", "method": "cim",
                                         "pids": [1]}).start()
        self.addCleanup(probe.stop)
        set_probe_deadline(time.monotonic() + 2.5)
        verdict = evaluate_task(self.repo, self._arm(), now=NOW,
                                reset_at="2026-09-01T11:00:00Z",
                                probe_timeout=2.0)
        probe.assert_not_called()   # 2 秒探针 + 1 秒保留 > 剩余预算 → 跳过
        self.assertEqual(verdict["state"], STATE_ARMED)
        clear_probe_deadline()
        verdict = evaluate_task(self.repo, self._arm(), now=NOW,
                                reset_at="2026-09-01T11:00:00Z",
                                probe_timeout=0.5)
        probe.assert_called_once()   # 0.5 秒探针 + 1 秒保留放得进
        self.assertEqual(probe.call_args[1].get("timeout"), 0.5)
        self.assertEqual(verdict["state"], STATE_ARMED)

    def _write_project_config(self, payload):
        directory = os.path.join(self.repo, ".glm-conductor")
        os.makedirs(directory, exist_ok=True)
        Path(os.path.join(directory, "config.json")).write_text(
            json_cache(payload), encoding="utf-8")


class PreTaskRecordTests(unittest.TestCase):
    """任务前计时器记录的落盘往返（tempdir；durable_io 原子原语）。"""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.repo = self._tmp.name

    def test_load_on_missing_gives_none(self):
        self.assertIsNone(load_pre_task(self.repo))

    def test_record_then_load_round_trip(self):
        payload = record_pre_task(self.repo, CARRIER, FUTURE_WAKE,
                                  armed_at="2026-09-01T09:00:00.000Z")
        self.assertEqual(sorted(payload), sorted(PRE_TASK_KEYS))
        self.assertEqual(payload["carrier_id"], CARRIER)
        self.assertEqual(payload["wake_at"], FUTURE_WAKE)
        self.assertEqual(payload["armed_at"], "2026-09-01T09:00:00.000Z")
        loaded = load_pre_task(self.repo)
        self.assertEqual(loaded, payload)
        self.assertEqual(sorted(loaded), sorted(PRE_TASK_KEYS))

    def test_record_without_armed_at_stamps_now(self):
        payload = record_pre_task(self.repo, CARRIER, FUTURE_WAKE)
        self.assertTrue(payload["armed_at"])   # 自动盖章当前 UTC ISO 时刻
        self.assertIn("T", payload["armed_at"])
        self.assertEqual(load_pre_task(self.repo), payload)

    def test_file_with_extra_key_gives_none(self):
        durable = _durable_io()
        durable.atomic_write_json(
            pre_task_path(self.repo),
            {"carrier_id": CARRIER, "wake_at": FUTURE_WAKE,
             "armed_at": "x", "extra": 1})
        self.assertIsNone(load_pre_task(self.repo))

    def test_file_with_missing_key_gives_none(self):
        durable = _durable_io()
        durable.atomic_write_json(
            pre_task_path(self.repo),
            {"carrier_id": CARRIER, "wake_at": FUTURE_WAKE})
        self.assertIsNone(load_pre_task(self.repo))

    def test_file_with_empty_carrier_gives_none(self):
        durable = _durable_io()
        durable.atomic_write_json(
            pre_task_path(self.repo),
            {"carrier_id": "", "wake_at": FUTURE_WAKE, "armed_at": "x"})
        self.assertIsNone(load_pre_task(self.repo))

    def test_clear_returns_true_once_then_false(self):
        self.assertFalse(clear_pre_task(self.repo))   # 本就不存在
        record_pre_task(self.repo, CARRIER, FUTURE_WAKE)
        self.assertTrue(clear_pre_task(self.repo))
        self.assertFalse(clear_pre_task(self.repo))   # 第二次已不存在
        self.assertFalse(os.path.exists(pre_task_path(self.repo)))

    def test_bad_arguments_raise_value_error(self):
        for carrier_id in (None, "", 5):
            with self.assertRaises(ValueError):
                record_pre_task(self.repo, carrier_id, FUTURE_WAKE)
        for wake_at in (None, "", 7):
            with self.assertRaises(ValueError):
                record_pre_task(self.repo, CARRIER, wake_at)

    def test_record_writes_no_fixed_tmp_leftovers(self):
        record_pre_task(self.repo, CARRIER, FUTURE_WAKE)
        leftovers = [name for name in os.listdir(
            os.path.dirname(pre_task_path(self.repo)))
            if name.endswith(".tmp")]
        self.assertEqual(leftovers, [])


class TaskOwningCarrierTests(support.GitRepoCase):
    """task_owning_carrier：真实账本里找以给定载体 id 武装的未完成任务。

    经 task 正门（start_task + arm_wake）在临时 git 仓库构造武装的自动
    续跑任务，再断言账本扫描面（build_recovery_summary 的未完成任务条
    目）按载体 id 找得到属主、且绝不抛异常。"""

    def _start_auto_task(self, task_id="t-owner", carrier="c-own"):
        """正门建自动续跑任务并以未来时刻武装计时器（返回状态 dict）。"""
        values = support.policy(final_review=False)
        options = {"policy": values, "roles": support.roles(),
                   "resume": {"mode": "auto", "max": 3}}
        task.start_task(self.repo, task_id, "continuity 载体属主测试任务",
                        [support.node()], options)
        wake_at = _iso_ahead(3600)
        return task.arm_wake(self.repo, task_id, carrier, wake_at)

    def test_armed_auto_task_is_found_by_its_carrier(self):
        """武装 c-own 的自动任务由 c-own 找到（返回其 task_id），
        其他载体 id 找不到。"""
        self._start_auto_task(task_id="t-owner", carrier="c-own")
        self.assertEqual(task_owning_carrier(self.repo, "c-own"), "t-owner")
        self.assertIsNone(task_owning_carrier(self.repo, "c-other"))

    def test_waiting_user_task_is_not_found(self):
        """任务迁到 waiting_user（计时器一并清掉）→ 该载体不再有属主。"""
        self._start_auto_task(task_id="t-owner", carrier="c-own")
        task.set_status(self.repo, "t-owner", "waiting_user")
        self.assertIsNone(task_owning_carrier(self.repo, "c-own"))

    def test_non_string_or_empty_id_gives_none(self):
        """carrier_id 非字符串或空串 → None（绝不抛）。"""
        self._start_auto_task(task_id="t-owner", carrier="c-own")
        for bad in (None, 5, ""):
            self.assertIsNone(task_owning_carrier(self.repo, bad), bad)

    def test_scan_never_raises_on_broken_root(self):
        """账本根指向普通文件（扫描必炸）→ None，绝不抛异常。"""
        blocker = Path(self.repo) / "blocker.txt"
        blocker.write_bytes(b"not a ledger\n")
        self.assertIsNone(task_owning_carrier(str(blocker), "c-own"))


class TakePreTaskTests(unittest.TestCase):
    """take_pre_task：载体进程探针的 absent 分支（absent / OSError / running）。"""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.repo = self._tmp.name

    def _record_future(self):
        """登记一条 wake_at 在未来的任务前计时器记录（armed_at 固定）。"""
        record_pre_task(self.repo, CARRIER, FUTURE_WAKE,
                        armed_at="2026-02-01T09:00:00.000Z")
        return {"carrier_id": CARRIER, "wake_at": FUTURE_WAKE,
                "armed_at": "2026-02-01T09:00:00.000Z"}

    def test_absent_carrier_discards_record(self):
        """探针报 absent → 记录不可用：移除并返回 None。"""
        self._record_future()
        with mock.patch("runtime.timer_probe.running",
                        return_value={"state": "absent", "method": "cim",
                                      "pids": []}):
            result = take_pre_task(self.repo, now=NOW, verify=True)
        self.assertIsNone(result)
        self.assertIsNone(load_pre_task(self.repo))

    def test_probe_exception_treated_as_usable_and_consumed(self):
        """探针炸掉（OSError）→ 按「不缺在」处理：记录可用，移除并原样返回。"""
        payload = self._record_future()
        with mock.patch("runtime.timer_probe.running",
                        side_effect=OSError("boom")):
            result = take_pre_task(self.repo, now=NOW, verify=True)
        self.assertEqual(result, payload)
        self.assertIsNone(load_pre_task(self.repo))

    def test_running_carrier_consumes_record_and_returns_it(self):
        """探针报 running → 记录可用：移除（收编完成）并原样返回恰三键记录。"""
        payload = self._record_future()
        with mock.patch("runtime.timer_probe.running",
                        return_value={"state": "running", "method": "cim",
                                      "pids": [4242]}):
            result = take_pre_task(self.repo, now=NOW, verify=True)
        self.assertEqual(result, payload)
        self.assertIsNone(load_pre_task(self.repo))


class PathHelpersTests(unittest.TestCase):
    """cli_path_posix / repo_path_posix / pre_task_path 的路径口径。"""

    def test_cli_path_posix_points_at_runtime_cli(self):
        path = cli_path_posix()
        self.assertNotIn("\\", path)
        self.assertTrue(path.endswith("runtime/cli.py"))

    def test_repo_path_posix_uses_forward_slashes(self):
        with tempfile.TemporaryDirectory() as repo:
            posix = repo_path_posix(repo)
            self.assertNotIn("\\", posix)
            self.assertEqual(posix, Path(repo).resolve().as_posix())

    def test_pre_task_path_shape(self):
        self.assertEqual(
            pre_task_path("/repo"),
            os.path.join("/repo", ".glm-conductor", PRE_TASK_FILE_NAME))


# —— 夹具助手（避免模块顶部的延迟 import 噪音） ——

def _iso_ahead(seconds):
    """当前 UTC 时刻偏移 seconds 秒的 ISO8601 串（毫秒精度 Z 形态）。"""
    moment = datetime.now(timezone.utc) + timedelta(seconds=seconds)
    return "%s.%03dZ" % (moment.strftime("%Y-%m-%dT%H:%M:%S"),
                         moment.microsecond // 1000)


def json_cache(payload):
    """payload → 排序缩进 JSON 文本（与 durable_io 落盘口径一致）。"""
    import json
    return json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True)


def _durable_io():
    """runtime.durable_io（延迟 import，仅个别用例需要直写记录文件）。"""
    from runtime import durable_io
    return durable_io


def _rmtree(path):
    """尽力删除目录树（tempfile.mkdtemp 的清理）。"""
    import shutil
    shutil.rmtree(path, True)


if __name__ == "__main__":
    unittest.main()
