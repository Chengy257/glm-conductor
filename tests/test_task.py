#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""runtime.task v3 操作面单元测试。

运行：
    cd <repo_root> && PYTHONUTF8=1 python3 -m unittest tests.test_task -v

覆盖：
    - start_task：成功形状与 task_started 事件；已存在拒绝；options
      非 dict / 缺 worker_model → TypeError；schema 非法拒绝且零落盘；
    - record_launch：成功写入 workflow_runs 并持有写者守卫；run_id
      空 / kind 非法 / resumed_from 非法拒绝；写者守卫被其它任务持
      有时拒绝且零写入；终态冻结；
    - record_validation：记录含 recorded_at；词汇 / 形状拒绝；终态
      冻结；
    - record_review：无 validation 拒绝；手工缺 recorded_at 的
      validation 拒绝；验收后又 launch 新 run 时拒绝；再次 validate
      后放行；fix-first 累加 fix_rounds 且到上限不记录评审并停泊
      waiting_user（R1 §8）；rethink 归零；ship 不变；round 字段正确；
      终态冻结；形状拒绝；
    - arm_wake：成功形状与 wake_armed 事件；manual 模式拒绝；空
      carrier_id / 空 wake_at 拒绝；
    - record_wake_resumed：count 递增、waiting_user → active、
      wake_state 变 "fired"（carrier_id 保留）、事件 payload；预算
      耗尽拒绝；manual 拒绝；终态冻结；
    - set_status：active ↔ waiting_user 双向与同态幂等；终态词汇拒
      绝；迁入 waiting_user 落事件、迁入 active 不落事件；终态迁移
      拒绝；
    - complete / fail / cancel：状态迁移、task_finished payload、写
      锁释放、跨终态拒绝、同终态重放幂等；
    - load_task：存在返回 dict，不存在返回 None，JSON 损坏抛
      ValueError。

