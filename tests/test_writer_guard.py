#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""runtime.writer_guard 单元测试（v3.2 仓库写者守卫）。

运行：
    cd <repo_root> && PYTHONUTF8=1 python3 -m unittest tests.test_writer_guard -v

覆盖：
    - FirstAcquireTest        首次 acquire（ok/conflict 形态 + 记录恰
                              三键 + repo_identity 记规范根）
    - ConflictReportTest      异 task 二次 acquire 报冲突（恰两键视图），
                              记录零改动
    - SameTaskIdempotentTest  同 task 重入幂等；created_at 不变
    - OwnerReleaseTest        owner 释放成功且幂等；释放后异 task 可获取
    - NonOwnerReleaseTest     非 owner 释放被拒且报当前持有者，零改动
    - InspectStatesTest       inspect 空态 None / 占用态恰三键 / 释放后
                              None / 返回副本
    - AtEntryPointsTest       已规范根入口 acquire_at / release_at 与
                              acquire / release 同结果同记录；held_by
                              空态 / 他人持有 / 自己持有 / 释放后 /
                              损坏记录全 False；三个 *_at 在
                              subprocess.run 被换成必炸桩后照常工作
                              （绝不跑子进程）
    - ResidualRecordTest      崩溃残留（陈旧 / 不可解析 created_at、
                              字段残缺）仍冲突，绝不自动过期
    - LegacyRecordTest        旧版四键记录（带多余 workflow_run_id 键）
                              照样可读、可冲突、可释放，无需迁移代码
    - CorruptRecordTest       记录损坏 → fail-open 视同无预约；acquire /
                              release / inspect 三入口对损坏记录均瞬时返回
                              （各 < 0.05 s——读侧对非 JSON 内容立即
                              default，不再按读重试对休眠）
    - ReadIoErrorFailClosedTest M7 fail-closed：读侧持续 PermissionError
                              下 acquire / release 上抛且记录零改动；
                              inspect 保持 fail-open 返回 None
    - CanonicalRootTest       规范根别名共用一条预约：子目录 / 大小写
                              变体（仅 Windows）/ 链接路径（无法创建时
                              skipTest）
    - ConcurrencyTest         并发 acquire 互斥（线程，独占锁下恰一方
                              持有）
    - ProcessRaceTest         真实进程竞争：subprocess.Popen 同时起两个
                              python 进程各以不同 task_id 调 acquire，
                              三轮，每轮恰一个 ok

