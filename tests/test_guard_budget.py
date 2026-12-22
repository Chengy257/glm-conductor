#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""hooks.stop_gate 守卫总预算定向测试（v3.2 合同适配版）。

运行：
    cd <repo_root> && PYTHONUTF8=1 python3 -m unittest tests.test_guard_budget -v

覆盖：
    - 预算窗口配置：默认 = HOOK_STOP_TIMEOUT_MS（5000 的进程内镜像）−
      安全余量；GLM_CONDUCTOR_GUARD_BUDGET_MS 只能收紧（上限钳制在钩子
      预算内），非法值 / 非正数回退默认；
    - 单次 git 超时钳制：GLM_CONDUCTOR_GIT_TIMEOUT 调大（如 30s）时
      delivery.effective_git_timeout()（ownership 原名再导出同值）被剩
      余总预算钳制（min(env, 剩余)）；env 更小时 env 胜；未注册截止期
      恒等于 env 配置值；预算耗尽（截止期已过）不发起子进程、直接抛结
      构性错误（delivery.DeliveryError / ownership.OwnershipError，无
      界重试不存在）；
    - 受控假慢 git（mock subprocess.run 使每次调用 sleep 到超时再抛
      TimeoutExpired——模拟 git 挂起被自身超时先于宿主硬杀击穿）下驱动
      stop_gate.main()：5s 预算内返回、退出码 0、stderr 通道含
      ENFORCEMENT DEGRADED 正确短语、无误 block（stdout 零决策 JSON）、
      任务状态不被误改；全部挂起与「status 观察点挂起」两个分点场景都
      验证；
    - 观测共享（runtime.delivery 的共享面）：回合外同一观测两次 = 两次
      串行 spawn（对照）；begin_status_sharing 下同「仓库根 + base_head」
      两次观测恰 spawn 一次；回合结束 end_status_sharing 后共享缓存清
      空（delivery._SHARED_OBSERVATION 为空）且回合外再观测重新发起 git
      子进程（等价公开行为）；
    - 正常 block 路径不受预算机制扰动：子进程驱动 stop_gate.py，验收
      failed 的任务 → stdout 恰单行 block JSON（退出码 0、状态不变），
      且 stderr 无 ENFORCEMENT DEGRADED（正常拦截不是降级）；
    - 守卫回合的进程探针预算门（continuity._probe_allowed 的钩子接
      线面）：探针连自身超时加保留量放不进剩余预算时不发起（预算
      2.5s → 零调用、无误 block），放得进时恰发起一次（预算 8.0s）；
      钩子回合绝不在线解析额度窗口（resolve_window 必炸补丁下照常
      返回 0、零异常）；
    - L7 / M11（本块新增）：求值地板（deadline − RESERVE_MS）自第二
      个门控任务起生效——首个门控任务恒求值（预算 ≤1200 ms、地板落在
      进程启动时刻也先求值首任务：首任务 block 则恰出其 block JSON 且
      无预算报文；首任务 pass 则一条 ENFORCEMENT DEGRADED 报文点名剩
      余任务整批放行）；时钟打桩越过地板 → 剩余任务一条报文整批放行；
      守卫回合 state.load_state 零调用、discovery 盘读
      （_read_state_raw）每任务目录恰一次；stdin 超过 1 MiB 截断容错
      为 {}。

