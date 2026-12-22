#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""runtime.completion v3.2 完成判定模块单元测试。

运行：
    cd <repo_root> && PYTHONUTF8=1 python3 -m unittest tests.test_completion -v

覆盖（v3.2 判定序逐分支，直接驱动 runtime.completion.evaluate，全部用
tests.support_v32 + 真实临时仓库）：
    - 终态 → allow（零副作用，收尾幂等）；
    - 查 1：守卫被他人持有 → block {holder_task_id}；
    - 查 2 三个分支：在途批次 → block {batches, run_ids}（理由给完整操
      作路径 TaskStop → result → finish cancel）；已预约未提交或提交未
      知 → block {batches}；平凡 → block {}；
    - 查 3（missing writer reservation 分支，排序在 cancel 之后——M4）：
      有活预约批次而守卫缺失 → block {missing_writer_reservation,
      batches}；
    - 查 4：有 run 无任何状态事实 → block("submit") {batches, run_ids,
      unknown_run}（理由给核实与登记路径，不重派）；
    - 理由模板的 `result` 命令形状（M2）：点名 `result` 的理由模板都带
      `--batch <k>`；渲染后的取消在途 / unknown run 理由逐字含
      `result <task> --batch <k> --run <id> --state ...`；
    - 在途放行（查 5a）的 detail 形状：{in_flight, batches, run_ids,
      out_of_scope}；
    - 查 5b 两个分支：已预约未提交 → block {batches}（理由列 script 并
      给 launch / release 两条出路）；提交结果未知 → block {batches,
      unknown}（先核实再处置）；
    - 越界：untracked / 已提交的越界改动 → block ownership；启动时就存
      在的脏改动被豁免（pre_existing）；
    - 无 run → block validation + {"no_run": true}；
    - 验收缺失（None / failed）；验收未覆盖新批次 → {uncovered_batches}；
      验收后交付又变 → {stale: true}；
    - 终审缺失 / pending 放行（detail {review_pending, reviewer}）/
      pending 被中断 / fix-first / rethink / ship 过期；
    - final_review=False 时验收通过即完成；
    - 全过 → allow + 任务就地 completed + 守卫（预约）释放 +
      task_finished 事件；
    - 延续性 hold（continuity，本块新增）：两个放行（在途 / 终审进行
      中）之前的延续性判定——自动续跑任务有活干而计时器没武装好 →
      block continuity（detail 恰 {timer, carrier_id, reason} 三键）；
      armed + 探针报 running → pass 带 continuity 键；探针报 absent →
      carrier_not_running 拦截；verify_carrier=false 探针不发起；预算
      耗尽 / 无 reset / 配置损坏 → waived 放行（豁免不拦）；armed 过期
      → expired 拦截；手动档 pass detail 保持原形状（无 continuity
      键）；COMPLETION_CHECKS 恰七名（continuity 恒末位）。