全部离线：record_validation / record_review 的 change_id git 现算以
mock 注入固定值（被测不变式是操作面闸与状态事务，与 change_id 派生
无关）。adapter 的关联单据落账本根（repo_root 锚定，与 CWD 无关）。
仅 Python 3 标准库（unittest + tempfile），零第三方依赖。
"""

import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "plugins" / "glm-conductor"))

from runtime import journal, messages, state, task, writer_guard  # noqa: E402
from runtime.durable_io import atomic_write_json  # noqa: E402
from runtime.workflow import adapter as workflow_adapter  # noqa: E402

FIXED_CHANGE_ID = "sha256:" + "0" * 64

# 终态冻结拒绝的辨识锚（messages.TASK_TERMINAL_FROZEN 占位符间的稳
# 定段，单源派生、不在测试内复刻文案）
TERMINAL_FROZEN_MARKER = (
    messages.TASK_TERMINAL_FROZEN.split("%r")[0].split("%s", 2)[-1].strip())


class TaskCase(unittest.TestCase):
    """每测试隔离的临时仓库根 + change_id mock。"""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.repo = self._tmp.name
        patcher = mock.patch.object(
            task, "_compute_change_id", lambda st, root: FIXED_CHANGE_ID)
        patcher.start()
        self.addCleanup(patcher.stop)

    # —— 夹具助手 ——

    def start(self, task_id="t-main", **option_overrides):
        """正门启动一个 standard 保障级任务。"""
        options = {"worker_model": "account:team-a/GLM-5.3-Flash"}
        options.update(option_overrides)
        return task.start_task(self.repo, task_id, "v3 操作面测试任务", [],
                               options)

    def write_state_bytes(self, payload, task_id):
        """绕过全部写入口直接落盘原始字节（构造损坏盘面用）。"""
        path = state.state_path(self.repo, task_id)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(payload)
        return path

    def load_state_bytes(self, task_id):
        """读取任务 state.json 当前原始字节。"""
        return state.state_path(self.repo, task_id).read_bytes()

    def journal_names(self, task_id="t-main"):
        """任务 journal 全部事件名的有序清单。"""
        return [event.get("event")
                for event in journal.read_events(self.repo, task_id)]


# —— 1. start_task ——

class TestStartTask(TaskCase):

    def test_start_writes_state_and_event(self):
        st = self.start()
        self.assertEqual(st["status"], "active")
        self.assertEqual(st["assure"], "standard")
        self.assertIs(st["final_review"], True)
        self.assertEqual(st["worker_model"], "account:team-a/GLM-5.3-Flash")
        self.assertEqual(st["workflow_runs"], [])
        self.assertEqual(st["fix_rounds"], 0)
        loaded = state.load_state(self.repo, "t-main")
        self.assertEqual(loaded, st)
        self.assertEqual(self.journal_names(), ["task_started"])
        started = journal.read_events(self.repo, "t-main")[0]
        self.assertEqual(started["assure"], "standard")
        self.assertIs(started["final_review"], True)
        self.assertEqual(started["worker_model"],
                         "account:team-a/GLM-5.3-Flash")

    def test_start_rejects_existing(self):
        self.start()
        with self.assertRaises(ValueError):
            self.start()
        # 损坏文件也算已存在（load_state 抛 ValueError）
        self.write_state_bytes(b'{"task_id": "t-main", broken', "t-main")
        with self.assertRaises(ValueError):
            self.start()

    def test_start_options_type_and_worker_model_required(self):
        for bad_options in (None, "x", 42, ["worker_model"]):
            with self.assertRaises(TypeError):
                task.start_task(self.repo, "t-opt", "g", [], bad_options)
        # options 为 dict 但缺 worker_model → TypeError
        with self.assertRaises(TypeError):
            task.start_task(self.repo, "t-nomodel", "g", [], {})

    def test_start_schema_invalid_rejected_zero_disk_writes(self):
        # blocks 非 list → new_task_state TypeError（零落盘）
        with self.assertRaises(TypeError):
            task.start_task(self.repo, "t-bad", "g", "not-a-list",
                            {"worker_model": "a/b"})
        self.assertIsNone(state.load_state(self.repo, "t-bad"))
        # assure 词汇非法 → validate 拒绝且零落盘
        with self.assertRaises(ValueError):
            self.start(task_id="t-bad2", assure="high")
        self.assertIsNone(state.load_state(self.repo, "t-bad2"))

    def test_start_passes_resume_option(self):
        st = self.start(task_id="t-resume-opt",
                        resume={"mode": "auto", "max": 3})
        self.assertEqual(st["resume"]["mode"], "auto")
        self.assertEqual(st["resume"]["max"], 3)
        st = self.start(task_id="t-resume-opt2", resume=None)
        self.assertEqual(st["resume"]["mode"], "manual")

    def test_start_flags_and_strict_cross_constraint(self):
        st = self.start(task_id="t-flags", final_review=False)
        self.assertIs(st["final_review"], False)
        # v3 P1-C：auto_approve_workflow 不再是任务字段（options 中的
        # 同名项不再被读取）
        self.assertNotIn("auto_approve_workflow", st)
        # strict + final_review=False → validate 拒绝（交叉约束）
        with self.assertRaises(ValueError):
            self.start(task_id="t-strict-bad", assure="strict",
                       final_review=False)
        self.assertIsNone(state.load_state(self.repo, "t-strict-bad"))

    def test_start_lock_recheck_concurrent_create(self):
        """锁内复核：外部预检读到空盘、锁内读到并发写入的盘面即拒绝。"""
        real_load = state.load_state
        calls = {"n": 0}

        def spy_load(repo_root, tid):
            calls["n"] += 1
            if calls["n"] == 1:
                # 外部预检（返回 None），此刻并发创建者抢先直接落盘
                racer = state.new_task_state(
                    tid, "并发", repository_root=self.repo,
                    worker_model="account:x/m")
                atomic_write_json(
                    state.state_path(repo_root, tid), racer,
                    sort_keys=False)
                return None
            return real_load(repo_root, tid)

        with mock.patch.object(state, "load_state", spy_load):
            with self.assertRaises(ValueError):
                self.start(task_id="t-race")
        self.assertIsNotNone(state.load_state(self.repo, "t-race"))


# —— 2. record_launch ——

class TestRecordLaunch(TaskCase):

    def test_launch_writes_run_and_acquires_guard(self):
        self.start()
        new_state = task.record_launch(self.repo, "t-main", "run-1")
        self.assertEqual(len(new_state["workflow_runs"]), 1)
        entry = new_state["workflow_runs"][0]
        self.assertEqual(entry["run_id"], "run-1")
        self.assertEqual(entry["kind"], "implement")
        self.assertIsNone(entry["resumed_from"])
        self.assertIsInstance(entry["recorded_at"], str)
        self.assertTrue(entry["recorded_at"])
        holder = writer_guard.inspect(self.repo)
        self.assertEqual(holder["task_id"], "t-main")
        self.assertEqual(holder["workflow_run_id"], "run-1")
        self.assertEqual(self.journal_names(),
                         ["task_started", "workflow_started"])
        event = journal.read_events(self.repo, "t-main")[1]
        self.assertEqual(event["workflow_run_id"], "run-1")
        kind = "kind"
        self.assertEqual(event[kind], "implement")
        self.assertIsNone(event["resumed_from"])
        # adapter 关联单据落账本根
        record = workflow_adapter.load_run("t-main", repo_root=self.repo)
        self.assertEqual(record["workflow_run_id"], "run-1")

    def test_launch_shape_rejections_zero_writes(self):
        self.start()
        for run_id in ("", None, 42):
            with self.assertRaises(ValueError):
                task.record_launch(self.repo, "t-main", run_id)
        for bad_kind in ("deploy", "", None):
            with self.assertRaises(ValueError):
                task.record_launch(self.repo, "t-main", "r9", kind=bad_kind)
        for bad_resumed in ("", 42):
            with self.assertRaises(ValueError):
                task.record_launch(self.repo, "t-main", "r9",
                                   resumed_from=bad_resumed)
        # 全部拒绝后零写入
        st = state.load_state(self.repo, "t-main")
        self.assertEqual(st["workflow_runs"], [])
        self.assertEqual(self.journal_names(), ["task_started"])

    def test_launch_guard_conflict_zero_writes(self):
        self.start("t-main")
        self.start("t-other")
        outcome = writer_guard.acquire(self.repo, "t-other",
                                       workflow_run_id="other-run")
        self.assertTrue(outcome["ok"])
        before = self.load_state_bytes("t-main")
        with self.assertRaises(ValueError) as cm:
            task.record_launch(self.repo, "t-main", "run-9")
        self.assertIn("t-other", str(cm.exception))
        self.assertEqual(self.load_state_bytes("t-main"), before)
        self.assertEqual(len(state.load_state(self.repo, "t-main")
                             ["workflow_runs"]), 0)
        # 守卫释放（还原夹具）
        writer_guard.release(self.repo, "t-other")

    def test_launch_terminal_freeze(self):
        self.start()
        task.complete(self.repo, "t-main")
        with self.assertRaises(ValueError) as cm:
            task.record_launch(self.repo, "t-main", "run-9")
        self.assertIn(TERMINAL_FROZEN_MARKER, str(cm.exception))

    def test_launch_missing_task(self):
        with self.assertRaises(ValueError):
            task.record_launch(self.repo, "ghost", "run-1")


# —— 3. record_validation / record_review ——

class TestRecordValidation(TaskCase):

    def test_validation_record_contains_recorded_at(self):
        self.start()
        # 零 run 拦截（S1 §2）之后：验收记账必须先有一次实施 run
        task.record_launch(self.repo, "t-main", "run-1")
        st = task.record_validation(self.repo, "t-main", "passed",
                                    summary="ok",
                                    commands=["python3 -m unittest"])
        validation = st["validation"]
        self.assertEqual(validation["status"], "passed")
        self.assertEqual(validation["change_id"], FIXED_CHANGE_ID)
        self.assertEqual(validation["summary"], "ok")
        self.assertEqual(validation["commands"],
                         ["python3 -m unittest"])
        self.assertIsInstance(validation["recorded_at"], str)
        self.assertTrue(validation["recorded_at"])
        self.assertEqual(self.journal_names(),
                         ["task_started", "workflow_started",
                          "validation_recorded"])

    def test_validation_status_vocabulary(self):
        self.start()
        for bad in ("skipped", "", None):
            with self.assertRaises(ValueError):
                task.record_validation(self.repo, "t-main", bad)
        st = state.load_state(self.repo, "t-main")
        self.assertIsNone(st["validation"]["status"])
        # 拒绝后零写入、零事件
        self.assertEqual(self.journal_names(), ["task_started"])

    def test_validation_terminal_freeze_and_missing(self):
        self.start()
        task.complete(self.repo, "t-main")
        with self.assertRaises(ValueError) as cm:
            task.record_validation(self.repo, "t-main", "passed")
        self.assertIn(TERMINAL_FROZEN_MARKER, str(cm.exception))
        with self.assertRaises(ValueError):
            task.record_validation(self.repo, "ghost", "passed")

    def test_validation_zero_run_rejected(self):
        """零 run 任务的验收记账被拒（S1 §2）：实施必须先交给工作流。"""
        self.start()
        before = self.load_state_bytes("t-main")
        with self.assertRaises(ValueError) as cm:
            task.record_validation(self.repo, "t-main", "passed")
        self.assertIn("no workflow run", str(cm.exception))
        self.assertIn("workflow", str(cm.exception))
        # 拒绝后零写入、零事件
        self.assertEqual(self.load_state_bytes("t-main"), before)
        self.assertEqual(self.journal_names(), ["task_started"])
        # 检查序：词汇外 status 仍在零 run 检查之前拒绝
        with self.assertRaises(ValueError) as cm2:
            task.record_validation(self.repo, "t-main", "skipped")
        self.assertIn("allowed values", str(cm2.exception))


# —— 3b. record_review ——
class TestRecordReview(TaskCase):

    def _validated_task(self):
        """正门构造「已 launch + 已 validate」任务（零 run 拦截之后验收
        必须先有一次实施 run）。"""
        self.start()
        task.record_launch(self.repo, "t-main", "run-1")
        task.record_validation(self.repo, "t-main", "passed")

    def test_review_requires_validation(self):
        self.start()
        with self.assertRaises(ValueError):
            task.record_review(self.repo, "t-main", "glm-reviewer", "ship")
        st = state.load_state(self.repo, "t-main")
        self.assertIsNone(st["review"]["verdict"])
        self.assertEqual(self.journal_names(), ["task_started"])

    def test_review_requires_complete_validation_record(self):
        """手工缺 recorded_at 的 validation（账本漂移盘面）→ 闸一拒绝。"""
        self.start()
        st = state.load_state(self.repo, "t-main")
        st["validation"] = {"status": "passed",
                            "change_id": FIXED_CHANGE_ID,
                            "summary": None, "commands": None,
                            "recorded_at": ""}
        # 账本漂移盘面绕过校验直写（save_state 会拒绝该形状）
        atomic_write_json(state.state_path(self.repo, "t-main"), st,
                          sort_keys=False)
        with self.assertRaises(ValueError):
            task.record_review(self.repo, "t-main", "glm-reviewer", "ship")

    def test_review_rejects_launch_after_validation(self):
        """验收后又 launch 新 run 时拒绝；再次 validate 后放行。"""
        self.start()
        task.record_launch(self.repo, "t-main", "run-1")
        task.record_validation(self.repo, "t-main", "passed")
        task.record_launch(self.repo, "t-main", "run-2")
        with self.assertRaises(ValueError) as cm:
            task.record_review(self.repo, "t-main", "glm-reviewer", "ship")
        self.assertIn("launched after the last validation",
                      str(cm.exception))
        task.record_validation(self.repo, "t-main", "passed")
        st = task.record_review(self.repo, "t-main", "glm-reviewer", "ship")
        self.assertEqual(st["review"]["verdict"], "ship")

    def test_review_fix_first_accumulates_and_cap(self):
        self.start()
        task.record_launch(self.repo, "t-main", "run-1")
        task.record_validation(self.repo, "t-main", "passed")
        s1 = task.record_review(self.repo, "t-main", "glm-reviewer",
                                "fix-first", max_fix_rounds=2)
        self.assertEqual(s1["fix_rounds"], 1)
        self.assertEqual(s1["review"]["round"], 0)
        # ship 不改变 fix_rounds
        s2 = task.record_review(self.repo, "t-main", "glm-reviewer", "ship")
        self.assertEqual(s2["fix_rounds"], 1)
        s3 = task.record_review(self.repo, "t-main", "glm-reviewer",
                                "fix-first", max_fix_rounds=2)
        self.assertEqual(s3["fix_rounds"], 2)
        # fix_rounds=2 时 max=2 上限命中（2+1 > 2）：不记录评审，任务
        # 停泊 waiting_user（R1 §8）
        st = state.load_state(self.repo, "t-main")
        review_before = st["review"]
        with self.assertRaises(ValueError) as cap_cm:
            task.record_review(self.repo, "t-main", "glm-reviewer",
                               "fix-first", max_fix_rounds=2)
        self.assertIn("fix round cap (2) reached", str(cap_cm.exception))
        self.assertIn("parked in waiting_user", str(cap_cm.exception))
        st = state.load_state(self.repo, "t-main")
        self.assertEqual(st["status"], "waiting_user")
        self.assertEqual(st["fix_rounds"], 2)
        self.assertEqual(st["review"], review_before)
        # 停泊恰好落一次 waiting_user 事件
        self.assertEqual(self.journal_names().count("waiting_user"), 1)
        # max_fix_rounds 形状拒绝
        for bad in (-1, True, "2", None):
            with self.assertRaises(ValueError):
                task.record_review(self.repo, "t-main", "r", "ship",
                                   max_fix_rounds=bad)

    def test_review_rethink_resets_fix_rounds(self):
        self.start()
        task.record_launch(self.repo, "t-main", "run-1")
        task.record_validation(self.repo, "t-main", "passed")
        s1 = task.record_review(self.repo, "t-main", "glm-reviewer",
                                "fix-first")
        self.assertEqual(s1["fix_rounds"], 1)
        task.record_validation(self.repo, "t-main", "passed")
        s2 = task.record_review(self.repo, "t-main", "glm-reviewer",
                                "rethink")
        self.assertEqual(s2["fix_rounds"], 0)
        self.assertEqual(s2["review"]["verdict"], "rethink")
        # round = 裁决前已有的 fix_rounds
        self.assertEqual(s2["review"]["round"], 1)

    def test_review_round_field_and_event_payload(self):
        self.start()
        task.record_launch(self.repo, "t-main", "run-1")
        task.record_validation(self.repo, "t-main", "passed")
        s1 = task.record_review(self.repo, "t-main", "glm-reviewer",
                                "fix-first")
        self.assertEqual(s1["review"]["round"], 0)
        task.record_validation(self.repo, "t-main", "passed")
        s2 = task.record_review(self.repo, "t-main", "glm-reviewer",
                                "fix-first")
        self.assertEqual(s2["review"]["round"], 1)
        review_events = journal.tail_events(self.repo, "t-main",
                                            event="review_recorded")
        self.assertEqual([e["round"] for e in review_events], [0, 1])
        self.assertEqual(review_events[0]["reviewer"], "glm-reviewer")
        self.assertEqual(review_events[0]["verdict"], "fix-first")
        self.assertEqual(review_events[0]["change_id"], FIXED_CHANGE_ID)

    def test_review_terminal_freeze(self):
        self._validated_task()
        task.complete(self.repo, "t-main")
        with self.assertRaises(ValueError) as cm:
            task.record_review(self.repo, "t-main", "glm-reviewer", "ship")
        self.assertIn(TERMINAL_FROZEN_MARKER, str(cm.exception))

    def test_review_shape_rejections(self):
        self._validated_task()
        for reviewer in ("", None, 42):
            with self.assertRaises(ValueError):
                task.record_review(self.repo, "t-main", reviewer, "ship")
        for bad_verdict in ("needs-work", "", None):
            with self.assertRaises(ValueError):
                task.record_review(self.repo, "t-main", "r", bad_verdict)
        for bad_findings in ("", 42):
            with self.assertRaises(ValueError):
                task.record_review(self.repo, "t-main", "r", "ship",
                                   findings=bad_findings)
        st = state.load_state(self.repo, "t-main")
        self.assertIsNone(st["review"]["verdict"])

    def test_review_pending_records_without_changing_fix_rounds(self):
        """pending（终审进行中）只登记事实（S1 §1）：记录块五键齐备、
        findings 恒 None、round 取当前 fix_rounds；fix_rounds 不变、
        状态不停泊；落 review_recorded 事件；随后的 ship 覆盖此记录。"""
        self._validated_task()
        st = task.record_review(self.repo, "t-main", "glm-reviewer",
                                "pending")
        review = st["review"]
        self.assertEqual(review["verdict"], "pending")
        self.assertEqual(review["reviewer"], "glm-reviewer")
        self.assertEqual(review["change_id"], FIXED_CHANGE_ID)
        self.assertIsNone(review["findings"])
        self.assertEqual(review["round"], 0)
        self.assertEqual(st["fix_rounds"], 0)
        self.assertEqual(st["status"], "active")
        self.assertEqual(self.journal_names()[-1], "review_recorded")
        event = journal.tail_events(self.repo, "t-main",
                                    event="review_recorded")[0]
        self.assertEqual(event["verdict"], "pending")
        self.assertEqual(event["round"], 0)
        # 随后的 ship 再调用覆盖 pending 记录（fix_rounds 仍不变）
        st2 = task.record_review(self.repo, "t-main", "glm-reviewer",
                                 "ship")
        self.assertEqual(st2["review"]["verdict"], "ship")
        self.assertEqual(st2["fix_rounds"], 0)

    def test_review_pending_rejects_findings(self):
        """pending + findings → ValueError（发现归最终裁决）。"""
        self._validated_task()
        before = self.load_state_bytes("t-main")
        with self.assertRaises(ValueError) as cm:
            task.record_review(self.repo, "t-main", "glm-reviewer",
                               "pending", findings="some findings")
        self.assertIn("pending", str(cm.exception))
        self.assertEqual(self.load_state_bytes("t-main"), before)

    def test_review_pending_ordering_gates_still_apply(self):
        """pending 走同样的两道顺序闸：无验收记录拒绝；验收后又
        launch 新 run 拒绝。"""
        self.start()
        task.record_launch(self.repo, "t-main", "run-1")
        with self.assertRaises(ValueError):
            task.record_review(self.repo, "t-main", "glm-reviewer",
                               "pending")
        task.record_validation(self.repo, "t-main", "passed")
        task.record_launch(self.repo, "t-main", "run-2")
        with self.assertRaises(ValueError):
            task.record_review(self.repo, "t-main", "glm-reviewer",
                               "pending")

    def test_review_pending_does_not_trigger_cap_park(self):
        """修复轮上限只对 fix-first 生效：pending 不停泊、不触上限。"""
        self._validated_task()
        s1 = task.record_review(self.repo, "t-main", "glm-reviewer",
                                "fix-first", max_fix_rounds=1)
        self.assertEqual(s1["fix_rounds"], 1)
        # fix_rounds=1：下一次 fix-first 命中上限（1+1 > 1）→ 停泊
        with self.assertRaises(ValueError) as cm:
            task.record_review(self.repo, "t-main", "glm-reviewer",
                               "fix-first", max_fix_rounds=1)
        self.assertIn("fix round cap", str(cm.exception))
        self.assertEqual(
            state.load_state(self.repo, "t-main")["status"],
            "waiting_user")
        # pending 不受上限影响：回 active 后照常登记、不停泊
        task.set_status(self.repo, "t-main", "active")
        st = task.record_review(self.repo, "t-main", "glm-reviewer",
                                "pending", max_fix_rounds=1)
        self.assertEqual(st["status"], "active")
        self.assertEqual(st["review"]["verdict"], "pending")
        self.assertEqual(st["fix_rounds"], 1)

    def test_review_zero_run_rejected(self):
        """零 run 任务的终审记账被拒（S1 §2）；检查序：顺序闸在零 run
        检查之前——无验收记录时先拒顺序闸一。"""
        self.start()
        with self.assertRaises(ValueError) as cm:
            task.record_review(self.repo, "t-main", "r", "ship")
        self.assertIn("no validation record", str(cm.exception))
        # 已验收（validation 完整记录经状态事务直写）但零 run → 零 run
        # 拦截拒绝
        def _mutate(current):
            current["validation"] = {
                "status": "passed",
                "change_id": FIXED_CHANGE_ID,
                "summary": None,
                "commands": None,
                "recorded_at": "2026-01-01T00:00:00+00:00",
            }
            return current
        state.update_task_state(self.repo, "t-main", _mutate)
        with self.assertRaises(ValueError) as cm2:
            task.record_review(self.repo, "t-main", "r", "ship")
        self.assertIn("no workflow run", str(cm2.exception))
        # 拒绝后零写入、零事件
        self.assertEqual(self.journal_names(), ["task_started"])


# —— 4. arm_wake / record_wake_resumed ——

class TestArmWake(TaskCase):

    def test_arm_wake_success_shape_and_event(self):
        self.start(task_id="t-auto", resume={"mode": "auto", "max": 2})
        st = task.arm_wake(self.repo, "t-auto", "carrier-bg-1",
                           "2026-01-02T00:00:00+00:00")
        block = st["resume"]
        self.assertEqual(block["carrier_id"], "carrier-bg-1")
        self.assertEqual(block["wake_at"], "2026-01-02T00:00:00+00:00")
        self.assertIsInstance(block["armed_at"], str)
        self.assertTrue(block["armed_at"])
        self.assertEqual(block["wake_state"], "armed")
        self.assertEqual(self.journal_names("t-auto"),
                         ["task_started", "wake_armed"])
        event = journal.read_events(self.repo, "t-auto")[1]
        self.assertEqual(event["carrier_id"], "carrier-bg-1")
        self.assertEqual(event["wake_at"], "2026-01-02T00:00:00+00:00")
        self.assertEqual(event["count"], 0)

    def test_arm_wake_manual_rejected(self):
        self.start(task_id="t-manual")
        with self.assertRaises(ValueError) as cm:
            task.arm_wake(self.repo, "t-manual", "carrier-bg", "w")
        self.assertIn('resume.mode "auto"', str(cm.exception))

    def test_arm_wake_waiting_user_rejected(self):
        """waiting_user 任务拒绝武装（v3.1 q1 §2）：等用户期间不给计
        时器——错误消息指引先 `wake <task_id> --resume`；拒绝后状态与
        resume 块零写入。"""
        self.start(task_id="t-auto", resume={"mode": "auto", "max": 2})
        task.set_status(self.repo, "t-auto", "waiting_user")
        before = self.load_state_bytes("t-auto")
        with self.assertRaises(ValueError) as cm:
            task.arm_wake(self.repo, "t-auto", "carrier-bg", "w")
        message = str(cm.exception)
        self.assertIn("waiting_user", message)
        self.assertIn("--resume", message)
        self.assertEqual(self.load_state_bytes("t-auto"), before)

    def test_arm_wake_empty_id_and_wake_at_rejected(self):
        for carrier_id in ("", None, 42):
            with self.assertRaises(ValueError):
                task.arm_wake(self.repo, "t-x", carrier_id, "w")
        for wake_at in ("", None, 42):
            with self.assertRaises(ValueError):
                task.arm_wake(self.repo, "t-x", "a", wake_at)

    def test_arm_wake_missing_task(self):
        with self.assertRaises(ValueError):
            task.arm_wake(self.repo, "ghost", "a", "w")


class TestRecordWakeResumed(TaskCase):

    def test_wake_resume_counts_and_transitions(self):
        self.start(task_id="t-auto", resume={"mode": "auto", "max": 2})
        task.arm_wake(self.repo, "t-auto", "carrier-bg-1", "w")
        task.set_status(self.repo, "t-auto", "waiting_user")
        st = task.record_wake_resumed(self.repo, "t-auto")
        self.assertEqual(st["resume"]["count"], 1)
        self.assertEqual(st["resume"]["wake_state"], "fired")
        # carrier_id 保留供追溯
        self.assertEqual(st["resume"]["carrier_id"], "carrier-bg-1")
        self.assertEqual(st["status"], "active")
        names = self.journal_names("t-auto")
        self.assertEqual(names, ["task_started", "wake_armed", "waiting_user",
                                 "wake_resumed"])
        resumed_events = journal.tail_events(self.repo, "t-auto",
                                             event="wake_resumed")
        self.assertEqual(resumed_events[0]["count"], 1)
        self.assertEqual(resumed_events[0]["max"], 2)
        # 第二次唤醒（预算还剩 1）合法
        st = task.record_wake_resumed(self.repo, "t-auto")
        self.assertEqual(st["resume"]["count"], 2)
        # 预算耗尽拒绝（count=2 >= max=2）
        with self.assertRaises(ValueError) as cm:
            task.record_wake_resumed(self.repo, "t-auto")
        self.assertIn("budget", str(cm.exception))
        # 拒绝后计数不变
        st = state.load_state(self.repo, "t-auto")
        self.assertEqual(st["resume"]["count"], 2)

    def test_wake_resume_manual_rejected(self):
        self.start(task_id="t-manual")
        with self.assertRaises(ValueError):
            task.record_wake_resumed(self.repo, "t-manual")

    def test_wake_resume_terminal_freeze_and_missing(self):
        self.start(task_id="t-term")
        task.complete(self.repo, "t-term")
        with self.assertRaises(ValueError):
            task.record_wake_resumed(self.repo, "t-term")
        with self.assertRaises(ValueError):
            task.record_wake_resumed(self.repo, "ghost")


# —— 5. set_status ——

class TestSetStatus(TaskCase):

    def test_active_to_waiting_and_back(self):
        self.start()
        st = task.set_status(self.repo, "t-main", "waiting_user")
        self.assertEqual(st["status"], "waiting_user")
        st = task.set_status(self.repo, "t-main", "active")
        self.assertEqual(st["status"], "active")
        # 迁入 waiting_user 落事件、迁回 active 不落事件
        self.assertEqual(self.journal_names(),
                         ["task_started", "waiting_user"])

    def test_same_state_idempotent_no_event(self):
        self.start()
        task.set_status(self.repo, "t-main", "waiting_user")
        names_after_first = self.journal_names()
        st = task.set_status(self.repo, "t-main", "waiting_user")
        self.assertEqual(st["status"], "waiting_user")
        self.assertEqual(self.journal_names(), names_after_first)
        # active→active 同态重放亦不落事件
        st = task.set_status(self.repo, "t-main", "active")
        self.assertEqual(st["status"], "active")
        self.assertEqual(self.journal_names(), names_after_first)

    def test_terminal_vocabulary_rejected(self):
        self.start()
        for bad in ("completed", "cancelled", "failed", "waiting_quota",
                    "blocked", "", None):
            with self.assertRaises(ValueError):
                task.set_status(self.repo, "t-main", bad)

    def test_terminal_migration_rejected(self):
        self.start(task_id="t-term")
        task.complete(self.repo, "t-term")
        with self.assertRaises(ValueError):
            task.set_status(self.repo, "t-term", "active")

    def test_waiting_user_clears_armed_wake_state(self):
        # R1 §3：目标 waiting_user 时事务内清掉计时中的载体
        #（armed → none；carrier_id 保留供追溯）
        self.start(task_id="t-auto", resume={"mode": "auto", "max": 2})
        task.arm_wake(self.repo, "t-auto", "carrier-bg-1", "w")
        st = task.set_status(self.repo, "t-auto", "waiting_user")
        self.assertEqual(st["status"], "waiting_user")
        self.assertEqual(st["resume"]["wake_state"], "none")
        self.assertEqual(st["resume"]["carrier_id"], "carrier-bg-1")
        # 其它目标状态不受影响：等用户期间不武装（v3.1 q1 §2），先转
        # 回 active 再武装；此后同态转 active 不被误清
        task.set_status(self.repo, "t-auto", "active")
        task.arm_wake(self.repo, "t-auto", "carrier-bg-2", "w2")
        st = task.set_status(self.repo, "t-auto", "active")
        self.assertEqual(st["resume"]["wake_state"], "armed")


# —— 6. complete / fail / cancel ——

class TestFinish(TaskCase):

    def test_complete_transition_event_and_guard_release(self):
        self.start()
        task.record_launch(self.repo, "t-main", "run-1")
        self.assertIsNotNone(writer_guard.inspect(self.repo))
        st = task.complete(self.repo, "t-main")
        self.assertEqual(st["status"], "completed")
        self.assertEqual(self.journal_names(),
                         ["task_started", "workflow_started",
                          "task_finished"])
        event = journal.read_events(self.repo, "t-main")[2]
        self.assertEqual(event["outcome"], "completed")
        self.assertEqual(event["from"], "active")
        self.assertIsNone(writer_guard.inspect(self.repo))

    def test_fail_and_cancel_paths(self):
        self.start(task_id="t-fail")
        st = task.fail(self.repo, "t-fail")
        self.assertEqual(st["status"], "failed")
        self.start(task_id="t-cancel")
        st = task.cancel(self.repo, "t-cancel")
        self.assertEqual(st["status"], "cancelled")

    def test_finish_payload_from_waiting_user(self):
        self.start(task_id="t-wait")
        task.set_status(self.repo, "t-wait", "waiting_user")
        st = task.cancel(self.repo, "t-wait")
        self.assertEqual(st["status"], "cancelled")
        event = journal.tail_events(self.repo, "t-wait",
                                    event="task_finished")[0]
        self.assertEqual(event["outcome"], "cancelled")
        self.assertEqual(event["from"], "waiting_user")

    def test_cross_terminal_rejected(self):
        self.start(task_id="t-cross")
        task.complete(self.repo, "t-cross")
        # 跨终态迁移一律拒绝
        for finisher in (task.fail, task.cancel):
            with self.assertRaises(ValueError):
                finisher(self.repo, "t-cross")
        # 同终态重放幂等成功
        st = task.complete(self.repo, "t-cross")
        self.assertEqual(st["status"], "completed")

    def test_terminal_replay_idempotent(self):
        self.start(task_id="t-replay")
        first = task.complete(self.repo, "t-replay")
        self.assertEqual(first["status"], "completed")
        before = self.load_state_bytes("t-replay")
        second = task.complete(self.repo, "t-replay")
        self.assertEqual(second["status"], "completed")
        self.assertEqual(self.load_state_bytes("t-replay"), before)

    def test_finish_missing_task(self):
        with self.assertRaises(ValueError):
            task.complete(self.repo, "ghost")


# —— 7. load_task ——

class TestLoadTask(TaskCase):

    def test_load_task_contract(self):
        self.assertIsNone(task.load_task(self.repo, "ghost"))
        st = self.start()
        loaded = task.load_task(self.repo, "t-main")
        self.assertEqual(loaded, st)
        self.write_state_bytes(b'{"task_id": "t-corrupt", broken', "t-corrupt")
        with self.assertRaises(ValueError):
            task.load_task(self.repo, "t-corrupt")


if __name__ == "__main__":
    unittest.main()