全部离线：文件操作均在 tempfile.TemporaryDirectory 内（绝不触碰仓库内
.glm-conductor/ 真实账本）；OS / 文件原语零 mock——并发用真实线程与
真实子进程；时间仅以字符串写入残留记录（守卫判定本就不读时间）。
"""

import builtins
import json
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "plugins" / "glm-conductor"))
from runtime import durable_io, writer_guard


def iso_seconds_ago(seconds):
    """距此刻 seconds 秒前的 ISO8601 UTC Z 串（构造陈旧残留记录用）。"""
    moment = datetime.now(timezone.utc) - timedelta(seconds=seconds)
    return moment.isoformat(timespec="milliseconds").replace("+00:00", "Z")


def parse_iso_utc(value):
    """ISO8601 Z 串 → aware datetime（3.7 fromisoformat 不认 Z 后缀）。"""
    probe = value[:-1] + "+00:00" if value.endswith(("Z", "z")) else value
    moment = datetime.fromisoformat(probe)
    assert moment.tzinfo is not None
    return moment


def read_raw(path):
    """读记录文件原始字节（零改动断言 / 归零形态断言用）。"""
    with open(path, "rb") as handle:
        return handle.read()


def run_git(repo, *args):
    """在 fixture 仓库里执行 git 子命令（测试装置专用，失败即断言错误）。"""
    proc = subprocess.run(
        ["git"] + list(args), cwd=str(repo),
        stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    if proc.returncode != 0:
        raise AssertionError(
            "git fixture %s failed (returncode=%d): %s"
            % (" ".join(args), proc.returncode,
               proc.stderr.decode("utf-8", errors="replace")))
    return proc.stdout.decode("utf-8", errors="replace")


class WriterGuardFixture(unittest.TestCase):
    """公共夹具：临时目录即仓库根，全程不触碰真实工作区。"""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._force_cleanup)
        self.repo_root = self._tmp.name
        self.record_path = writer_guard.record_path(self.repo_root)
        self.identity = writer_guard.canonical_root(self.repo_root)

    def _force_cleanup(self):
        """解除 git 只读对象后清理临时目录（Windows 只读位会导致
        TemporaryDirectory.cleanup() PermissionError）。"""
        git_dir = os.path.join(self._tmp.name, ".git")
        if os.path.isdir(git_dir):
            for dirpath, _dirnames, filenames in os.walk(git_dir):
                for name in filenames:
                    try:
                        os.chmod(os.path.join(dirpath, name), stat.S_IWRITE)
                    except OSError:
                        pass
        self._tmp.cleanup()

    def write_residue(self, residue):
        """手工写残留记录文件（模拟持有者进程崩溃后遗留的预约）。"""
        durable_io.atomic_write_json(self.record_path, residue)


class FirstAcquireTest(WriterGuardFixture):
    """首次 acquire 成功：结果形态与持久记录恰三键。"""

    def test_first_acquire_ok(self):
        result = writer_guard.acquire(self.repo_root, "task-a")
        self.assertEqual(result, {"ok": True, "conflict": None})

    def test_first_acquire_record_three_fields(self):
        writer_guard.acquire(self.repo_root, "task-a")
        with open(self.record_path, "r", encoding="utf-8") as handle:
            record = json.load(handle)
        self.assertEqual(
            sorted(record.keys()), sorted(writer_guard.RECORD_FIELDS))
        self.assertEqual(record["repo_identity"], self.identity)
        self.assertEqual(record["task_id"], "task-a")
        # created_at 是 ISO8601 UTC Z 串且指向现在（纯诊断，不做任何判定）
        self.assertTrue(record["created_at"].endswith("Z"))
        self.assertLess(
            abs((datetime.now(timezone.utc)
                 - parse_iso_utc(record["created_at"])).total_seconds()), 60)


class ConflictReportTest(WriterGuardFixture):
    """异 task 二次 acquire：报恰两键冲突视图且记录零改动。"""

    def test_conflict_reports_holder(self):
        writer_guard.acquire(self.repo_root, "task-a")
        created_at = writer_guard.inspect(self.repo_root)["created_at"]
        result = writer_guard.acquire(self.repo_root, "task-b")
        self.assertFalse(result["ok"])
        self.assertEqual(
            result["conflict"],
            {"task_id": "task-a", "created_at": created_at})
        self.assertEqual(
            sorted(result["conflict"].keys()),
            sorted(writer_guard.CONFLICT_FIELDS))

    def test_conflict_zero_write(self):
        writer_guard.acquire(self.repo_root, "task-a")
        before = read_raw(self.record_path)
        writer_guard.acquire(self.repo_root, "task-b")
        self.assertEqual(read_raw(self.record_path), before)
        self.assertEqual(
            writer_guard.inspect(self.repo_root)["task_id"], "task-a")


class SameTaskIdempotentTest(WriterGuardFixture):
    """同 task 重复 acquire：幂等成功；created_at 保持首次时刻。"""

    def test_same_task_reacquire_ok(self):
        writer_guard.acquire(self.repo_root, "task-a")
        result = writer_guard.acquire(self.repo_root, "task-a")
        self.assertEqual(result, {"ok": True, "conflict": None})
        record = writer_guard.inspect(self.repo_root)
        self.assertEqual(record["task_id"], "task-a")

    def test_same_task_created_at_unchanged(self):
        writer_guard.acquire(self.repo_root, "task-a")
        created_at = writer_guard.inspect(self.repo_root)["created_at"]
        writer_guard.acquire(self.repo_root, "task-a")
        record = writer_guard.inspect(self.repo_root)
        self.assertEqual(record["created_at"], created_at)


class OwnerReleaseTest(WriterGuardFixture):
    """owner 释放：成功、幂等、释放后可被异 task 获取。"""

    def test_owner_release_ok(self):
        writer_guard.acquire(self.repo_root, "task-a")
        result = writer_guard.release(self.repo_root, "task-a")
        self.assertEqual(
            result, {"ok": True, "released": True, "conflict": None})
        self.assertIsNone(writer_guard.inspect(self.repo_root))

    def test_owner_release_idempotent(self):
        writer_guard.acquire(self.repo_root, "task-a")
        self.assertEqual(
            writer_guard.release(self.repo_root, "task-a"),
            {"ok": True, "released": True, "conflict": None})
        self.assertEqual(
            writer_guard.release(self.repo_root, "task-a"),
            {"ok": True, "released": False, "conflict": None})
        self.assertIsNone(writer_guard.inspect(self.repo_root))

    def test_other_task_can_acquire_after_release(self):
        writer_guard.acquire(self.repo_root, "task-a")
        writer_guard.release(self.repo_root, "task-a")
        self.assertEqual(
            writer_guard.acquire(self.repo_root, "task-b"),
            {"ok": True, "conflict": None})


class NonOwnerReleaseTest(WriterGuardFixture):
    """非 owner 释放：拒绝、报当前持有者、记录零改动。"""

    def test_non_owner_release_refused(self):
        writer_guard.acquire(self.repo_root, "task-a")
        created_at = writer_guard.inspect(self.repo_root)["created_at"]
        result = writer_guard.release(self.repo_root, "task-b")
        self.assertEqual(
            result,
            {"ok": False, "released": False,
             "conflict": {"task_id": "task-a", "created_at": created_at}})

    def test_non_owner_release_zero_write(self):
        writer_guard.acquire(self.repo_root, "task-a")
        before = read_raw(self.record_path)
        writer_guard.release(self.repo_root, "task-b")
        self.assertEqual(read_raw(self.record_path), before)
        self.assertEqual(
            writer_guard.inspect(self.repo_root)["task_id"], "task-a")


class InspectStatesTest(WriterGuardFixture):
    """inspect 两态：空 None / 占用恰三键；释放后回到 None。"""

    def test_inspect_empty(self):
        self.assertIsNone(writer_guard.inspect(self.repo_root))

    def test_inspect_occupied(self):
        writer_guard.acquire(self.repo_root, "task-a")
        snapshot = writer_guard.inspect(self.repo_root)
        self.assertEqual(
            sorted(snapshot.keys()), sorted(writer_guard.RECORD_FIELDS))
        self.assertEqual(snapshot["repo_identity"], self.identity)
        self.assertEqual(snapshot["task_id"], "task-a")
        self.assertTrue(snapshot["created_at"].endswith("Z"))

    def test_inspect_after_release(self):
        writer_guard.acquire(self.repo_root, "task-a")
        writer_guard.release(self.repo_root, "task-a")
        self.assertIsNone(writer_guard.inspect(self.repo_root))

    def test_inspect_returns_detached_copy(self):
        writer_guard.acquire(self.repo_root, "task-a")
        snapshot = writer_guard.inspect(self.repo_root)
        snapshot["task_id"] = "tampered"
        self.assertEqual(
            writer_guard.inspect(self.repo_root)["task_id"], "task-a")


class AtEntryPointsTest(WriterGuardFixture):
    """已规范根入口：acquire_at / release_at / held_by 与 acquire /
    release 同结果同记录；held_by 判归属；三个 *_at 绝不跑子进程。"""

    def test_at_entries_same_results_and_records_as_plain(self):
        """acquire_at / release_at 的结果与持久记录和 acquire /
        release 完全同形；两个公共入口可互操作（一边 acquire 一边
        release_at）。"""
        # 空态：acquire_at 成功，记录恰三键、repo_identity 记规范根
        self.assertEqual(
            writer_guard.acquire_at(self.identity, "task-a"),
            {"ok": True, "conflict": None})
        record = writer_guard.inspect(self.repo_root)
        self.assertEqual(
            sorted(record.keys()), sorted(writer_guard.RECORD_FIELDS))
        self.assertEqual(record["repo_identity"], self.identity)
        self.assertEqual(record["task_id"], "task-a")
        self.assertTrue(record["created_at"].endswith("Z"))
        # 同 task 重入幂等成功（created_at 保持首次时刻，与 acquire 同语义）
        created_at = record["created_at"]
        self.assertEqual(
            writer_guard.acquire_at(self.identity, "task-a"),
            {"ok": True, "conflict": None})
        self.assertEqual(
            writer_guard.inspect(self.repo_root)["created_at"], created_at)
        # 异 task acquire_at 冲突视图与 acquire 同形（恰两键）
        self.assertEqual(
            writer_guard.acquire_at(self.identity, "task-b"),
            {"ok": False,
             "conflict": {"task_id": "task-a", "created_at": created_at}})
        # 异 task release_at 拒绝，视图与 release 同形；记录零改动
        before = read_raw(self.record_path)
        self.assertEqual(
            writer_guard.release_at(self.identity, "task-b"),
            {"ok": False, "released": False,
             "conflict": {"task_id": "task-a", "created_at": created_at}})
        self.assertEqual(read_raw(self.record_path), before)
        # owner release_at 释放；释放后（无预约）release_at 幂等 ok 且
        # released=False；acquire（公共入口）再取得——互操作
        self.assertEqual(
            writer_guard.release_at(self.identity, "task-a"),
            {"ok": True, "released": True, "conflict": None})
        self.assertEqual(
            writer_guard.release_at(self.identity, "task-a"),
            {"ok": True, "released": False, "conflict": None})
        self.assertIsNone(writer_guard.inspect(self.repo_root))
        self.assertEqual(
            writer_guard.acquire(self.repo_root, "task-c"),
            {"ok": True, "conflict": None})

    def test_held_by_states(self):
        """held_by 只读判归属：空态 False；他人持有 False；自己持有
        True；release_at 后 False；损坏记录（不可解析）→ 无预约 →
        False（与 inspect 同 fail-open 口径）。"""
        identity = self.identity
        self.assertFalse(writer_guard.held_by(identity, "task-a"))
        writer_guard.acquire_at(identity, "task-a")
        self.assertFalse(writer_guard.held_by(identity, "task-b"))
        self.assertTrue(writer_guard.held_by(identity, "task-a"))
        writer_guard.release_at(identity, "task-a")
        self.assertFalse(writer_guard.held_by(identity, "task-a"))
        # 损坏记录 → 无预约 → False
        os.makedirs(os.path.dirname(self.record_path), exist_ok=True)
        Path(self.record_path).write_bytes(b"this is not json")
        self.assertFalse(writer_guard.held_by(identity, "task-a"))

    def test_at_entries_never_spawn_subprocess(self):
        """subprocess.run 被换成必炸桩后三个 *_at 照常工作——*_at 入
        口绝不跑子进程（规范根在打补丁前先解析好，这一步内部会跑
        git）。"""
        identity = writer_guard.canonical_root(self.repo_root)
        with mock.patch("subprocess.run",
                        side_effect=AssertionError(
                            "*_at entries must not spawn a subprocess")):
            self.assertEqual(
                writer_guard.acquire_at(identity, "task-a"),
                {"ok": True, "conflict": None})
            self.assertTrue(writer_guard.held_by(identity, "task-a"))
            self.assertFalse(writer_guard.held_by(identity, "task-b"))
            self.assertEqual(
                writer_guard.release_at(identity, "task-a"),
                {"ok": True, "released": True, "conflict": None})
            self.assertFalse(writer_guard.held_by(identity, "task-a"))
        # 补丁外 inspect 确认记录归零
        self.assertIsNone(writer_guard.inspect(self.repo_root))


class ResidualRecordTest(WriterGuardFixture):
    """模拟崩溃残留：手工写记录文件后再 acquire 仍冲突、绝不自动过期。"""

    def test_stale_residue_still_conflicts(self):
        # 10 天前的残留：任何按时间过期的设计都会放行——规格红线锚定点
        stale_created_at = iso_seconds_ago(10 * 86400)
        self.write_residue({
            "repo_identity": self.identity,
            "task_id": "task-dead",
            "created_at": stale_created_at,
        })
        result = writer_guard.acquire(self.repo_root, "task-new")
        self.assertEqual(
            result,
            {"ok": False,
             "conflict": {"task_id": "task-dead",
                          "created_at": stale_created_at}})
        self.assertEqual(
            writer_guard.inspect(self.repo_root)["task_id"], "task-dead")

    def test_unparseable_created_at_still_conflicts(self):
        # created_at 不可解析也绝不放过：守卫判定根本不读时间
        self.write_residue({
            "repo_identity": self.identity,
            "task_id": "task-dead",
            "created_at": "not-a-timestamp",
        })
        result = writer_guard.acquire(self.repo_root, "task-new")
        self.assertEqual(
            result["conflict"]["created_at"], "not-a-timestamp")
        self.assertFalse(result["ok"])

    def test_minimal_residue_still_conflicts(self):
        # 字段残缺的手写残留（仅 task_id）：照常冲突，缺失字段以 None 补位
        self.write_residue({"task_id": "task-x"})
        result = writer_guard.acquire(self.repo_root, "task-new")
        self.assertEqual(
            result,
            {"ok": False,
             "conflict": {"task_id": "task-x", "created_at": None}})

    def test_residue_release_paths(self):
        # 非 owner 释放被拒；显式释放只属于持有者 task 本身
        self.write_residue({
            "repo_identity": self.identity, "task_id": "task-dead",
            "created_at": "not-a-timestamp"})
        refused = writer_guard.release(self.repo_root, "task-new")
        self.assertFalse(refused["ok"])
        self.assertEqual(refused["conflict"]["task_id"], "task-dead")
        self.assertEqual(
            writer_guard.release(self.repo_root, "task-dead"),
            {"ok": True, "released": True, "conflict": None})
        self.assertIsNone(writer_guard.inspect(self.repo_root))


class LegacyRecordTest(WriterGuardFixture):
    """旧版四键记录（带多余 workflow_run_id 键）照样可读、可冲突、可
    释放——读侧只要求非空 task_id，其余键忽略，无需迁移代码。"""

    def test_legacy_record_still_conflicts_and_inspects(self):
        self.write_residue({
            "repo_identity": self.identity,
            "task_id": "task-old",
            "workflow_run_id": "run-old",
            "created_at": iso_seconds_ago(3600),
        })
        result = writer_guard.acquire(self.repo_root, "task-new")
        self.assertFalse(result["ok"])
        self.assertEqual(result["conflict"]["task_id"], "task-old")
        snapshot = writer_guard.inspect(self.repo_root)
        # inspect 视图恒恰三键（多余键不进视图）
        self.assertEqual(sorted(snapshot.keys()),
                         sorted(writer_guard.RECORD_FIELDS))
        self.assertEqual(snapshot["task_id"], "task-old")
        # 持有者自己可正常释放
        self.assertEqual(
            writer_guard.release(self.repo_root, "task-old"),
            {"ok": True, "released": True, "conflict": None})
        self.assertIsNone(writer_guard.inspect(self.repo_root))

    def test_legacy_holder_reacquire_normalizes_record(self):
        # 旧版持有者重入 acquire：新写入归一为恰三键
        self.write_residue({
            "repo_identity": self.identity, "task_id": "task-old",
            "workflow_run_id": "run-old",
            "created_at": iso_seconds_ago(3600)})
        created_at = writer_guard.inspect(self.repo_root)["created_at"]
        self.assertEqual(
            writer_guard.acquire(self.repo_root, "task-old"),
            {"ok": True, "conflict": None})
        with open(self.record_path, "r", encoding="utf-8") as handle:
            record = json.load(handle)
        self.assertEqual(sorted(record.keys()),
                         sorted(writer_guard.RECORD_FIELDS))
        self.assertEqual(record["created_at"], created_at)


class CorruptRecordTest(WriterGuardFixture):
    """记录损坏：fail-open 视同无预约（不可读容错，非按时间过期）。"""

    def test_corrupt_record_treated_as_absent(self):
        os.makedirs(os.path.dirname(self.record_path), exist_ok=True)
        Path(self.record_path).write_bytes(b"this is not json")
        self.assertIsNone(writer_guard.inspect(self.repo_root))
        result = writer_guard.acquire(self.repo_root, "task-c")
        self.assertEqual(result, {"ok": True, "conflict": None})
        self.assertEqual(
            writer_guard.inspect(self.repo_root)["task_id"], "task-c")

    def test_corrupt_record_paths_finish_fast(self):
        """损坏记录三入口全部快速返回：读侧对非 JSON 内容立即 default，
        不再按读重试对休眠——acquire / release / inspect 各自真实耗时
        < 0.05 秒（宽裕界；这三个入口没有 sleep 注入可用）。每次调用前
        重新植入损坏内容，保证三入口各自读到的都是损坏记录。"""
        os.makedirs(os.path.dirname(self.record_path), exist_ok=True)

        def plant_corrupt():
            Path(self.record_path).write_bytes(b"this is not json")

        plant_corrupt()
        started = time.monotonic()
        self.assertIsNone(writer_guard.inspect(self.repo_root))
        inspect_elapsed = time.monotonic() - started

        plant_corrupt()
        started = time.monotonic()
        release_result = writer_guard.release(self.repo_root, "task-c")
        release_elapsed = time.monotonic() - started

        plant_corrupt()
        started = time.monotonic()
        acquire_result = writer_guard.acquire(self.repo_root, "task-c")
        acquire_elapsed = time.monotonic() - started

        self.assertEqual(release_result,
                         {"ok": True, "released": False, "conflict": None})
        self.assertEqual(acquire_result, {"ok": True, "conflict": None})
        self.assertEqual(
            writer_guard.inspect(self.repo_root)["task_id"], "task-c")
        for label, elapsed in (("inspect", inspect_elapsed),
                               ("release", release_elapsed),
                               ("acquire", acquire_elapsed)):
            self.assertLess(elapsed, 0.05,
                            "%s on a corrupt record took %.3f s"
                            % (label, elapsed))


# —— M7：预约 RMW 读侧 fail-closed（持续 I/O 错误上抛、记录零改动） ——

class ReadIoErrorFailClosedTest(WriterGuardFixture):
    """预约记录读侧 fail-closed（M7）：读侧持续 PermissionError 下
    acquire / release 上抛且记录字节原样；inspect 保持 fail-open。"""

    def deny_open(self):
        """builtins.open 替身工厂：仅对预约记录路径抛 PermissionError
        （锁路径 <记录>.lock 与其余 I/O 一律透传真实 open）。"""
        real_open = builtins.open
        denied = os.path.abspath(self.record_path)

        def denying_open(path, *args, **kwargs):
            if os.path.abspath(os.fspath(path)) == denied:
                raise PermissionError("[injected] transient read deny")
            return real_open(path, *args, **kwargs)

        return denying_open

    def test_acquire_fail_closed_on_persistent_read_io_error(self):
        """有效预约在盘 + 读侧持续 PermissionError：acquire（异 task）
        上抛该 PermissionError、记录字节原样——绝不把「读不到」当
        「无预约」覆盖他人落盘预约。"""
        writer_guard.acquire(self.repo_root, "task-a")
        before = read_raw(self.record_path)
        with mock.patch("builtins.open", side_effect=self.deny_open()):
            with self.assertRaises(PermissionError):
                writer_guard.acquire(self.repo_root, "task-b")
        self.assertEqual(read_raw(self.record_path), before)
        self.assertEqual(
            writer_guard.inspect(self.repo_root)["task_id"], "task-a")

    def test_release_fail_closed_on_persistent_read_io_error(self):
        """release 同口径：持续 PermissionError 上抛、记录字节原样。"""
        writer_guard.acquire(self.repo_root, "task-a")
        before = read_raw(self.record_path)
        with mock.patch("builtins.open", side_effect=self.deny_open()):
            with self.assertRaises(PermissionError):
                writer_guard.release(self.repo_root, "task-a")
        self.assertEqual(read_raw(self.record_path), before)
        self.assertEqual(
            writer_guard.inspect(self.repo_root)["task_id"], "task-a")

    def test_inspect_stays_fail_open(self):
        """inspect 保持 fail-open：同一补丁下返回 None（不可读容错口径
        不变）。"""
        writer_guard.acquire(self.repo_root, "task-a")
        with mock.patch("builtins.open", side_effect=self.deny_open()):
            self.assertIsNone(writer_guard.inspect(self.repo_root))


@unittest.skipUnless(shutil.which("git"), "no git executable; skip")
class CanonicalRootTest(unittest.TestCase):
    """规范根别名共用一条预约：子目录 / 大小写变体（仅 Windows）/ 链
    接路径（无法创建时 skipTest）。"""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._force_cleanup)
        self.repo = self._tmp.name
        run_git(self.repo, "init")
        for key, value in (("user.email", "guard@example.com"),
                           ("user.name", "Guard"),
                           ("core.autocrlf", "false")):
            run_git(self.repo, "config", key, value)
        Path(self.repo, "base.txt").write_bytes(b"base\n")
        run_git(self.repo, "add", ".")
        run_git(self.repo, "commit", "-m", "init")

    def _force_cleanup(self):
        git_dir = os.path.join(self._tmp.name, ".git")
        if os.path.isdir(git_dir):
            for dirpath, _dirnames, filenames in os.walk(git_dir):
                for name in filenames:
                    try:
                        os.chmod(os.path.join(dirpath, name), stat.S_IWRITE)
                    except OSError:
                        pass
        self._tmp.cleanup()

    def test_canonical_root_of_toplevel_is_itself(self):
        canonical = writer_guard.canonical_root(self.repo)
        self.assertEqual(os.path.realpath(canonical), canonical)
        self.assertTrue(os.path.samefile(canonical, self.repo))

    def test_subdirectory_alias_shares_one_reservation(self):
        subdir = os.path.join(self.repo, "src", "deep")
        os.makedirs(subdir, exist_ok=True)
        self.assertEqual(writer_guard.canonical_root(subdir),
                         writer_guard.canonical_root(self.repo))
        # 经子目录别名取的预约，落盘在顶层规范根的记录文件里
        self.assertEqual(
            writer_guard.acquire(subdir, "task-a"),
            {"ok": True, "conflict": None})
        holder = writer_guard.inspect(self.repo)
        self.assertEqual(holder["task_id"], "task-a")
        # 顶层别名视角同样冲突、同样可释放
        self.assertFalse(writer_guard.acquire(self.repo, "task-b")["ok"])
        self.assertEqual(
            writer_guard.release(self.repo, "task-a"),
            {"ok": True, "released": True, "conflict": None})
        self.assertIsNone(writer_guard.inspect(subdir))

    @unittest.skipUnless(os.name == "nt",
                         "case-insensitive filesystems only (Windows)")
    def test_case_variant_alias_shares_one_reservation(self):
        variant = os.path.join(os.path.dirname(self.repo),
                               os.path.basename(self.repo).swapcase())
        self.assertTrue(os.path.isdir(variant))
        self.assertEqual(writer_guard.canonical_root(variant),
                         writer_guard.canonical_root(self.repo))
        self.assertEqual(
            writer_guard.acquire(variant, "task-a"),
            {"ok": True, "conflict": None})
        self.assertFalse(writer_guard.acquire(self.repo, "task-b")["ok"])
        self.assertEqual(
            writer_guard.release(self.repo, "task-a"),
            {"ok": True, "released": True, "conflict": None})

    def test_linked_path_alias_shares_one_reservation(self):
        link = self.repo + "-link"
        try:
            os.symlink(self.repo, link, target_is_directory=True)
        except (OSError, NotImplementedError):
            self.skipTest("cannot create a directory symlink on this fs")
        self.addCleanup(self._unlink_quiet, link)
        self.assertEqual(writer_guard.canonical_root(link),
                         writer_guard.canonical_root(self.repo))
        self.assertEqual(
            writer_guard.acquire(link, "task-a"),
            {"ok": True, "conflict": None})
        self.assertFalse(writer_guard.acquire(self.repo, "task-b")["ok"])
        self.assertEqual(
            writer_guard.release(self.repo, "task-a"),
            {"ok": True, "released": True, "conflict": None})

    @staticmethod
    def _unlink_quiet(path):
        try:
            os.unlink(path)
        except OSError:
            pass


class ConcurrencyTest(WriterGuardFixture):
    """并发 acquire 互斥：独占锁保护下恰一方持有（线程级不变式）。"""

    def test_concurrent_acquire_mutual_exclusion(self):
        rounds = 8
        tasks = ("task-a", "task-b")
        ok_counts = {task: 0 for task in tasks}
        errors = []
        # 每轮一道同步栅栏：两线程锁步推进，「每轮至少一方成功」的记账
        # 才有定义——自由竞跑时一方可在对方持有期内连烧多轮冲突，记账
        # 会低于轮数（测试自身的竞态，不是守卫不变式被破坏）。
        barriers = [threading.Barrier(len(tasks)) for _ in range(rounds)]

        def worker(task):
            for round_index in range(rounds):
                barriers[round_index].wait()
                try:
                    result = writer_guard.acquire(self.repo_root, task)
                    if result["ok"]:
                        # 持有窗口内 inspect 只能看见自己（另一方必然冲突）
                        holder = writer_guard.inspect(self.repo_root)
                        if holder["task_id"] != task:
                            errors.append(
                                "%s saw %r while holding" % (task, holder))
                        ok_counts[task] += 1
                        writer_guard.release(self.repo_root, task)
                except Exception as exc:  # pragma: no cover - 失败上报用
                    errors.append("%s raised: %r" % (task, exc))

        threads = [
            threading.Thread(target=worker, args=(task,)) for task in tasks]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        self.assertEqual(errors, [])
        # 每轮至少一方成功（记录非空时恰一方成功；归零窗口可双双成功）
        self.assertGreaterEqual(
            ok_counts["task-a"] + ok_counts["task-b"], rounds)
        self.assertIsNone(writer_guard.inspect(self.repo_root))


class ProcessRaceTest(unittest.TestCase):
    """真实进程竞争：subprocess.Popen 同时起两个 python 进程各以不同
    task_id 调 writer_guard.acquire，三轮，每轮恰一个 ok。"""

    CHILD_CODE = (
        "import json, sys\n"
        "sys.path.insert(0, sys.argv[3])\n"
        "from runtime import writer_guard\n"
        "result = writer_guard.acquire(sys.argv[1], sys.argv[2])\n"
        "print(json.dumps(result))\n"
    )

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.repo_root = self._tmp.name
        self.plugins_dir = str(
            Path(__file__).resolve().parents[1] / "plugins" / "glm-conductor")

    def test_two_processes_exactly_one_ok_per_round(self):
        for round_index in range(3):
            procs = []
            for task_id in ("proc-a", "proc-b"):
                proc = subprocess.Popen(
                    [sys.executable, "-c", self.CHILD_CODE,
                     self.repo_root, task_id, self.plugins_dir],
                    stdout=subprocess.PIPE, stderr=subprocess.PIPE)
                procs.append((task_id, proc))
            outcomes = []
            for task_id, proc in procs:
                stdout, stderr = proc.communicate(timeout=120)
                self.assertEqual(
                    proc.returncode, 0,
                    "child %s failed: %s"
                    % (task_id, stderr.decode("utf-8", errors="replace")))
                outcomes.append((task_id, json.loads(stdout.decode())))
            ok_children = [task_id for task_id, outcome in outcomes
                           if outcome["ok"]]
            # 每轮恰一个进程 acquire 成功（另一方看到落盘的持有者而冲突）
            self.assertEqual(len(ok_children), 1,
                             "round %d: %r" % (round_index, outcomes))
            winner = ok_children[0]
            if round_index == 0:
                first_winner = winner
            holder = writer_guard.inspect(self.repo_root)
            self.assertEqual(holder["task_id"], winner)
        # 三轮后持有者恒为 round-0 胜者（同任务重入幂等，绝不翻转易主）
        self.assertEqual(holder["task_id"], first_winner)


if __name__ == "__main__":
    unittest.main()