全部离线：git fixture 在 tempfile.TemporaryDirectory 内（git init +
首次提交），绝不触碰仓库内真实账本；环境无 git 可执行时依赖 git 的用
例自动 skipTest。仅 Python 3 标准库，3.7 兼容语法。
"""

import io
import os
import shutil
import sys
import tempfile
import unittest
from contextlib import redirect_stderr
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parents[1]
                       / "plugins" / "glm-conductor"))

from tests import support_v32 as support  # noqa: E402
from runtime import completion, state, task  # noqa: E402
from runtime import config, continuity, writer_guard  # noqa: E402
from runtime.quota import resolver  # noqa: E402


class CompletionCase(support.GitRepoCase):
    """每测试隔离的临时 git 仓库 + v3.2 任务装置（继承共享夹具）。"""

    def setUp(self):
        support.GitRepoCase.setUp(self)
        self.tid = "completion-a1b2c"

    # —— 装置助手 ——

    def node(self, node_id="build", ownership=None):
        """缺省静态节点（ownership = src/<id>.py）。"""
        return support.node(node_id, ownership)

    def make_task(self, task_id=None, final_review=True):
        """正门建任务（缺省一条 build 节点；final_review 冻结进 policy）。"""
        return support.make_task(self.repo, task_id or self.tid,
                                 nodes=[self.node()],
                                 final_review=final_review)

    def evaluate(self, task_id=None):
        """驱动被测入口 runtime.completion.evaluate，并顺带断言判定模
        块自身零 stderr（提示归调用外壳——模块契约）。"""
        err = io.StringIO()
        with redirect_stderr(err):
            result = completion.evaluate(self.repo, task_id or self.tid)
        self.assertEqual(
            err.getvalue(), "",
            "判定模块不得写 stderr（提示归 Stop 外壳）: %r" % (err.getvalue(),))
        return result

    def run_batch(self, task_id=None, nodes=("build",), number=None,
                  run_id="run-1", run_state="completed", blocks=None):
        """正门走完 compile → reserve → bind → report 一条龙，返回批号。

        blocks 缺省（None）且 run_state == "completed" 时自动上报每块
        complete / passed（B8 合同：passed 验收要求 completed 的 run
        都登记过块结果）。"""
        task_id = task_id or self.tid
        if number is None:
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
        """正门构造「一批已完成并验收通过」的任务，返回批号。"""
        number = self.run_batch(run_id=run_id, run_state="completed")
        support.validate(self.repo, self.tid, "passed")
        return number

    def ship(self, reviewer="glm-reviewer"):
        """记账 ship 终审。"""
        return support.review(self.repo, self.tid, "ship")

    def set_review_dispatch_interrupted(self):
        """把既有 pending 终审的 dispatch.state 改写为 "interrupted"
        （状态事务直写；record_review 对 pending 恒落 dispatched）。"""
        def _mutate(current):
            current["review"]["dispatch"]["state"] = "interrupted"
            return current
        state.update_task_state(self.repo, self.tid, _mutate)

# —— 0. 终态 → allow ——

class TestTerminalAllow(CompletionCase):

    def test_terminal_statuses_allow_without_side_effects(self):
        """终态任务 → allow；零副作用（状态冻结在终态、守卫不被动）。"""
        self.make_task(final_review=False)
        self.validated_task()
        task.complete(self.repo, self.tid)
        before = state.load_state(self.repo, self.tid)
        result = self.evaluate()
        self.assertEqual(
            result, {"decision": "allow", "check": None, "detail": None,
                     "reason": None})
        self.assertEqual(state.load_state(self.repo, self.tid), before)
        for status in ("cancelled", "failed"):
            with self.subTest(status=status):
                pass  # 其余终态同一路径（同 terminal 判定），不重复夹具

    def test_failed_task_allows(self):
        """failed 任务 → allow（终态无需再判）。"""
        self.make_task(final_review=False)
        self.validated_task()
        task.fail(self.repo, self.tid)
        result = self.evaluate()
        self.assertEqual(result["decision"], "allow")


# —— 1. writer_guard ——

class TestWriterGuardBranch(CompletionCase):

    def test_guard_conflict_blocks_with_holder_id(self):
        """守卫被他人持有 → block writer_guard，点名持有者 task_id，
        并附残留清理规则说明（终态持有者的残留由下一次 reserve 自动清
        除）。"""
        self.make_task(final_review=False)
        support.acquire_guard(self.bound_root(self.tid), "other-task")
        result = self.evaluate()
        self.assertEqual(result["decision"], "block")
        self.assertEqual(result["check"], "writer_guard")
        self.assertEqual(result["detail"], {"holder_task_id": "other-task"})
        self.assertIn("other-task", result["reason"])
        self.assertIn(
            "clears its leftover record automatically", result["reason"])
        self.assertEqual(self.load(self.tid)["status"], "active")
        support.release_guard(self.bound_root(self.tid), "other-task")

    def test_missing_reservation_blocks(self):
        """有活预约批次而守卫缺失 → block（missing writer reservation，
        detail 带批次号）。"""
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
        self.assertIn(str(number), result["reason"])
        # 失败路径零副作用
        self.assertEqual(self.load(self.tid)["status"], "active")


# —— 2. cancel ——

class TestCancelBranch(CompletionCase):

    def test_cancel_with_in_flight_blocks_with_full_path(self):
        """取消未确认 + 在途批次 → block cancel {batches, run_ids}；理由
        给 TaskStop → result → finish cancel 的完整路径。"""
        self.make_task(final_review=False)
        number = self.run_batch(run_id="run-1", run_state="running")
        support.request_cancel(self.repo, self.tid)
        result = self.evaluate()
        self.assertEqual(result["decision"], "block")
        self.assertEqual(result["check"], "cancel")
        self.assertEqual(
            result["detail"], {"batches": [number], "run_ids": ["run-1"]})
        self.assertIn("TaskStop", result["reason"])
        self.assertIn("finish %s cancel" % self.tid, result["reason"])
        self.assertEqual(self.load(self.tid)["status"], "active")

    def test_cancel_with_reserved_unsubmitted_blocks(self):
        """取消未确认 + 已预约未提交 → block cancel {batches}；理由把
        两类批次分开指引（release 先行；未知提交先核实、绝不重派），
        最后给 finish cancel。"""
        self.make_task(final_review=False)
        number = support.compile_batch(self.repo, self.tid, [self.node()])
        support.reserve(self.repo, self.tid, number)
        support.request_cancel(self.repo, self.tid)
        result = self.evaluate()
        self.assertEqual(result["decision"], "block")
        self.assertEqual(result["check"], "cancel")
        self.assertEqual(result["detail"], {"batches": [number]})
        self.assertIn("--release", result["reason"])
        self.assertIn("Reserved but never submitted", result["reason"])
        self.assertIn("Unknown submission outcome", result["reason"])
        self.assertIn("never re-dispatch", result["reason"])
        self.assertIn("finish %s cancel" % self.tid, result["reason"])

    def test_cancel_with_unknown_submit_blocks(self):
        """取消未确认 + 提交结果未知 → block cancel {batches}。"""
        self.make_task(final_review=False)
        number = support.compile_batch(self.repo, self.tid, [self.node()])
        support.reserve(self.repo, self.tid, number)
        support.mark_unknown(self.repo, self.tid, number)
        support.request_cancel(self.repo, self.tid)
        result = self.evaluate()
        self.assertEqual(result["decision"], "block")
        self.assertEqual(result["check"], "cancel")
        self.assertEqual(result["detail"], {"batches": [number]})

    def test_plain_cancel_blocks_with_empty_detail(self):
        """取消未确认且无在途 / 预约 / 未知提交 → block cancel {}。"""
        self.make_task(final_review=False)
        support.compile_batch(self.repo, self.tid, [self.node()])
        support.request_cancel(self.repo, self.tid)
        result = self.evaluate()
        self.assertEqual(result["decision"], "block")
        self.assertEqual(result["check"], "cancel")
        self.assertEqual(result["detail"], {})
        self.assertIn("finish %s cancel" % self.tid, result["reason"])

    def test_confirmed_cancel_does_not_hit_cancel_check(self):
        """已确认的取消（终态）走终态 allow，不再命中查 2。"""
        self.make_task(final_review=False)
        support.compile_batch(self.repo, self.tid, [self.node()])
        support.request_cancel(self.repo, self.tid)
        task.cancel(self.repo, self.tid)
        result = self.evaluate()
        self.assertEqual(result["decision"], "allow")


# —— 4. 无状态事实的 run ——

class TestUnknownRunBlock(CompletionCase):

    def test_unknown_run_blocks_as_submit(self):
        """run.state == "unknown" → block submit {batches, run_ids,
        unknown_run}；理由给核实（GetWorkflowRun / ListWorkflowRuns）与
        登记（result）路径。"""
        self.make_task(final_review=False)
        number = self.run_batch(run_id="run-1", run_state="completed")
        st = self.load(self.tid)
        st["batches"][0]["run"]["state"] = "unknown"
        st["batches"][0]["run"]["source"] = "unknown"

        def _mutate(current):
            current["batches"][0]["run"]["state"] = "unknown"
            current["batches"][0]["run"]["source"] = "unknown"
            return current

        state.update_task_state(self.repo, self.tid, _mutate)
        result = self.evaluate()
        self.assertEqual(result["decision"], "block")
        self.assertEqual(result["check"], "submit")
        self.assertEqual(
            result["detail"],
            {"batches": [number], "run_ids": ["run-1"],
             "unknown_run": True})
        self.assertIn("GetWorkflowRun", result["reason"])
        self.assertIn("result %s" % self.tid, result["reason"])
        self.assertEqual(self.load(self.tid)["status"], "active")


# —— 4b. 理由模板的 `result` 命令形状（M2：与 CLI 的 --batch 参数一致） ——

class TestResultHintTemplates(unittest.TestCase):
    """完成门理由模板里 `result` 命令提示的形状（M2）。

    CLI 的 `result` 以 `--batch <k>` 取批号（cli._cmd_result 的
    value_flags）；旧文案 `result <task> <k> --run <id> --state ...` 把
    批号当位置参数，照做会以退出码 2 被用法错误拒绝——提示必须写成
    `result <task> --batch <k> --run <id> --state ...`。
    """

    def test_every_result_template_carries_batch_flag(self):
        """模块里所有点名 `result` 命令的理由模板都带 `--batch <k>`。"""
        templates = [
            (name, getattr(completion, name))
            for name in dir(completion)
            if name.isupper() and isinstance(getattr(completion, name), str)
            and "`result " in getattr(completion, name)]
        self.assertEqual(
            sorted(name for name, _ in templates),
            ["CANCEL_IN_FLIGHT_REASON_TEMPLATE",
             "UNKNOWN_RUN_REASON_TEMPLATE"])
        for name, text in templates:
            with self.subTest(template=name):
                self.assertIn(
                    "`result %s --batch <k> --run <id> --state", text)

    def test_rendered_cancel_in_flight_hint_uses_batch_flag(self):
        """渲染后的取消在途理由给出 CLI 接受的 result 命令形状。"""
        reason = completion.CANCEL_IN_FLIGHT_REASON_TEMPLATE % (
            "task-x", 1, "run-9", "task-x", "task-x")
        self.assertIn(
            "`result task-x --batch <k> --run <id> --state stopped",
            reason)

    def test_rendered_unknown_run_hint_uses_batch_flag(self):
        """渲染后的 unknown run 理由给出 CLI 接受的 result 命令形状。"""
        reason = completion.UNKNOWN_RUN_REASON_TEMPLATE % (
            "task-x", 1, "run-9", "task-x")
        self.assertIn(
            "`result task-x --batch <k> --run <id> --state <s>", reason)


# —— 5a. 在途放行 ——

class TestInFlightPass(CompletionCase):

    def test_in_flight_pass_with_clean_detail(self):
        """running 的 run → pass；detail 四键齐备；状态与守卫不动。"""
        self.make_task(final_review=False)
        number = self.run_batch(run_id="run-1", run_state="running")
        result = self.evaluate()
        self.assertEqual(result["decision"], "pass")
        self.assertIsNone(result["check"])
        self.assertIsNone(result["reason"])
        self.assertEqual(
            result["detail"],
            {"in_flight": True, "batches": [number],
             "run_ids": ["run-1"], "out_of_scope": []})
        self.assertEqual(self.load(self.tid)["status"], "active")
        holder = writer_guard.inspect(self.bound_root(self.tid))
        self.assertEqual(holder["task_id"], self.tid)

    def test_in_flight_pass_carries_out_of_scope_in_detail(self):
        """实施中放行带越界文件 → out_of_scope 清单进 detail，不拦截。"""
        self.make_task(final_review=False)
        self.run_batch(run_id="run-1", run_state="running")
        self.write("stray.txt")
        result = self.evaluate()
        self.assertEqual(result["decision"], "pass")
        self.assertEqual(result["detail"]["out_of_scope"], ["stray.txt"])
        self.assertEqual(self.load(self.tid)["status"], "active")


# —— 5a-continuity. 放行前的延续性 hold（continuity） ——

def _iso_ahead(seconds):
    """当前 UTC 时刻偏移 seconds 秒的 ISO8601 串（毫秒精度 Z 形态）。"""
    moment = datetime.now(timezone.utc) + timedelta(seconds=seconds)
    return "%s.%03dZ" % (moment.strftime("%Y-%m-%dT%H:%M:%S"),
                         moment.microsecond // 1000)


class ContinuityHoldCase(CompletionCase):
    """延续性 hold 夹具：自动续跑任务 + 隔离配置 + 缓存 reset 注入。

    基类 CompletionCase（support.GitRepoCase 子类）提供 evaluate /
    load 等装置助手；本夹具在此基础上替换任务装置：

    - runtime.config.ENV_HOME 指向空临时目录（用户级配置隔离，绝不读
      真实用户配置）；
    - runtime.quota.resolver.cached_reset_at 补丁为恒返回一小时后的未
      来 reset（离线口径：continuity.evaluate_task 的 reset_at=None 走
      该注入面），需要别的口径的用例在测试内再覆盖；
    - 任务经 start_task 正门以 resume={"mode": "auto", "max": 3} 建
      （自动档）；批次经正门一条龙且 run 绑定为 running（在途放行面）；
      reserve 时延续性闸以豁免 verdict 放行
      （continuity.not_required(STATE_WAIVED, "test")——task-gate 块
      已落地的 reserve 延续性闸的测试口径）。
    """

    # 终审义务的冻结口径（夹具缺省关；终审进行中的用例覆盖为 True）
    FINAL_REVIEW = False

    def setUp(self):
        support.GitRepoCase.setUp(self)
        self.tid = "completion-contin"
        # 用户级配置隔离：ENV_HOME → 空临时目录
        home = tempfile.mkdtemp(prefix="glm-completion-home-")
        self.addCleanup(shutil.rmtree, home, True)
        self.home = home
        env_patch = mock.patch.dict(os.environ, {config.ENV_HOME: home})
        env_patch.start()
        self.addCleanup(env_patch.stop)
        # 额度缓存 reset 注入（离线）：一小时后的未来 reset
        self.reset_at = _iso_ahead(3600)
        reset_patch = mock.patch.object(resolver, "cached_reset_at",
                                        return_value=self.reset_at)
        reset_patch.start()
        self.addCleanup(reset_patch.stop)
        self.make_auto_task(final_review=self.FINAL_REVIEW)
        self.add_in_flight_batch()

    # —— 装置助手 ——

    def make_auto_task(self, task_id=None, final_review=False):
        """自动续跑任务（start_task 正门，resume={"mode": "auto", "max": 3}）。"""
        values = support.policy()
        values["final_review"] = final_review
        options = {"policy": values, "roles": support.roles(),
                   "resume": {"mode": "auto", "max": 3}}
        return task.start_task(self.repo, task_id or self.tid,
                               "continuity 夹具测试任务", [self.node()],
                               options)

    def add_in_flight_batch(self, task_id=None, run_id="run-1"):
        """compile → reserve（延续性豁免 verdict）→ bind → report running。"""
        task_id = task_id or self.tid
        number = support.compile_batch(self.repo, task_id, [self.node()])
        task.reserve(self.repo, task_id, number,
                     continuity=continuity.not_required(
                         continuity.STATE_WAIVED, "test"))
        support.bind(self.repo, task_id, number, run_id)
        support.report(self.repo, task_id, number, run_id, "running")
        return number

    def arm_future(self, carrier_id="carrier-cont-1"):
        """以未来时刻武装唤醒计时器（armed 用例共享）。"""
        return task.arm_wake(self.repo, self.tid, carrier_id,
                             _iso_ahead(3600))

    def arm_past(self, carrier_id="carrier-cont-1"):
        """以过期时刻武装唤醒计时器（expired 用例）。"""
        return task.arm_wake(self.repo, self.tid, carrier_id,
                             _iso_ahead(-3600))

    def write_user_config(self, text):
        """直写用户级 config.json 原文（构造损坏配置用例）。"""
        path = Path(self.home) / "config.json"
        path.write_text(text, encoding="utf-8")


class TestContinuityUnarmedHold(ContinuityHoldCase):

    def test_unarmed_inflight_auto_task_is_held(self):
        """未武装自动任务在途 → block continuity；detail 恰三键，理由
        给 wake → rearm 重武装路径；失败路径零副作用。"""
        result = self.evaluate()
        self.assertEqual(result["decision"], "block")
        self.assertEqual(result["check"], "continuity")
        self.assertEqual(
            result["detail"],
            {"timer": "not armed", "carrier_id": None,
             "reason": "not_armed"})
        self.assertIn("no resume timer", result["reason"])
        self.assertIn("wake %s" % self.tid, result["reason"])
        self.assertIn("rearm.command", result["reason"])
        self.assertEqual(self.load(self.tid)["status"], "active")
        holder = writer_guard.inspect(self.bound_root(self.tid))
        self.assertEqual(holder["task_id"], self.tid)

    def test_unarmed_reason_has_no_verify_carrier_note(self):
        """not_armed 的拦截理由不带 verify_carrier 出路说明（逐字不变）。"""
        result = self.evaluate()
        self.assertEqual(result["check"], "continuity")
        self.assertNotIn("verify_carrier", result["reason"])


class TestContinuityArmedPass(ContinuityHoldCase):

    def test_armed_running_carrier_passes_with_continuity_key(self):
        """armed + 未来 wake_at + 探针报 running → pass；在途键齐备，
        detail 带恰三键 continuity（armed / None / running）。"""
        self.arm_future()
        with mock.patch("runtime.timer_probe.running",
                        return_value={"state": "running", "method": "cim",
                                      "pids": [4242]}):
            result = self.evaluate()
        self.assertEqual(result["decision"], "pass")
        self.assertIsNone(result["check"])
        self.assertIsNone(result["reason"])
        self.assertEqual(
            result["detail"],
            {"in_flight": True, "batches": [1], "run_ids": ["run-1"],
             "out_of_scope": [],
             "continuity": {"state": "armed", "reason": None,
                            "liveness": "running"}})


class TestContinuityCarrierNotRunningHold(ContinuityHoldCase):

    def test_armed_dead_carrier_blocks(self):
        """armed + 探针报 absent → block continuity（reason
        carrier_not_running；timer 文案点名载体）。"""
        self.arm_future()
        with mock.patch("runtime.timer_probe.running",
                        return_value={"state": "absent", "method": "cim",
                                      "pids": []}):
            result = self.evaluate()
        self.assertEqual(result["decision"], "block")
        self.assertEqual(result["check"], "continuity")
        self.assertEqual(
            result["detail"],
            {"timer": "carrier carrier-cont-1 is not running",
             "carrier_id": "carrier-cont-1",
             "reason": "carrier_not_running"})

    def test_carrier_not_running_reason_names_verify_carrier_escape(self):
        """carrier_not_running 的拦截理由追加宿主进程表 / verify_carrier
        的出路说明；其余 reason 的理由逐字不变。"""
        self.arm_future()
        with mock.patch("runtime.timer_probe.running",
                        return_value={"state": "absent", "method": "cim",
                                      "pids": []}):
            result = self.evaluate()
        self.assertIn("set `verify_carrier` to `false`", result["reason"])


class TestContinuityVerifyFalseSkipsProbe(ContinuityHoldCase):

    def test_verify_carrier_false_passes_without_probe(self):
        """armed + 项目配置 verify_carrier=false → 探针不发起
        （liveness None）→ armed 放行，detail 带 continuity 键。"""
        self.arm_future()
        cfg_dir = Path(self.repo) / ".glm-conductor"
        cfg_dir.mkdir(exist_ok=True)
        (cfg_dir / "config.json").write_text('{"verify_carrier": false}',
                                             encoding="utf-8")
        with mock.patch("runtime.timer_probe.running") as probe:
            result = self.evaluate()
        probe.assert_not_called()
        self.assertEqual(result["decision"], "pass")
        self.assertEqual(
            result["detail"]["continuity"],
            {"state": "armed", "reason": None, "liveness": None})


class TestContinuityWaivedPasses(ContinuityHoldCase):

    def test_budget_exhausted_waives_the_hold(self):
        """count == max → 规划不出计时器（budget_exhausted）→ waived
        放行，detail 带 continuity 键（liveness None）。"""
        def _mutate(current):
            current["resume"]["count"] = current["resume"]["max"]
            return current
        state.update_task_state(self.repo, self.tid, _mutate)
        result = self.evaluate()
        self.assertEqual(result["decision"], "pass")
        self.assertEqual(
            result["detail"]["continuity"],
            {"state": "waived", "reason": "budget_exhausted",
             "liveness": None})

    def test_no_reset_at_waives_the_hold(self):
        """无 reset 可读（cached_reset_at → None）→ waived / no_reset_at
        放行。"""
        with mock.patch.object(resolver, "cached_reset_at",
                               return_value=None):
            result = self.evaluate()
        self.assertEqual(result["decision"], "pass")
        self.assertEqual(
            result["detail"]["continuity"],
            {"state": "waived", "reason": "no_reset_at", "liveness": None})

    def test_corrupt_user_config_waives_the_hold(self):
        """用户配置损坏（非法 JSON）→ pass，waived / config_error。"""
        self.write_user_config("{ broken json")
        result = self.evaluate()
        self.assertEqual(result["decision"], "pass")
        self.assertEqual(
            result["detail"]["continuity"],
            {"state": "waived", "reason": "config_error",
             "liveness": None})


class TestContinuityExpiredHold(ContinuityHoldCase):

    def test_expired_wake_blocks(self):
        """armed 但 wake_at 已过 → block continuity（reason expired；
        timer 文案带过期时刻；理由模板同拦）。"""
        self.arm_past()
        with mock.patch("runtime.timer_probe.running",
                        return_value={"state": "absent", "method": "cim",
                                      "pids": []}):
            result = self.evaluate()
        self.assertEqual(result["decision"], "block")
        self.assertEqual(result["check"], "continuity")
        self.assertEqual(result["detail"]["reason"], "expired")
        self.assertIn("expired at", result["detail"]["timer"])
        self.assertIn("- Timer: expired at", result["reason"])

    def test_expired_reason_has_no_verify_carrier_note(self):
        """expired 的拦截理由不带 verify_carrier 出路说明（逐字不变）。"""
        self.arm_past()
        with mock.patch("runtime.timer_probe.running",
                        return_value={"state": "absent", "method": "cim",
                                      "pids": []}):
            result = self.evaluate()
        self.assertEqual(result["check"], "continuity")
        self.assertNotIn("verify_carrier", result["reason"])


class TestContinuityManualTaskKeepsDetail(ContinuityHoldCase):

    def test_manual_task_pass_keeps_original_detail(self):
        """手动档任务 → off → pass detail 保持原四键形状（无 continuity
        键）。自动任务先收尾为终态让出写者守卫，手动档任务随后正门预
        约自己的批次。"""
        task.complete(self.repo, self.tid)
        tid_manual = "completion-manual"
        support.make_task(self.repo, tid_manual, nodes=[self.node()],
                          final_review=False)
        number = support.compile_batch(self.repo, tid_manual, [self.node()])
        support.reserve(self.repo, tid_manual, number)
        support.bind(self.repo, tid_manual, number, "run-1")
        support.report(self.repo, tid_manual, number, "run-1", "running")
        result = self.evaluate(tid_manual)
        self.assertEqual(result["decision"], "pass")
        self.assertEqual(
            result["detail"],
            {"in_flight": True, "batches": [number],
             "run_ids": ["run-1"], "out_of_scope": []})
        self.assertNotIn("continuity", result["detail"])


class TestContinuityReviewPendingPass(ContinuityHoldCase):

    # 终审进行中的放行分支需要终审义务（policy.final_review = True）
    FINAL_REVIEW = True

    def _review_pending_task(self):
        """在途 run 终结 + 验收通过 + pending 终审（交付一致）。"""
        st = self.load(self.tid)
        number = st["batches"][0]["batch"]
        support.report(self.repo, self.tid, number, "run-1", "completed",
                       blocks={"build": {"status": "complete",
                                         "gate": "passed"}})
        support.validate(self.repo, self.tid, "passed")
        support.review(self.repo, self.tid, "pending",
                       dispatch_agent="agent-7")

    def test_unarmed_review_pending_blocks_on_continuity(self):
        """终审进行中放行前问延续性：未武装 → block continuity（恰一
        条重武装理由）。"""
        self._review_pending_task()
        result = self.evaluate()
        self.assertEqual(result["decision"], "block")
        self.assertEqual(result["check"], "continuity")
        self.assertEqual(result["detail"]["timer"], "not armed")
        self.assertIn("no resume timer", result["reason"])

    def test_armed_review_pending_passes_with_continuity_key(self):
        """终审进行中 + armed + 探针报 running → pass，detail 带
        continuity 键（armed / None / running）。"""
        self._review_pending_task()
        self.arm_future()
        with mock.patch("runtime.timer_probe.running",
                        return_value={"state": "running", "method": "cim",
                                      "pids": [4242]}):
            result = self.evaluate()
        self.assertEqual(result["decision"], "pass")
        self.assertEqual(
            result["detail"],
            {"review_pending": True, "reviewer": "glm-reviewer",
             "continuity": {"state": "armed", "reason": None,
                            "liveness": "running"}})


class TestContinuityVocabulary(unittest.TestCase):

    def test_continuity_is_last_check_name(self):
        """COMPLETION_CHECKS 恰七名：前六名原序不变，continuity 恒末位。"""
        self.assertEqual(
            completion.COMPLETION_CHECKS,
            ("writer_guard", "cancel", "submit", "ownership",
             "validation", "review", "continuity"))
        self.assertEqual(completion.COMPLETION_CHECKS[-1], "continuity")


# —— 5b. submit ——

class TestSubmitBranch(CompletionCase):

    def test_reserved_not_submitted_blocks_with_script_lines(self):
        """已预约未提交 → block submit {batches}；理由逐批列 script 并给
        launch / release 两条出路。"""
        self.make_task(final_review=False)
        number = support.compile_batch(self.repo, self.tid, [self.node()])
        support.reserve(self.repo, self.tid, number)
        script = self.load(self.tid)["batches"][0]["script"]
        result = self.evaluate()
        self.assertEqual(result["decision"], "block")
        self.assertEqual(result["check"], "submit")
        self.assertEqual(result["detail"], {"batches": [number]})
        self.assertIn(script, result["reason"])
        self.assertIn("launch", result["reason"])
        self.assertIn("--release", result["reason"])
        self.assertEqual(self.load(self.tid)["status"], "active")

    def test_submit_unknown_blocks(self):
        """提交结果未知 → block submit {batches, unknown}；理由给核实路
        径（ListWorkflowRuns / GetWorkflowRun）与不重派口径。"""
        self.make_task(final_review=False)
        number = support.compile_batch(self.repo, self.tid, [self.node()])
        support.reserve(self.repo, self.tid, number)
        support.mark_unknown(self.repo, self.tid, number)
        result = self.evaluate()
        self.assertEqual(result["decision"], "block")
        self.assertEqual(result["check"], "submit")
        self.assertEqual(
            result["detail"], {"batches": [number], "unknown": True})
        self.assertIn("ListWorkflowRuns", result["reason"])
        self.assertIn("redispatch", result["reason"])

# —— 6. ownership ——

class TestOwnershipCheck(CompletionCase):

    def test_untracked_out_of_scope_blocks_with_block_ids(self):
        """untracked 越界 → block ownership（越界清单 + blocks 节点 id）。"""
        self.make_task(final_review=False)
        support.compile_batch(self.repo, self.tid, [self.node()])
        self.write("stray.txt")
        result = self.evaluate()
        self.assertEqual(result["decision"], "block")
        self.assertEqual(result["check"], "ownership")
        self.assertEqual(result["detail"]["out_of_scope"], ["stray.txt"])
        self.assertEqual(result["detail"]["block_ids"], ["build"])
        self.assertIn("- stray.txt", result["reason"])
        self.assertIn("build", result["reason"])

    def test_committed_out_of_scope_blocks(self):
        """已提交的越界改动（committed 层）→ block ownership（committed
        层记录永不豁免）。"""
        self.make_task(final_review=False)
        support.compile_batch(self.repo, self.tid, [self.node()])
        self.write("rogue.txt", b"committed rogue\n")
        support.run_git(self.repo, "add", ".")
        support.run_git(self.repo, "commit", "-m", "rogue")
        result = self.evaluate()
        self.assertEqual(result["decision"], "block")
        self.assertEqual(result["check"], "ownership")
        self.assertIn("rogue.txt", result["detail"]["out_of_scope"])
        self.assertIn("rogue.txt", result["reason"])

    def test_dirty_baseline_exempt(self):
        """启动时就存在的脏改动保持原样 → pre_existing 豁免 → 越过查 5
        落到无 run 拦截。"""
        self.write("rogue.txt", b"pre-existing rogue\n")
        self.make_task(final_review=False)
        support.compile_batch(self.repo, self.tid, [self.node()])
        result = self.evaluate()
        self.assertNotEqual(result["check"], "ownership")
        self.assertEqual(result["check"], "validation")
        self.assertEqual(result["detail"], {"no_run": True})

    def test_dirty_baseline_modified_after_start_not_exempt(self):
        """既有脏改动启动后被修改 → 不再豁免 → out_of_scope。"""
        self.write("rogue.txt", b"pre-existing rogue\n")
        self.make_task(final_review=False)
        support.compile_batch(self.repo, self.tid, [self.node()])
        self.write("rogue.txt", b"changed after start\n")
        result = self.evaluate()
        self.assertEqual(result["check"], "ownership")
        self.assertIn("rogue.txt", result["detail"]["out_of_scope"])


# —— 7. 无 run 拦截 ——

class TestNoRunBlock(CompletionCase):

    def test_zero_runs_blocks_as_validation_no_run(self):
        """零 run → block validation + {"no_run": true}（check 名复用）；
        理由给 compile → reserve → 提交 → launch 的新流程。"""
        self.make_task(final_review=False)
        support.compile_batch(self.repo, self.tid, [self.node()])
        result = self.evaluate()
        self.assertEqual(result["decision"], "block")
        self.assertEqual(result["check"], "validation")
        self.assertEqual(result["detail"], {"no_run": True})
        self.assertIn("no workflow run at all", result["reason"])
        self.assertIn("reserve", result["reason"])
        self.assertIn("launch", result["reason"])


# —— 8. validation ——

class TestValidationBranch(CompletionCase):

    def test_validation_none_blocks(self):
        """无验收记录 → block validation {status: None}。"""
        self.make_task(final_review=False)
        self.run_batch(run_id="run-1", run_state="completed")
        result = self.evaluate()
        self.assertEqual(result["decision"], "block")
        self.assertEqual(result["detail"], {"status": None})
        self.assertIn("validate %s passed" % self.tid, result["reason"])

    def test_validation_failed_blocks(self):
        """validation.status=failed → block validation（点名 status）。"""
        self.make_task(final_review=False)
        self.run_batch(run_id="run-1", run_state="completed")
        support.validate(self.repo, self.tid, "failed")
        result = self.evaluate()
        self.assertEqual(result["decision"], "block")
        self.assertEqual(result["check"], "validation")
        self.assertEqual(result["detail"], {"status": "failed"})
        self.assertIn(
            completion.VALIDATION_MISSING_REASON_TEMPLATE
            % (self.tid, "failed", self.tid), result["reason"])

    def test_validation_uncovered_blocks(self):
        """验收后新批次有 run 且已终结 → 验收未覆盖该批次 → block
        validation {uncovered_batches}（点名批次）。"""
        self.make_task(final_review=False)
        self.validated_task(run_id="run-1")
        number = self.run_batch(nodes=("build",), run_id="run-2",
                                run_state="completed")
        result = self.evaluate()
        self.assertEqual(result["decision"], "block")
        self.assertEqual(result["check"], "validation")
        self.assertEqual(result["detail"], {"uncovered_batches": [number]})
        self.assertIn("validate %s passed" % self.tid, result["reason"])

    def test_validation_blocks_not_passed_named(self):
        """验收因块未成功被拦：块结果里确有未成功块 → detail 逐块点名
        （blocks_not_passed），理由给修复工作流 → 重验收的操作说明。"""
        self.make_task(final_review=False)
        self.run_batch(run_id="run-1", run_state="completed",
                       blocks={"build": {"status": "failed",
                                         "gate": "error"}})
        support.validate(self.repo, self.tid, "failed")
        result = self.evaluate()
        self.assertEqual(result["decision"], "block")
        self.assertEqual(result["check"], "validation")
        self.assertEqual(
            result["detail"],
            {"status": "failed",
             "blocks_not_passed": [{"id": "build", "status": "failed",
                                    "gate": "error"}]})
        self.assertIn("build: status=failed gate=error", result["reason"])
        self.assertIn("--kind fix", result["reason"])
        self.assertIn("validate %s passed" % self.tid, result["reason"])
        self.assertEqual(self.load(self.tid)["status"], "active")

    def test_validation_stale_blocks(self):
        """验收后 owned 文件再变（交付身份变了）→ block validation
        {stale: true}。"""
        self.make_task(final_review=False)
        self.validated_task()
        self.write("src/build.py", b"edited after validation\n")
        result = self.evaluate()
        self.assertEqual(result["decision"], "block")
        self.assertEqual(result["check"], "validation")
        self.assertEqual(result["detail"], {"stale": True})
        self.assertIn("validate %s passed" % self.tid, result["reason"])

# —— 9. review ——

class TestReviewBranch(CompletionCase):

    def test_review_missing_blocks_with_verdict_none(self):
        """final_review=True 无评审记录 → block review {verdict: None}；
        理由逐字等于缺失模板插值。"""
        self.make_task(final_review=True)
        self.validated_task()
        result = self.evaluate()
        self.assertEqual(result["decision"], "block")
        self.assertEqual(result["check"], "review")
        self.assertEqual(result["detail"], {"verdict": None})
        self.assertEqual(
            result["reason"],
            completion.REVIEW_MISSING_REASON_TEMPLATE
            % (self.tid, None, self.tid))

    def test_pending_review_with_same_delivery_passes(self):
        """pending 且交付一致 → pass 放行（终审进行中）；状态与守卫不动。"""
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
        holder = writer_guard.inspect(self.bound_root(self.tid))
        self.assertEqual(holder["task_id"], self.tid)

    def test_pending_interrupted_blocks(self):
        """pending 且 dispatch.state == "interrupted" → block（先续接 /
        读转录，确无裁决才重派）。"""
        self.make_task(final_review=True)
        self.validated_task()
        support.review(self.repo, self.tid, "pending",
                       dispatch_agent="agent-7")
        self.set_review_dispatch_interrupted()
        result = self.evaluate()
        self.assertEqual(result["decision"], "block")
        self.assertEqual(result["check"], "review")
        self.assertEqual(
            result["detail"],
            {"verdict": "pending", "pending_interrupted": True})
        self.assertIn("SendMessage", result["reason"])
        self.assertIn("interrupted", result["reason"])
        self.assertIn("pending --dispatch <agent id>", result["reason"])

    def test_pending_stale_blocks(self):
        """pending 落记后 owned 文件再变，重验刷新验收面 → 验证新鲜、
        评审过期 → block review {verdict, stale}。"""
        self.make_task(final_review=True)
        self.validated_task()
        support.review(self.repo, self.tid, "pending",
                       dispatch_agent="agent-7")
        self.write("src/build.py", b"edited after review\n")
        support.validate(self.repo, self.tid, "passed")
        result = self.evaluate()
        self.assertEqual(result["decision"], "block")
        self.assertEqual(result["check"], "review")
        self.assertEqual(
            result["detail"], {"verdict": "pending", "stale": True})
        self.assertIn("stale", result["reason"])

    def test_fix_first_blocks_with_dedicated_reason(self):
        """fix-first 裁决 → block review；理由逐字等于 fix-first 专模板。"""
        self.make_task(final_review=True)
        self.validated_task()
        support.review(self.repo, self.tid, "fix-first")
        result = self.evaluate()
        self.assertEqual(result["decision"], "block")
        self.assertEqual(result["check"], "review")
        self.assertEqual(
            result["reason"],
            completion.FIX_FIRST_REASON_TEMPLATE % (self.tid, self.tid))
        self.assertEqual(result["detail"], {"verdict": "fix-first"})

    def test_rethink_blocks_with_dedicated_reason(self):
        """rethink 裁决 → block review；理由逐字等于 rethink 专模板。"""
        self.make_task(final_review=True)
        self.validated_task()
        support.review(self.repo, self.tid, "rethink")
        result = self.evaluate()
        self.assertEqual(result["decision"], "block")
        self.assertEqual(result["check"], "review")
        self.assertEqual(
            result["reason"],
            completion.RETHINK_REASON_TEMPLATE % self.tid)
        self.assertEqual(result["detail"], {"verdict": "rethink"})

    def test_ship_stale_blocks(self):
        """ship 评审后 owned 文件再变，重验刷新验收面 → block review
        {verdict: ship, stale}。"""
        self.make_task(final_review=True)
        self.validated_task()
        support.review(self.repo, self.tid, "ship")
        self.write("src/build.py", b"edited after ship\n")
        support.validate(self.repo, self.tid, "passed")
        result = self.evaluate()
        self.assertEqual(result["decision"], "block")
        self.assertEqual(result["check"], "review")
        self.assertEqual(
            result["detail"], {"verdict": "ship", "stale": True})
        self.assertIn("stale", result["reason"])

# —— 10. 全过 → allow（就地完成） ——

class TestAllowBranch(CompletionCase):

    def test_ship_fresh_allows_and_completes(self):
        """新鲜 ship → allow + 任务就地 completed + 守卫（预约）释放 +
        task_finished 事件。"""
        self.make_task(final_review=True)
        self.validated_task()
        support.review(self.repo, self.tid, "ship")
        result = self.evaluate()
        self.assertEqual(
            result, {"decision": "allow", "check": None, "detail": None,
                     "reason": None})
        self.assertEqual(self.load(self.tid)["status"], "completed")
        self.assertIsNone(writer_guard.inspect(self.bound_root(self.tid)))
        names = [event.get("event") for event in self.events(self.tid)]
        self.assertEqual(names[-1], "task_finished")
        self.assertEqual(self.events(self.tid)[-1]["outcome"], "completed")

    def test_final_review_false_allows_and_completes(self):
        """final_review=False → 验收通过即完成（无评审也 allow）。"""
        self.make_task(final_review=False)
        self.validated_task()
        result = self.evaluate()
        self.assertEqual(result["decision"], "allow")
        self.assertEqual(self.load(self.tid)["status"], "completed")
        self.assertIsNone(writer_guard.inspect(self.bound_root(self.tid)))

    def test_fix_first_extra_round_legal_path_completes(self):
        """extra_round 之后的合法路径：fix-first ×2 → 上限停泊 → 用户
        extra_round 授权登记第三轮 → 修复 → 重新验收 → ship 终审 →
        完成判定 allow + completed。"""
        self.make_task(final_review=True)
        self.validated_task()
        support.review(self.repo, self.tid, "fix-first")
        self.write("src/build.py", b"fix 1\n")
        self.run_batch(nodes=("build",), run_id="run-2",
                       run_state="completed")
        support.validate(self.repo, self.tid, "passed")
        support.review(self.repo, self.tid, "fix-first")
        self.write("src/build.py", b"fix 2\n")
        self.run_batch(nodes=("build",), run_id="run-3", run_state="completed")
        support.validate(self.repo, self.tid, "passed")
        # 上限命中：不记录、停泊 waiting_user
        with self.assertRaises(ValueError) as cm:
            support.review(self.repo, self.tid, "fix-first")
        self.assertIn("fix round cap (2) reached", str(cm.exception))
        self.assertEqual(self.load(self.tid)["status"], "waiting_user")
        # 用户明确授权追加一轮（extra_round）：记录第三轮并转回 active
        task.record_review(self.repo, self.tid, "glm-reviewer",
                           "fix-first", extra_round=True)
        st = self.load(self.tid)
        self.assertEqual(st["status"], "active")
        self.assertEqual(st["fix_rounds"], 3)
        # 修复 → 重新验收 → ship 终审 → 完成判定放行
        self.write("src/build.py", b"fix 3\n")
        self.run_batch(nodes=("build",), run_id="run-4", run_state="completed")
        support.validate(self.repo, self.tid, "passed")
        support.review(self.repo, self.tid, "ship")
        result = self.evaluate()
        self.assertEqual(result["decision"], "allow")
        self.assertEqual(self.load(self.tid)["status"], "completed")
        self.assertIsNone(writer_guard.inspect(self.bound_root(self.tid)))


# —— 10. 拒绝面 ——

class TestRefusals(CompletionCase):

    def test_missing_task_raises(self):
        """任务不存在 → ValueError（完成门无法评估）。"""
        with self.assertRaises(ValueError):
            completion.evaluate(self.repo, "no-such-task")

    def test_corrupt_state_raises(self):
        """state.json JSON 损坏 → ValueError（load_state 不静默）。"""
        path = state.state_path(self.repo, "corrupt-task")
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("{不是 JSON", encoding="utf-8")
        with self.assertRaises(ValueError):
            completion.evaluate(self.repo, "corrupt-task")


if __name__ == "__main__":
    unittest.main()
