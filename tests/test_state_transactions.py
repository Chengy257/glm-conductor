#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""runtime.state v3.2 状态事务定向测试（状态层原语，离线并发）。

运行：
    cd <repo_root> && PYTHONUTF8=1 python3 -m unittest tests.test_state_transactions -v

覆盖：
    - 并发写者更新独立字段双方保留：确定性交错（持锁方提交 delivery、
      等锁写者锁内新鲜重读后提交 fix_rounds）+ 真实锁争用（barrier 齐
      发四个独立字段写者，全部存活互不覆盖）+ 双 update_task_state 齐
      发（文件锁强制串行 + 锁内新鲜读：恰一个 mutate 观察到对方字段）；
    - 并发预算增量不丢不重：双写者齐发对 resume.count 各 +1（max=1）
      恰一成功一拒绝（预算不变量拒绝）、count 恰 +1；六写者齐发
      （max=8）count 恰为 6；
    - 损坏 / 错位 / 残缺盘面被拒不被覆盖：JSON 撕裂 / schema 残缺 /
      目录内容任务标识错位三种盘面 × save_state / update_task_state
      （含 allow_missing=True——缺失放行不等于损坏放行）全部 ValueError
      且 state.json 逐字节不被触碰；
    - after_commit 提交后钩子：锁内运行（第二把锁忙等失败）且收到已
      提交状态（盘上已是该状态）；钩子抛错原样上抛、已提交状态保留
      、锁已释放；after_commit=None 与缺省行为不变；
    - 锁内盘上是旧账本（pre-3.2）：mutate 不被应用、写入口抛
      ValueError(TASK_NEEDS_MIGRATION)、文件字节不变；
    - 同态重放幂等：终态同态重放零重复落盘、active→active 重放、
      零变更 mutate 内容恒等。