全部离线：任务账本在 tempfile.TemporaryDirectory 内；假 git 用
mock.patch("subprocess.run") 整替换（delivery / ownership / writer_
guard 同调 subprocess.run，一处替换处处生效），真实 git 仅在观测共享
与正常 block 用例中真实执行（git init + 首次提交）。仅 Python 3 标准
库，零第三方依赖，3.7 兼容语法。
"""

import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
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
from runtime import completion, config, continuity, delivery  # noqa: E402
from runtime import ownership, task  # noqa: E402
from runtime.quota import resolver  # noqa: E402
import stop_gate  # noqa: E402

# v3.2：降级短语与 stop_gate 模板单源对齐；理由文案断言与
# runtime.completion 模板单源对齐。
ALLOWING_TASK_PHRASE = (
    stop_gate.DEGRADED_TASK_SKIP_MESSAGE_TEMPLATE.split("; ")[1])

# 被测钩子脚本：仓库根 plugins/glm-conductor/hooks/stop_gate.py
STOP_GATE = (Path(__file__).resolve().parents[1]
             / "plugins/glm-conductor/hooks/stop_gate.py")

# 守卫预算收紧档：1200ms 总预算 − 600ms 安全余量 = 600ms git 观察窗口
# （TestBudgetWindowConfig 用它钉窗口算术；慢 git / block / 探针场景
# 用 GUARD_TURN_BUDGET_MS——L7 的求值地板 = 窗口 − RESERVE_MS，1200ms
# 档地板落在进程启动时刻，故该档在那些场景没有可用的预算余量）
TIGHT_BUDGET_MS = "1200"
# 守卫回合场景档：3000ms 总预算 → 2.4s 观察窗口，求值地板 start+1.8s
# ——一次慢 git 挂起（挂到窗口超时 2.4s）越过地板后逐任务降级照常发
# 生，预算内正常回合（观察 < 0.5s）不受影响
GUARD_TURN_BUDGET_MS = "3000"


# —— 测试夹具 ——

class GuardBudgetCase(support.GitRepoCase):
    """每测试隔离的临时 git 仓库 + 假 stdout / stderr / stdin 通道。"""

    def setUp(self):
        support.GitRepoCase.setUp(self)
        self.tid = "budget-task-a1b2c"
        # stdout 决策 JSON 捲获（emit_block_json 是唯一 stdout 写入面）
        self.blocks = []
        emit_patcher = mock.patch.object(
            stop_gate, "emit_block_json",
            side_effect=lambda reason: self.blocks.append(reason))
        emit_patcher.start()
        self.addCleanup(emit_patcher.stop)
        # stderr 通道捕获（warn_stderr 是全部提示的唯一 stderr 写入面）
        self.stderr_lines = []
        warn_patcher = mock.patch.object(
            stop_gate, "warn_stderr",
            side_effect=lambda message: self.stderr_lines.append(message))
        warn_patcher.start()
        self.addCleanup(warn_patcher.stop)
        # stdin：钩子容错读 Stop 事件（空对象即可）
        stdin_patcher = mock.patch.object(sys, "stdin", io.StringIO("{}"))
        stdin_patcher.start()
        self.addCleanup(stdin_patcher.stop)

    # —— 装置助手 ——

    def node(self, node_id="build"):
        return support.node(node_id)

    def make_task(self, task_id=None):
        """创建缺省 final_review=False 的活动任务（support 正门）。"""
        return support.make_task(
            self.repo, task_id or self.tid, nodes=[self.node()],
            final_review=False)

    def tighten_budget(self, value=GUARD_TURN_BUDGET_MS, git_timeout="30"):
        """注入守卫预算环境（守卫回合档 + env 单次超时调大到 30s）。"""
        values = {"ZCODE_PROJECT_DIR": self.repo,
                  stop_gate.GUARD_BUDGET_ENV_VAR: value}
        if git_timeout is not None:
            values[delivery.GIT_TIMEOUT_ENV_VAR] = git_timeout
        return mock.patch.dict(os.environ, values)

    def budget_window(self):
        """当前预算窗口（秒）——假 git 超时钳制断言的上界基准。"""
        return stop_gate._git_observation_budget_seconds()

    def status_text(self, task_id=None):
        from runtime import state
        return state.load_state(self.repo, task_id or self.tid)["status"]

    def counting_runner(self, counter):
        """包装真实 subprocess.run：只计数 status 子进程，其余透传。"""
        real_run = subprocess.run

        def counting(cmd, **kwargs):
            if "status" in cmd:
                counter["status"] += 1
            return real_run(cmd, **kwargs)

        return counting

# —— 1. 预算窗口配置 ——

class TestBudgetWindowConfig(GuardBudgetCase):
    """GLM_CONDUCTOR_GUARD_BUDGET_MS 只能收紧；非法值回退默认。"""

    DEFAULT_WINDOW = stop_gate.HOOK_STOP_TIMEOUT_MS / 1000.0 \
        - stop_gate.GUARD_SAFETY_MARGIN_SECONDS

    def test_default_window_without_env(self):
        """未设置环境变量 → 默认窗口 = 钩子预算 − 安全余量（4.4s）。"""
        with mock.patch.dict(os.environ,
                             {stop_gate.GUARD_BUDGET_ENV_VAR: ""}):
            os.environ.pop(stop_gate.GUARD_BUDGET_ENV_VAR, None)
            self.assertEqual(self.budget_window(), self.DEFAULT_WINDOW)

    def test_env_can_only_tighten(self):
        """正数环境变量收紧窗口：1200ms → 0.6s。"""
        with mock.patch.dict(os.environ,
                             {stop_gate.GUARD_BUDGET_ENV_VAR: "1200"}):
            self.assertEqual(self.budget_window(), 0.6)

    def test_env_above_hook_budget_clamped(self):
        """环境变量大于钩子预算 → 钳制在 5000ms 内（不得击穿宿主硬杀）。"""
        with mock.patch.dict(os.environ,
                             {stop_gate.GUARD_BUDGET_ENV_VAR: "999999"}):
            self.assertEqual(self.budget_window(), self.DEFAULT_WINDOW)
            self.assertLessEqual(self.budget_window(),
                                 stop_gate.HOOK_STOP_TIMEOUT_MS / 1000.0)

    def test_invalid_values_fall_back_to_default(self):
        """非法值（非数字 / 空 / 零 / 负数）→ 一律回退默认窗口。"""
        for raw in ("abc", "", "0", "-10", "12.00ms"):
            with self.subTest(raw=raw):
                with mock.patch.dict(
                        os.environ, {stop_gate.GUARD_BUDGET_ENV_VAR: raw}):
                    self.assertEqual(self.budget_window(),
                                     self.DEFAULT_WINDOW)


# —— 2. 单次 git 超时钳制（delivery 面；ownership 原名再导出同值） ——

class TestEffectiveTimeoutClamp(GuardBudgetCase):

    def tearDown(self):
        delivery.clear_git_deadline()

    def test_no_deadline_equals_env(self):
        """未注册截止期（CLI / 直接调用）→ 恒等于 env 配置值。"""
        with mock.patch.dict(os.environ,
                             {delivery.GIT_TIMEOUT_ENV_VAR: "30"}):
            self.assertEqual(delivery.effective_git_timeout(), 30.0)
            self.assertEqual(ownership.effective_git_timeout(), 30.0)

    def test_raised_env_clamped_by_remaining_budget(self):
        """env 调大（30s）+ 截止期 0.5s → 单次超时被剩余预算钳制（≤0.5s）。"""
        with mock.patch.dict(os.environ,
                             {delivery.GIT_TIMEOUT_ENV_VAR: "30"}):
            delivery.set_git_deadline(time.monotonic() + 0.5)
            self.addCleanup(delivery.clear_git_deadline)
            for effective in (delivery.effective_git_timeout(),
                              ownership.effective_git_timeout()):
                self.assertGreater(effective, 0.0)
                self.assertLessEqual(effective, 0.5)
                self.assertLess(effective, 30.0)

    def test_smaller_env_wins_over_far_deadline(self):
        """env（1.0s）小于剩余预算（60s）→ env 值胜（min 口径）。"""
        with mock.patch.dict(os.environ,
                             {delivery.GIT_TIMEOUT_ENV_VAR: "1.0"}):
            delivery.set_git_deadline(time.monotonic() + 60.0)
            self.addCleanup(delivery.clear_git_deadline)
            self.assertEqual(delivery.effective_git_timeout(), 1.0)
            self.assertEqual(ownership.effective_git_timeout(), 1.0)

    def test_exhausted_budget_refuses_to_spawn(self):
        """预算耗尽（截止期已过）→ 不发起子进程直接抛结构性错误。

        delivery.observe → DeliveryError（英文消息点明 budget
        exhausted）；ownership.git_touched_files（经 delivery.observe
        的包装转换）→ OwnershipError（同措辞家族）；假 subprocess 记录
        器零调用（无界重试不存在）。"""
        spawned = []

        def recorder(cmd, **kwargs):
            spawned.append(list(cmd))
            return subprocess.CompletedProcess(
                args=cmd, returncode=0, stdout=b"", stderr=b"")

        delivery.set_git_deadline(time.monotonic() - 1.0)
        self.addCleanup(delivery.clear_git_deadline)
        with mock.patch("subprocess.run", new=recorder):
            with self.assertRaises(delivery.DeliveryError) as ctx_del:
                delivery.observe(self.repo)
            with self.assertRaises(ownership.OwnershipError) as ctx_own:
                ownership.git_touched_files(self.repo)
        self.assertEqual(spawned, [], "预算耗尽后仍发起了 git 子进程")
        self.assertIn("budget exhausted", str(ctx_del.exception))
        self.assertIn("budget exhausted", str(ctx_own.exception))


# —— 3. 受控假慢 git：守卫回合在预算内可见降级 ——

def git_subcommand(cmd):
    """提取 git 子命令词（status / rev-parse）：跳过 "git" 与
    "-c <key>" 配置对。"""
    rest = list(cmd)[1:]
    while rest and rest[0] == "-c":
        rest = rest[2:]
    return rest[0] if rest else ""


def slow_git_factory(calls, hang_commands=None):
    """构造假 subprocess.run：每次调用记录 (cmd, timeout) 后挂到超时。

    - hang_commands 为 None → 全部命令挂起（sleep(timeout) 后抛
      TimeoutExpired——模拟 git 挂起被单次超时击穿）；
    - hang_commands 给定（如 {"status"}）→ 命中者挂起，其余命令立即
      返回空输出的成功 CompletedProcess（分点场景）。
    timeout 由调用方（effective_git_timeout）供给并原样记录——它就是
    「钳制断言」的证据面。
    """
    hang_commands = hang_commands if hang_commands is not None else "*"

    def fake_run(cmd, **kwargs):
        timeout = kwargs.get("timeout")
        calls.append((list(cmd), timeout))
        matches = (hang_commands == "*"
                   or any(word in cmd for word in hang_commands))
        if not matches:
            return subprocess.CompletedProcess(
                args=cmd, returncode=0, stdout=b"", stderr=b"")
        time.sleep(timeout)
        raise subprocess.TimeoutExpired(cmd=cmd, timeout=timeout)

    return fake_run


class TestSlowGitDegradation(GuardBudgetCase):
    """git 观察点挂起 → 守卫在 5s 预算内 fail-open 降级、无误 block。"""

    def assert_degraded_turn(self, fake_run, task_id=None):
        """驱动 main() 并断言降级回合契约（预算内 / exit 0 / 短语 / 无误
        block）。夹具：活动任务 + 已登记批次（未预约——无活预约批次，
        判定序越过查 1 直达交付观测，挂起即降级）。"""
        self.make_task(task_id)
        support.compile_batch(self.repo, task_id or self.tid, [self.node()])
        with self.tighten_budget(), \
                mock.patch("subprocess.run", new=fake_run):
            started = time.monotonic()
            code = stop_gate.main()
            elapsed = time.monotonic() - started
        # 退出码 0（fail-open 放行，不用退出码阻断会话）
        self.assertEqual(code, 0)
        # 5s 预算内返回（宿主 timeoutMs=5000 硬杀绝不触发）
        self.assertLess(elapsed, 5.0,
                        "守卫回合超出 5s 预算（%.2fs）" % elapsed)
        # stderr 通道含正确降级短语，且点名被降级的任务
        degraded = [line for line in self.stderr_lines
                    if "ENFORCEMENT DEGRADED" in line]
        self.assertEqual(len(degraded), 1,
                         "降级报文应恰一条：%r" % (self.stderr_lines,))
        self.assertIn(task_id or self.tid, degraded[0])
        self.assertIn(ALLOWING_TASK_PHRASE, degraded[0])
        # 无误 block：stdout 零决策 JSON
        self.assertEqual(self.blocks, [])
        # 无误完成：任务状态不被误改
        self.assertEqual(self.status_text(task_id), "active")

    def test_all_git_calls_hang_degrade_within_budget(self):
        """全部 git 调用挂起：首个观察点单次超时先于宿主硬杀触发 → 预
        算内降级；发放的超时被剩余预算钳制（env 30s 不击穿）。"""
        calls = []
        self.assert_degraded_turn(slow_git_factory(calls))
        self.assertTrue(calls, "假 git 未被调用")
        window = self.budget_window()
        for cmd, timeout in calls:
            # 单次超时 = min(env=30, 剩余总预算)——被钳制在预算窗口内
            self.assertGreater(timeout, 0.0)
            self.assertLessEqual(timeout, window + 0.05,
                                 "git %r 的超时未被剩余预算钳制" % (cmd,))
            self.assertLess(timeout, 30.0)

    def test_status_hang_degrades_within_budget(self):
        """status 观察点挂起（其余命令秒回）：交付观测的第一个观察点挂
        起 → 预算内降级（同源同预算）。"""
        calls = []
        self.assert_degraded_turn(
            slow_git_factory(calls, hang_commands=("status",)))
        words = [git_subcommand(cmd) for cmd, _timeout in calls]
        self.assertIn("status", words)
        window = self.budget_window()
        for cmd, timeout in calls:
            if git_subcommand(cmd) == "status":
                self.assertGreater(timeout, 0.0)
                self.assertLessEqual(timeout, window + 0.05)
                self.assertLess(timeout, 30.0)

    def test_degradation_is_per_task_isolated(self):
        """多任务回合：挂起 git 下首任务逐任务隔离降级（per-task 报文），
        第二个任务的求值前查地板已越过 → 预算报文点名剩余任务整批放行
        （L7 in-loop deadline），绝不 block。"""
        other = "budget-task-d4e5f"
        self.make_task()
        self.make_task(other)
        support.compile_batch(self.repo, self.tid, [self.node()])
        support.compile_batch(self.repo, other, [self.node()])
        calls = []
        with self.tighten_budget(), \
                mock.patch("subprocess.run", new=slow_git_factory(calls)):
            code = stop_gate.main()
        self.assertEqual(code, 0)
        degraded = [line for line in self.stderr_lines
                    if "ENFORCEMENT DEGRADED" in line]
        self.assertEqual(len(degraded), 2)
        self.assertIn(self.tid, degraded[0])
        self.assertIn(ALLOWING_TASK_PHRASE, degraded[0])
        self.assertIn(other, degraded[1])
        self.assertIn("hook budget exhausted", degraded[1])
        self.assertEqual(self.blocks, [])
        self.assertEqual(self.status_text(), "active")
        self.assertEqual(self.status_text(other), "active")


# —— 4. 观测共享（runtime.delivery 的共享面） ——

class TestObservationSharing(GuardBudgetCase):
    """同「仓库根 + base_head」的观测在共享开启时恰 spawn 一次。"""

    def test_turn_off_two_observes_spawn_twice(self):
        """对照：共享未开启时同键两次观测 = 两次串行 spawn。"""
        counter = {"status": 0}
        head = None  # 无基线观测（base_head=None 各自成键）
        with mock.patch("subprocess.run",
                        new=self.counting_runner(counter)):
            delivery.observe(self.repo, base_head=head)
            delivery.observe(self.repo, base_head=head)
        self.assertEqual(counter["status"], 2)

    def test_sharing_on_two_observes_spawn_once_and_cache_cleared(self):
        """begin_status_sharing 下同键两次观测恰 spawn 一次；end 后共享
        缓存清空（delivery._SHARED_OBSERVATION 为空）。"""
        counter = {"status": 0}
        head = None
        delivery.begin_status_sharing()
        self.addCleanup(delivery.end_status_sharing)
        with mock.patch("subprocess.run",
                        new=self.counting_runner(counter)):
            delivery.observe(self.repo, base_head=head)
            delivery.observe(self.repo, base_head=head)
        self.assertEqual(counter["status"], 1)
        delivery.end_status_sharing()
        self.assertEqual(delivery._SHARED_OBSERVATION, {})

    def test_sharing_state_not_leaked_after_turn(self):
        """守卫回合结束（finally 注销）后共享状态不残留：共享缓存清空
        （delivery._SHARED_OBSERVATION 空）；回合外再观测重新发起 git
        子进程（等价公开行为）。"""
        counter = {"status": 0}
        with self.tighten_budget(git_timeout=None), \
                mock.patch("subprocess.run",
                           new=self.counting_runner(counter)):
            stop_gate.main()
        self.assertEqual(delivery._SHARED_OBSERVATION, {})
        head = support.run_git(self.repo, "rev-parse", "HEAD").strip()
        with mock.patch("subprocess.run",
                        new=self.counting_runner(counter)):
            delivery.observe(self.repo, base_head=head)
            delivery.observe(self.repo, base_head=head)
        self.assertEqual(counter["status"], 2)


# —— 5. 守卫回合内恰一次观测 spawn（真实 git 回归锚） ——

class TestGuardTurnSpawnOnce(GuardBudgetCase):
    """守卫回合（main 注册共享 + 截止期）内整段观测恰一次 status spawn。"""

    def _validated_task_ready(self):
        """可过门基座：owned 文件 + 全流程 + passed 验证。"""
        self.make_task()
        number = support.compile_batch(self.repo, self.tid, [self.node()])
        support.reserve(self.repo, self.tid, number)
        support.bind(self.repo, self.tid, number, "run-share-1")
        support.report(self.repo, self.tid, number, "run-share-1",
                       "completed",
                       blocks={"build": {"status": "complete",
                                         "gate": "passed"}})
        self.write("src/build.py", b"owned content\n")
        support.validate(self.repo, self.tid, "passed")

    def test_guard_turn_spawns_status_exactly_once(self):
        """守卫回合内六查共用一次整段观测 → 恰一次真实 status spawn；
        全过任务就地完成。判定本体一次观测（completion.evaluate 契约）
        是「3s+3s+3s 串行叠加禁止」的 v3.2 回归锚。"""
        self._validated_task_ready()
        counter = {"status": 0}
        with self.tighten_budget(git_timeout=None), \
                mock.patch("subprocess.run",
                           new=self.counting_runner(counter)):
            code = stop_gate.main()
        self.assertEqual(code, 0)
        self.assertEqual(self.blocks, [])
        self.assertEqual(
            counter["status"], 1,
            "守卫回合内 git status 应恰 spawn 一次（实测 %d 次）"
            % counter["status"])
        self.assertEqual(self.status_text(), "completed")
        from runtime import journal
        names = [item.get("event") for item in
                 journal.read_events(self.repo, self.tid)]
        self.assertEqual(names[-1], "task_finished")


# —— 6. 正常 block 路径不受预算机制扰动 ——

class TestNormalBlockPathUnaffected(GuardBudgetCase):

    def test_block_path_single_line_json_via_subprocess(self):
        """子进程驱动（真实 main 预算接线）：验收 failed → stdout 恰单
        行 block JSON；stderr 无降级短语（正常拦截不是降级）；状态不变。"""
        try:
            proc = subprocess.run(
                ["git", "init", "-q"], cwd=self.repo,
                stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        except FileNotFoundError:
            self.skipTest("环境无 git 可执行")
        if proc.returncode != 0:
            raise AssertionError("测试装置 git init 失败")
        self.make_task()
        number = support.compile_batch(self.repo, self.tid, [self.node()])
        support.reserve(self.repo, self.tid, number)
        support.bind(self.repo, self.tid, number, "run-block-1")
        support.report(self.repo, self.tid, number, "run-block-1",
                       "completed")
        support.validate(self.repo, self.tid, "failed")
        child_env = dict(os.environ,
                         ZCODE_PROJECT_DIR=self.repo,
                         **{stop_gate.GUARD_BUDGET_ENV_VAR:
                            GUARD_TURN_BUDGET_MS})
        proc = subprocess.run(
            [sys.executable, str(STOP_GATE)],
            input="{}", text=True, capture_output=True,
            encoding="utf-8", errors="replace", env=child_env)
        self.assertEqual(proc.returncode, 0)
        lines = proc.stdout.splitlines()
        self.assertEqual(len(lines), 1, "block 决策必须恰单行")
        decision = json.loads(lines[0])
        self.assertEqual(decision["decision"], "block")
        self.assertIn(completion.VALIDATION_MISSING_REASON_TEMPLATE
                      % (self.tid, "failed", self.tid), decision["reason"])
        # reason 内换行已被 json 转义——物理单行不因中文多行理由破坏
        self.assertNotIn("\n", json.dumps(decision, ensure_ascii=False))
        # 正常拦截不是降级：stderr 无 ENFORCEMENT DEGRADED
        self.assertNotIn("ENFORCEMENT DEGRADED", proc.stderr)
        self.assertEqual(self.status_text(), "active")


# —— 7. 守卫回合的进程探针预算门（continuity._probe_allowed 的钩子接线面） ——

def _iso_ahead(seconds):
    """当前 UTC 时刻偏移 seconds 秒的 ISO8601 串（毫秒精度 Z 形态）。"""
    moment = datetime.now(timezone.utc) + timedelta(seconds=seconds)
    return "%s.%03dZ" % (moment.strftime("%Y-%m-%dT%H:%M:%S"),
                         moment.microsecond // 1000)


class TestContinuityProbeBudget(GuardBudgetCase):
    """守卫回合的进程探针受 _probe_allowed 预算门约束（钩子进程内驱动）。

    装置沿袭 tests/test_completion.py 的 ContinuityHoldCase：自动续跑
    任务（start_task 正门，resume={"mode": "auto", "max": 3}）+ 一条已
    预约且 run 绑定为 running 的在途批次 + 未来时刻武装的唤醒计时器
    （task.arm_wake）；进程探针 mock 记录调用，钩子预算经
    stop_gate._git_observation_budget_seconds 注入，ENV_HOME 隔离用户
    级配置（evaluate_task 读 config 绝不读真实用户配置）。
    """

    def setUp(self):
        GuardBudgetCase.setUp(self)
        home = tempfile.mkdtemp(prefix="glm-guard-home-")
        self.addCleanup(shutil.rmtree, home, True)
        env_patch = mock.patch.dict(os.environ, {config.ENV_HOME: home})
        env_patch.start()
        self.addCleanup(env_patch.stop)

    # —— 装置助手 ——

    def make_armed_inflight_auto_task(self):
        """在途 + 已武装的自动续跑任务（ContinuityHoldCase 的装置口径）。"""
        values = support.policy(final_review=False)
        options = {"policy": values, "roles": support.roles(),
                   "resume": {"mode": "auto", "max": 3}}
        task.start_task(self.repo, self.tid, "守卫预算自动续跑测试任务",
                        [self.node()], options)
        number = support.compile_batch(self.repo, self.tid, [self.node()])
        task.reserve(self.repo, self.tid, number,
                     continuity=continuity.not_required(
                         continuity.STATE_WAIVED, "test"))
        support.bind(self.repo, self.tid, number, "run-guard-1")
        support.report(self.repo, self.tid, number, "run-guard-1", "running")
        task.arm_wake(self.repo, self.tid, "carrier-guard-1",
                      _iso_ahead(3600))
        return number

    def run_guard_turn(self, budget):
        """注入探针记录 mock 与选定钩子预算，进程内驱动 stop_gate.main()。"""
        probe = mock.patch("runtime.timer_probe.running",
                           return_value={"state": "running", "method": "cim",
                                         "pids": [4242]}).start()
        self.addCleanup(probe.stop)
        budget_patcher = mock.patch.object(
            stop_gate, "_git_observation_budget_seconds",
            return_value=budget)
        budget_patcher.start()
        self.addCleanup(budget_patcher.stop)
        with mock.patch.dict(os.environ, {"ZCODE_PROJECT_DIR": self.repo}):
            code = stop_gate.main()
        return probe, code

    def test_small_budget_skips_the_probe(self):
        """预算 2.5 秒：探针（2 秒超时 + 1 秒保留）放不进剩余预算 →
        探针不发起；钩子照常返回 0，无误 block。"""
        self.make_armed_inflight_auto_task()
        probe, code = self.run_guard_turn(2.5)
        self.assertEqual(code, 0)
        self.assertEqual(self.blocks, [])
        probe.assert_not_called()

    def test_roomy_budget_runs_the_probe_once(self):
        """预算 8.0 秒：探针放得进剩余预算 → 恰发起一次；无误 block。"""
        self.make_armed_inflight_auto_task()
        probe, code = self.run_guard_turn(8.0)
        self.assertEqual(code, 0)
        self.assertEqual(self.blocks, [])
        probe.assert_called_once()

    def test_guard_turn_never_resolves_quota_online(self):
        """额度窗口绝不在线解析：resolve_window 补丁为必炸（AssertionError）
        且 cached_reset_at 补丁为未来 reset → 钩子照常返回 0、零异常。"""
        self.make_armed_inflight_auto_task()
        with mock.patch.object(resolver, "resolve_window",
                               side_effect=AssertionError(
                                   "resolve_window called")), \
                mock.patch.object(resolver, "cached_reset_at",
                                  return_value=_iso_ahead(3600)), \
                mock.patch.object(stop_gate,
                                  "_git_observation_budget_seconds",
                                  return_value=8.0), \
                mock.patch("runtime.timer_probe.running",
                           return_value={"state": "running", "method": "cim",
                                         "pids": [4242]}), \
                mock.patch.dict(os.environ,
                                {"ZCODE_PROJECT_DIR": self.repo}):
            code = stop_gate.main()
        self.assertEqual(code, 0)
        self.assertEqual(self.blocks, [])


# —— 8. L7：求值循环内的截止期与 stdin 上限（本块新增） ——

class TestInLoopBudget(GuardBudgetCase):
    """L7 / M11：求值地板 = main 截止期 − RESERVE_MS；首个门控任务恒
    求值（预算 ≤1200 ms、地板落在进程启动时刻也不例外），从第二个门
    控任务起越过地板 → 剩余任务一条报文点名、整批放行、exit 0、
    stdout 零决策；守卫回合内 state.load_state 零调用（逐任务重读已
    删——discovery 经 state._read_state_raw 每任务恰读一次盘）；stdin
    超过 1 MiB 容错为空对象（M11 截断口径）。
    """

    def _run_small_budget_turn(self, records):
        """预算钉在 1200 ms 档（观测窗口 0.6s → 求值地板恰落在进程启动
        时刻：deadline − RESERVE_MS == main 起读的时钟值，单调时钟不减
        即等值成立）+ 两个 active 任务，进程内驱动 main()；
        evaluate_completion 按给定记录逐任务返回并记录任务序，记录耗尽
        后的再调用以 IndexError 失败（恰一次求值的隐式锚）。返回
        (evaluated, code)。"""
        self.make_task()
        self.make_task("budget-task-z9y8x")
        evaluated = []
        remaining = list(records)

        def stub_evaluate(repo_root, task_id):
            evaluated.append(task_id)
            return remaining[len(evaluated) - 1]

        with mock.patch.dict(
                os.environ, {"ZCODE_PROJECT_DIR": self.repo}), \
                mock.patch.object(stop_gate,
                                  "_git_observation_budget_seconds",
                                  return_value=0.6), \
                mock.patch.object(stop_gate, "evaluate_completion",
                                  side_effect=stub_evaluate):
            code = stop_gate.main()
        return evaluated, code

    def test_deadline_passed_skips_remaining_tasks(self):
        """时钟打桩越过地板 + 两个 active 任务 → 首任务恒求值（pass 放
        行），从第二个任务起越过地板 → evaluate 恰 1 调用，一条
        DEGRADED 报文点名剩余任务（不含已求值的首任务），exit 0，
        stdout 零决策 JSON。"""
        self.make_task()
        self.make_task("budget-task-z9y8x")
        calls = {"evaluate": 0}
        evaluated = []

        def counting(repo_root, task_id):
            calls["evaluate"] += 1
            evaluated.append(task_id)
            return {"decision": "pass", "detail": None}

        clock = iter([0.0] + [10.0] * 64)
        with mock.patch.dict(
                os.environ, {"ZCODE_PROJECT_DIR": self.repo}), \
                mock.patch("time.monotonic",
                           side_effect=lambda: next(clock)), \
                mock.patch.object(stop_gate, "evaluate_completion",
                                  side_effect=counting):
            code = stop_gate.main()
        self.assertEqual(code, 0)
        self.assertEqual(calls["evaluate"], 1)
        self.assertEqual(evaluated, [self.tid])
        self.assertEqual(self.blocks, [])
        budget_lines = [line for line in self.stderr_lines
                        if "hook budget exhausted" in line]
        self.assertEqual(len(budget_lines), 1)
        self.assertIn("budget-task-z9y8x", budget_lines[0])
        self.assertNotIn(self.tid, budget_lines[0])

    def test_small_budget_first_gated_task_still_blocks(self):
        """预算 ≤1200 ms（地板落在进程启动时刻）+ 两个门控任务且首个必
        须拦截：首任务恒求值 → 恰出首任务的 block JSON，其前无
        "hook budget exhausted" 报文（地板只约束第二个门控任务起）。"""
        evaluated, code = self._run_small_budget_turn([
            {"decision": "block", "check": "validation",
             "detail": {"no_run": True}, "reason": "first task must block"},
        ])
        self.assertEqual(code, 0)
        self.assertEqual(evaluated, [self.tid])
        self.assertEqual(self.blocks, ["first task must block"])
        self.assertEqual(
            [line for line in self.stderr_lines
             if "hook budget exhausted" in line], [])

    def test_small_budget_first_passing_task_names_the_second(self):
        """预算 ≤1200 ms（地板落在进程启动时刻）+ 首任务 pass：第二任
        务起越过地板 → 第二任务进 ENFORCEMENT DEGRADED 报文点名整批放
        行（turn allowed，stdout 零决策 JSON）。"""
        evaluated, code = self._run_small_budget_turn([
            {"decision": "pass", "detail": None},
        ])
        self.assertEqual(code, 0)
        self.assertEqual(evaluated, [self.tid])
        self.assertEqual(self.blocks, [])
        budget_lines = [line for line in self.stderr_lines
                        if "hook budget exhausted" in line]
        self.assertEqual(len(budget_lines), 1)
        self.assertTrue(budget_lines[0].startswith(
            "ENFORCEMENT DEGRADED: completion guard skipped tasks "))
        self.assertIn("budget-task-z9y8x", budget_lines[0])
        self.assertNotIn(self.tid, budget_lines[0])

    def test_load_state_discovery_only(self):
        """守卫回合内逐任务重读已删：state.load_state 零调用；discovery
        的盘读（state._read_state_raw）每任务目录恰一次。

        规格字面是「load_state is called once per task directory
        (discovery only)」——仓库的 discover_tasks 实际经
        _read_state_raw 读盘（load_state 在其上做归一），故本用例钉
        的是该语义：每任务目录一次盘读、守卫循环零重读。"""
        self.make_task()
        self.make_task("budget-task-z9y8x")
        from runtime import state as state_mod
        calls = {"load_state": 0, "read_raw": 0}
        real_load_state = state_mod.load_state
        real_read_raw = state_mod._read_state_raw

        def counting_load(root, task_id):
            calls["load_state"] += 1
            return real_load_state(root, task_id)

        def counting_raw(root, task_id):
            calls["read_raw"] += 1
            return real_read_raw(root, task_id)

        with mock.patch.dict(
                os.environ, {"ZCODE_PROJECT_DIR": self.repo}), \
                mock.patch.object(state_mod, "load_state",
                                  side_effect=counting_load), \
                mock.patch.object(state_mod, "_read_state_raw",
                                  side_effect=counting_raw), \
                mock.patch.object(stop_gate, "evaluate_completion",
                                  side_effect=lambda repo, tid:
                                  {"decision": "pass", "detail": None}):
            code = stop_gate.main()
        self.assertEqual(code, 0)
        self.assertEqual(calls["load_state"], 0)
        self.assertEqual(calls["read_raw"], 2)

    def test_payload_over_one_mib_tolerated(self):
        """stdin 载荷超过 1 MiB → 截断读容错为 {}，钩子不炸、不降级。"""
        payload = "x" * (1024 * 1024 + 500)
        with mock.patch.object(sys, "stdin", new=io.StringIO(payload)):
            self.assertEqual(stop_gate.read_stop_event(), {})


if __name__ == "__main__":
    unittest.main()