并发用例全部离线：真实线程 + durable_io 文件锁（同进程多线程
O_CREAT|O_EXCL 争用，跨线程 owner 键互异）。仅 Python 3 标准库
（unittest + threading + tempfile），3.7 兼容语法。
"""

import json
import sys
import tempfile
import threading
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "plugins" / "glm-conductor"))

from runtime import messages, state  # noqa: E402
from runtime.durable_io import (  # noqa: E402
    LOCK_SUFFIX,
    LockBusyError,
    atomic_write_json,
    exclusive_lock,
)

COMMIT = "0f9e8d7c6b5a4f3e2d1c0b9a8f7e6d5c4b3a2f1e"
TS = "2026-12-17T00:00:00.000+00:00"
VALID_MODEL = "account:team-a/GLM-5.3-Flash"
THREAD_JOIN_TIMEOUT = 30.0
EVENT_TIMEOUT = 10.0


def valid_delivery(**overrides):
    """构造合法 delivery dict（恰四键）。"""
    delivery = {"head": COMMIT, "branch": "main", "facts": [],
                "observed_at": TS}
    delivery.update(overrides)
    return delivery


def valid_validation(**overrides):
    """构造合法 validation dict（恰七键）。"""
    validation = {
        "status": "passed",
        "delivery": valid_delivery(),
        "checks": [{"command": "python3 -m unittest tests.test_state",
                    "exit_code": 0, "note": None}],
        "evidence": "run",
        "batches": [1],
        "summary": "并发验证",
        "recorded_at": TS,
    }
    validation.update(overrides)
    return validation


class TransactionCase(unittest.TestCase):
    """每测试隔离的临时仓库根 + 状态层事务夹具。"""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.repo = self._tmp.name

    # —— 夹具助手 ——

    def make_task(self, task_id, **overrides):
        """构造合法 v3.2 state 并经 save_state 首存（状态层正门）。"""
        resume = overrides.pop("resume", None)
        repository = {"root": self.repo, "branch": "main",
                      "start_head": COMMIT, "dirty_at_start": [],
                      "worktree": None}
        policy = {
            "assure": "standard", "final_review": True,
            "max_fix_rounds": 2, "max_resumes": 3,
            "max_parallel_workers": None, "max_gate_attempts": 5,
            "max_workflow_runs": None, "allow_real_execution": True,
            "allow_downloads": False, "allow_hpc_submit": False,
            "git_commit": True, "git_push": False, "git_merge": False,
            "spec_required": False,
            "sources": {key: "default" for key in state.POLICY_KEYS},
        }
        roles = {
            "worker_model": VALID_MODEL, "scout_model": None,
            "reviewer_model": None,
            "effective": {"worker": VALID_MODEL, "scout": "unknown",
                          "reviewer": "unknown"},
            "sources": {"worker": "task", "scout": "default",
                        "reviewer": "default"},
        }
        st = state.new_task_state(task_id, "状态事务定向测试任务",
                                  repository=repository, policy=policy,
                                  roles=roles, blocks=[], resume=resume)
        st.update(overrides)
        state.save_state(self.repo, st)
        return st

    def build_valid_state(self, task_id):
        """构造一份合法 v3.2 state dict（不落盘）。"""
        repository = {"root": self.repo, "branch": "main",
                      "start_head": COMMIT, "dirty_at_start": [],
                      "worktree": None}
        policy = {
            "assure": "standard", "final_review": True,
            "max_fix_rounds": 2, "max_resumes": 3,
            "max_parallel_workers": None, "max_gate_attempts": 5,
            "max_workflow_runs": None, "allow_real_execution": True,
            "allow_downloads": False, "allow_hpc_submit": False,
            "git_commit": True, "git_push": False, "git_merge": False,
            "spec_required": False,
            "sources": {key: "default" for key in state.POLICY_KEYS},
        }
        roles = {
            "worker_model": VALID_MODEL, "scout_model": None,
            "reviewer_model": None,
            "effective": {"worker": VALID_MODEL, "scout": "unknown",
                          "reviewer": "unknown"},
            "sources": {"worker": "task", "scout": "default",
                        "reviewer": "default"},
        }
        return state.new_task_state(task_id, "状态事务定向测试任务",
                                    repository=repository,
                                    policy=policy, roles=roles)

    def state_bytes(self, task_id):
        """读取任务 state.json 当前原始字节。"""
        return state.state_path(self.repo, task_id).read_bytes()

    def write_state_bytes(self, payload, task_id):
        """绕过全部写入口直接落盘原始字节（构造损坏 / 错位盘面用）。"""
        path = state.state_path(self.repo, task_id)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(payload)
        return path

    def lock_path(self, task_id):
        """任务 state.json 的 durable_io 独占锁路径（<state.json>.lock）。"""
        return Path(str(state.state_path(self.repo, task_id)) + LOCK_SUFFIX)


# —— 1. 并发写者更新独立字段双方保留 ——

class TestConcurrentIndependentWriters(TransactionCase):

    def test_deterministic_interleave_second_writer_reads_fresh(self):
        """确定性交错：写者 B 等锁期间持锁方 A 提交独立字段 delivery——
        B 锁内新鲜重读后提交 fix_rounds，两字段并存。"""
        tid = "txn-interleave"
        self.make_task(tid)
        entered = threading.Event()
        writer_b_errors = []

        def writer_b():
            try:
                # 已到达状态事务入口（可能正在等锁）
                entered.set()
                def _mutate(current):
                    current["fix_rounds"] = 1
                    return current
                state.update_task_state(self.repo, tid, _mutate)
            except Exception as exc:  # noqa: B902
                writer_b_errors.append(exc)

        with exclusive_lock(self.lock_path(tid)):
            thread = threading.Thread(target=writer_b)
            thread.start()
            self.assertTrue(
                entered.wait(EVENT_TIMEOUT),
                "写者 B 未在时限内到达状态事务入口")
            # 持锁方 A：锁内直接原子写独立字段 delivery（落盘先于放锁，
            # B 的锁内重读必然见到）
            current = state.load_state(self.repo, tid)
            self.assertIsNotNone(current)
            current["delivery"] = valid_delivery()
            atomic_write_json(
                state.state_path(self.repo, tid), current, sort_keys=False)
        thread.join(THREAD_JOIN_TIMEOUT)
        self.assertFalse(
            thread.is_alive(),
            "写者 B 在 %.0f 秒内未结束（疑似状态锁死锁）" % THREAD_JOIN_TIMEOUT)
        self.assertEqual(writer_b_errors, [])
        final = state.load_state(self.repo, tid)
        self.assertEqual(final.get("delivery"), valid_delivery())
        self.assertEqual(final.get("fix_rounds"), 1)
        self.assertEqual(final.get("status"), "active")

    def test_real_contention_four_writers(self):
        """真实锁争用：四个写者 barrier 齐发，四个独立字段（fix_rounds /
        resume 武装 / validation / cancel）全部落盘互不覆盖。"""
        tid = "txn-barrier"
        self.make_task(tid, resume={"mode": "auto", "max": 5})
        barrier = threading.Barrier(4)
        errors = {}

        def _worker(name, fn):
            try:
                barrier.wait(EVENT_TIMEOUT)
                fn()
            except Exception as exc:
                errors[name] = exc

        def _count_rounds():
            def _mutate(current):
                current["fix_rounds"] = current["fix_rounds"] + 1
                return current
            state.update_task_state(self.repo, tid, _mutate)

        def _arm():
            def _mutate(current):
                block = current["resume"]
                block["carrier_id"] = "auto-txn-001"
                block["wake_at"] = TS
                block["armed_at"] = TS
                block["wake_state"] = "armed"
                return current
            state.update_task_state(self.repo, tid, _mutate)

        def _validate():
            def _mutate(current):
                current["validation"] = valid_validation()
                return current
            state.update_task_state(self.repo, tid, _mutate)

        def _request_cancel():
            def _mutate(current):
                current["cancel"] = {"requested_at": TS,
                                     "confirmed_at": None}
                return current
            state.update_task_state(self.repo, tid, _mutate)

        workers = {"rounds": _count_rounds, "arm": _arm,
                   "validate": _validate, "cancel": _request_cancel}
        threads = [threading.Thread(target=_worker, args=(name, fn))
                   for name, fn in sorted(workers.items())]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(THREAD_JOIN_TIMEOUT)
            self.assertFalse(
                thread.is_alive(),
                "工作线程在 %.0f 秒内未结束（疑似状态锁死锁）"
                % THREAD_JOIN_TIMEOUT)
        self.assertEqual(errors, {})
        final = state.load_state(self.repo, tid)
        self.assertEqual(final["fix_rounds"], 1)
        block = final["resume"]
        self.assertEqual(block["carrier_id"], "auto-txn-001")
        self.assertEqual(block["wake_state"], "armed")
        self.assertEqual(final["validation"], valid_validation())
        self.assertEqual(final["cancel"],
                         {"requested_at": TS, "confirmed_at": None})
        self.assertEqual(final.get("status"), "active")

    def test_paired_update_transactions_serialize_and_both_survive(self):
        """双 update_task_state 齐发：文件锁强制串行 + 锁内新鲜读——
        恰一个 mutate 观察到对方字段（两个都看不到 = 互斥破损，两个
        都看到 = 不可能），最终两字段并存。"""
        tid = "txn-pair"
        self.make_task(tid)
        barrier = threading.Barrier(2)
        observed = {}
        errors = []

        def writer(field, value, other_field):
            def _mutate(current):
                observed[field] = other_field in current
                current[field] = value
                return current
            try:
                barrier.wait(EVENT_TIMEOUT)
                state.update_task_state(self.repo, tid, _mutate)
            except Exception as exc:
                errors.append(exc)

        # 未知顶层键（v3.2 校验忽略未知键——沿用 v3.1 向前兼容口径）
        threads = [
            threading.Thread(target=writer, args=(
                "future_field_a", "a1", "future_field_b")),
            threading.Thread(target=writer, args=(
                "future_field_b", "b1", "future_field_a")),
        ]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(THREAD_JOIN_TIMEOUT)
            self.assertFalse(thread.is_alive())
        self.assertEqual(errors, [])
        self.assertEqual(
            sorted(observed.values()), [False, True],
            "事务互斥 / 锁内新鲜读破损：观察记录 %r" % (observed,))
        final = state.load_state(self.repo, tid)
        self.assertEqual(final.get("future_field_a"), "a1")
        self.assertEqual(final.get("future_field_b"), "b1")
        self.assertEqual(state.validate_state(final), [])


# —— 2. 并发预算增量不丢不重 ——

class TestConcurrentResumeBudget(TransactionCase):

    def test_double_increment_budget_exhausted_rejects_one(self):
        """双写者齐发对 resume.count 各 +1（max=1）：恰一成功一拒绝
        （预算不变量），count 恰为 1。"""
        tid = "txn-budget"
        self.make_task(tid, resume={"mode": "auto", "max": 1})
        barrier = threading.Barrier(2)
        outcomes = {}

        def _increment(name):
            def _mutate(current):
                block = current["resume"]
                block["count"] = block["count"] + 1
                return current
            try:
                barrier.wait(EVENT_TIMEOUT)
                state.update_task_state(self.repo, tid, _mutate)
                outcomes[name] = None
            except Exception as exc:
                outcomes[name] = exc

        threads = [threading.Thread(target=_increment, args=(name,))
                   for name in ("wake-1", "wake-2")]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(THREAD_JOIN_TIMEOUT)
            self.assertFalse(thread.is_alive())
        succeeded = [name for name, err in outcomes.items() if err is None]
        self.assertEqual(len(succeeded), 1,
                         "双写者应恰一成功：%r" % (outcomes,))
        for name, err in outcomes.items():
            if err is not None:
                self.assertIsInstance(err, ValueError)
                self.assertIn("budget invariant", str(err))
        final = state.load_state(self.repo, tid)
        self.assertEqual(final["resume"]["count"], 1)
        self.assertEqual(final["resume"]["max"], 1)
        self.assertEqual(final.get("status"), "active")

    def test_parallel_increment_transactions_no_lost_update(self):
        """六写者齐发对 resume.count 各 +1（max=8）：最终恰为 6——丢失
        更新（读-改-写不串行）即 < 6。"""
        tid = "txn-increment"
        self.make_task(tid, resume={"mode": "auto", "max": 8})
        workers = 6
        barrier = threading.Barrier(workers)
        errors = []

        def _increment():
            def _mutate(current):
                block = current["resume"]
                block["count"] = block["count"] + 1
                return current
            try:
                barrier.wait(EVENT_TIMEOUT)
                state.update_task_state(self.repo, tid, _mutate)
            except Exception as exc:
                errors.append(exc)

        threads = [threading.Thread(target=_increment)
                   for _ in range(workers)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(THREAD_JOIN_TIMEOUT)
            self.assertFalse(thread.is_alive())
        self.assertEqual(errors, [])
        final = state.load_state(self.repo, tid)
        self.assertEqual(final["resume"]["count"], workers)
        self.assertEqual(final["resume"]["max"], 8)
        self.assertEqual(final.get("status"), "active")


# —— 3. 损坏 / 错位 / 残缺盘面被拒不被覆盖 ——

class TestCorruptStateRejected(TransactionCase):

    def _rejected_operations(self, tid):
        """对损坏盘面的全部状态写入口（均为期望 ValueError 的操作）。"""
        valid = self.build_valid_state(tid)
        return [
            ("save_state", lambda: state.save_state(self.repo, valid)),
            ("update_task_state", lambda: state.update_task_state(
                self.repo, tid, lambda cur: cur)),
            ("update_task_state(allow_missing)",
             lambda: state.update_task_state(self.repo, tid,
                                             lambda cur: cur,
                                             allow_missing=True)),
        ]

    def _assert_all_rejected_and_intact(self, tid):
        """逐操作断言 ValueError 且 state.json 逐字节不被触碰。"""
        before = self.state_bytes(tid)
        for name, operation in self._rejected_operations(tid):
            with self.subTest(operation=name):
                with self.assertRaises(ValueError):
                    operation()
                self.assertEqual(
                    self.state_bytes(tid), before,
                    "%s 触碰了损坏盘面" % name)

    def test_torn_json_rejected_not_overwritten(self):
        """JSON 撕裂盘面：解析即 ValueError，写入方绝不以默认值顶替。"""
        tid = "txn-corrupt-torn"
        self.make_task(tid)
        self.write_state_bytes(
            b'{"task_id": "' + tid.encode("ascii")
            + b'", "schema": 3, "status": "acti', tid)
        self._assert_all_rejected_and_intact(tid)

    def test_schema_incomplete_json_rejected_not_overwritten(self):
        """v3.2 schema 残缺盘面（合法 JSON、schema==3 但缺其余必填键）：
        事务基底校验拒绝，绝不被整体态默认值覆盖（注意这不是旧账本——
        schema==3 走 STATE_TX_SCHEMA_INVALID 路径）。"""
        tid = "txn-corrupt-schema"
        self.make_task(tid)
        self.write_state_bytes(
            json.dumps({"schema": 3, "task_id": tid},
                       ensure_ascii=False).encode("utf-8"), tid)
        self._assert_all_rejected_and_intact(tid)

    def test_identity_mismatch_rejected_not_overwritten(self):
        """目录与内容任务标识错位盘面（内容是另一任务的合法 v3.2 state）：
        错位账本拒绝作为事务基底，绝不在其上写入。"""
        tid = "txn-corrupt-mismatch"
        self.make_task(tid)
        other = self.build_valid_state("txn-mismatch-other")
        self.write_state_bytes(
            json.dumps(other, ensure_ascii=False,
                       indent=2).encode("utf-8"), tid)
        self._assert_all_rejected_and_intact(tid)


# —— 4. 锁内盘上是旧账本（pre-3.2） ——

class TestLegacyLedgerInTransaction(TransactionCase):

    def _legacy_dict(self, task_id):
        """构造 v3.1 形状的完整旧账本 dict（无 schema 键）。"""
        return {
            "task_id": task_id, "goal": "旧账本", "status": "active",
            "repository": {"root": self.repo}, "blocks": [],
            "assure": "standard", "final_review": True,
            "fix_rounds": 0, "worker_model": VALID_MODEL,
            "workflow_runs": [],
            "validation": {"status": None, "change_id": None,
                           "summary": None, "commands": None,
                           "recorded_at": None},
            "review": {"reviewer": None, "verdict": None, "change_id": None,
                       "findings": None, "round": None},
            "resume": {"mode": "manual", "max": 0, "count": 0,
                       "carrier_id": None, "wake_at": None, "armed_at": None,
                       "wake_state": "none"},
        }

    def test_update_refuses_mutate_not_applied_bytes_untouched(self):
        """锁内盘上是旧账本：mutate 不被应用、写入口抛 ValueError
        (TASK_NEEDS_MIGRATION)、文件字节不变。"""
        tid = "txn-legacy"
        self.make_task(tid)
        self.write_state_bytes(
            json.dumps(self._legacy_dict(tid),
                       ensure_ascii=False).encode("utf-8"), tid)
        before = self.state_bytes(tid)
        mutate_calls = []

        def mutate(current):
            mutate_calls.append(current)
            return current

        with self.assertRaises(ValueError) as cm:
            state.update_task_state(self.repo, tid, mutate)
        self.assertIn(
            messages.TASK_NEEDS_MIGRATION % tid, str(cm.exception))
        self.assertEqual(mutate_calls, [])
        self.assertEqual(self.state_bytes(tid), before)
        with self.assertRaises(ValueError) as cm:
            state.update_task_state(self.repo, tid, mutate,
                                    allow_missing=True)
        self.assertIn(
            messages.TASK_NEEDS_MIGRATION % tid, str(cm.exception))
        self.assertEqual(self.state_bytes(tid), before)

    def test_save_state_refuses_legacy_on_disk(self):
        """save_state 对盘上旧账本同样拒绝（写合法 v3.2 state 也不行），
        字节不变。"""
        tid = "txn-legacy-save"
        self.make_task(tid)
        self.write_state_bytes(
            json.dumps(self._legacy_dict(tid),
                       ensure_ascii=False).encode("utf-8"), tid)
        before = self.state_bytes(tid)
        with self.assertRaises(ValueError) as cm:
            state.save_state(self.repo, self.build_valid_state(tid))
        self.assertIn(
            messages.TASK_NEEDS_MIGRATION % tid, str(cm.exception))
        self.assertEqual(self.state_bytes(tid), before)


# —— 5. after_commit 提交后钩子 ——

class TestAfterCommitHook(TransactionCase):

    def test_hook_runs_under_lock_on_committed_state(self):
        """after_commit 在锁内运行且收到已提交状态：钩子里重读盘上
        state 已是 mutate 之后的形态；第二把 <state.json>.lock（极短
        忙等）在钩子里取到即锁已不在手上——必须 LockBusyError；调用
        返回后同一把锁可正常取得（锁已释放）。"""
        tid = "txn-hook"
        self.make_task(tid)
        seen = {}

        def _mutate(current):
            current["fix_rounds"] = 2
            return current

        def hook(new_state):
            seen["state"] = new_state
            seen["fix_rounds"] = new_state.get("fix_rounds")
            seen["disk"] = state.load_state(self.repo, tid).get(
                "fix_rounds")
            try:
                with exclusive_lock(self.lock_path(tid),
                                    timeout_seconds=0.05):
                    seen["lock_free"] = True
            except LockBusyError as exc:
                seen["lock_busy"] = str(exc)

        result = state.update_task_state(self.repo, tid, _mutate,
                                         after_commit=hook)
        self.assertIs(seen["state"], result)
        self.assertEqual(seen["fix_rounds"], 2)
        # 钩子运行时盘上已是已提交状态
        self.assertEqual(seen["disk"], 2)
        # 钩子运行时状态锁仍被持有（第二把锁忙等失败）
        self.assertIn("lock_busy", seen)
        self.assertNotIn("lock_free", seen)
        # 调用返回后锁已释放（同一把锁可正常取得）
        with exclusive_lock(self.lock_path(tid), timeout_seconds=0.05):
            pass

    def test_hook_exception_propagates_state_committed_lock_released(self):
        """钩子抛错：异常原样上抛；已提交状态保留在盘上；锁已释放
        （随后的 update_task_state 成功）。"""
        tid = "txn-hook-error"
        self.make_task(tid)

        def _mutate(current):
            current["fix_rounds"] = 3
            return current

        def hook(_new_state):
            raise RuntimeError("hook exploded")

        with self.assertRaises(RuntimeError):
            state.update_task_state(self.repo, tid, _mutate,
                                    after_commit=hook)
        final = state.load_state(self.repo, tid)
        self.assertEqual(final["fix_rounds"], 3)
        # 锁已释放：随后的状态事务成功
        state.update_task_state(self.repo, tid, lambda cur: cur)
        self.assertEqual(
            state.load_state(self.repo, tid)["fix_rounds"], 3)

    def test_after_commit_none_and_omitted_unchanged(self):
        """after_commit=None 与缺省：行为与旧版完全一致（提交成功、
        返回新状态、无钩子调用）。"""
        tid = "txn-hook-none"
        self.make_task(tid)
        calls = []

        def hook(_new_state):
            calls.append(1)

        result = state.update_task_state(self.repo, tid,
                                         lambda cur: cur)
        self.assertEqual(result["task_id"], tid)
        result = state.update_task_state(self.repo, tid, lambda cur: cur,
                                         after_commit=None)
        self.assertEqual(result["task_id"], tid)
        self.assertEqual(calls, [])


# —— 6. 同态重放幂等 ——

class TestSameStateReplay(TransactionCase):

    def test_terminal_replay_no_rewrite(self):
        """completed 同终态重放（save_state 两次）：第二次同终态重放成功、
        零重复落盘（state.json 逐字节恒等）。"""
        tid = "txn-replay-terminal"
        self.make_task(tid)

        def _complete(current):
            current["status"] = "completed"
            return current
        state.update_task_state(self.repo, tid, _complete)
        after_first = self.state_bytes(tid)
        state.update_task_state(self.repo, tid, _complete)
        self.assertEqual(
            self.state_bytes(tid), after_first,
            "同终态重放不得重复落盘")
        self.assertEqual(
            state.load_state(self.repo, tid)["status"], "completed")

    def test_active_transition_and_save_replay(self):
        """active→active 迁移重放与 save_state 同态整放行：全部成功、
        状态不变。"""
        tid = "txn-replay-transition"
        self.make_task(tid)
        result = state.update_task_state(
            self.repo, tid, lambda cur: dict(cur, status="active"))
        self.assertEqual(result["status"], "active")
        replayed = state.load_state(self.repo, tid)
        state.save_state(self.repo, replayed)
        final = state.load_state(self.repo, tid)
        self.assertEqual(final["status"], "active")
        self.assertEqual(final["task_id"], tid)

    def test_zero_change_mutate_replay(self):
        """update_task_state 零变更 mutate：提交成功且内容逐字节恒等。"""
        tid = "txn-replay-mutate"
        self.make_task(tid)
        before = self.state_bytes(tid)
        result = state.update_task_state(self.repo, tid, lambda cur: cur)
        self.assertEqual(result["task_id"], tid)
        self.assertEqual(
            self.state_bytes(tid), before,
            "零变更 mutate 的重放不得改变盘面内容")


if __name__ == "__main__":
    unittest.main()
