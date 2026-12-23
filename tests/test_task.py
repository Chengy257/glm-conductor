#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""runtime.task v3.2 公共面单元测试。

运行：
    cd <repo_root> && PYTHONUTF8=1 python3 -m unittest tests.test_task -v

覆盖（规格逐项）：
    - start_task：成功形状（十五键 / repository 基线 / 绝不取预约）与
      task_started 事件 payload；已存在拒绝（含 pre-3.2 旧账本）；
      options 恰三键形状闸；validate_state 拒绝且零落盘；脏基线记录；
      null 账本拒绝且字节不变（fix round 2 must-fix：null 是损坏不
      是缺失——绝不覆盖 null 盘面）；
    - record_batch：批次形状（九必填键 + script_sha256，H5）与
      batch_compiled payload；按 id 合并块；批号递增；kind / script
      （绝对正斜杠）/ deps 形状闸与 script 复用拒绝；digest = 盘上
      字节 SHA-256（文件读不到 → None 且批次照常登记）；digest 锁外
      预读恰一次（计数桩恰一次 + 锁内回调零文件读取）；
    - reserve → bind_run 顺序强制（未预约不能绑定）；同 run_id 幂等、
      冲突拒绝、在途不可替换、终态后可替换；reserve 守卫冲突、补偿
      （锁内依已提交状态判定释放；做不了决定时不盲放）、journal 追
      加失败时状态已提交且预约一致；补偿对状态锁的等待有上界
      （lock_timeout_seconds == 2.0，reserve 自身事务不带该参数）；
      mark_submit unknown 保留预约 /
      rejected 释放（守卫释放在同一事务的锁内钩子判定）；mark_submit
      锁内复核释放前置（H1：锁外预检陈旧也不写孤岛）；H2 交错（A 释
      放批次 1 的守卫释放在锁内钩子里、B 预取守卫后在锁内补取）；
      H3（补偿不再问「守卫是否本次新建」，只依已提交状态判定）；
      release_reservation 只对未绑定预约有效、可重入 reserve；
    - record_result：run_id 一致性、词汇闸（state / stop_reason /
      source / unknown 配对）、blocks 键归属与整体替换；
    - request_cancel：幂等且不改状态；terminal 拒绝；
    - record_validation（真实 git 场景）：无 run 拒绝、在途拒绝、越
      界（含已提交的越界改动）拒绝 passed 而 failed 可记、既有改动豁
      免、checks / evidence / summary 形状闸；
    - record_review：failed 拒绝、验收后又有新 run 拒绝、fix-first
      计数与上限停泊、pending 记 dispatch、round 与事件 payload、终
      态冻结、形状拒绝；
    - fail / cancel 在途拒绝、记到终态后成功且 cancel.confirmed_at
      有值；complete 不加在途闸（判定归 completion.evaluate）；
    - 派生助手（live_reservation_batches / in_flight_batches /
      ownership_scopes / merge_blocks）。
    - v3.3.0 清理：TestStartTaskWorktree 自建的两个 worktree 由用例收尾
      删除（drop_worktree），套件跑完不在系统临时目录留下
      <夹具仓库名>-conductor-<task id> 目录。

全部离线：验收的 git 场景用真实临时仓库（git init + config + 初始
提交，写法参照 tests/test_delivery.py 的 fixture），绝不触碰仓库内
真实账本；部分失败注入用 unittest.mock 包住 state.update_task_state
；H2 的确定性交错用 threading.Event + 真实文件锁（零 sleep）。仅
Python 3 标准库（unittest + tempfile + threading），零第三方依赖。
"""

import copy
import hashlib
import json
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import threading
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "plugins" / "glm-conductor"))

from runtime import (completion, continuity, journal, messages, recovery,  # noqa: E402
                     state, task, writer_guard)
from runtime.durable_io import atomic_write_json, LockBusyError  # noqa: E402
from runtime.work_unit import new_node  # noqa: E402

VALID_MODEL = "account:team-a/GLM-5.3-Flash"
COMMIT = "0f9e8d7c6b5a4f3e2d1c0b9a8f7e6d5c4b3a2f1e"
TS = "2026-12-17T00:00:00.000+00:00"
THREAD_JOIN_TIMEOUT = 30.0
EVENT_TIMEOUT = 10.0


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


def valid_policy(**overrides):
    """构造合法 policy 块（十四键 + sources，overrides 逐键覆盖）。"""
    policy = {
        "assure": "standard",
        "final_review": True,
        "max_fix_rounds": 2,
        "max_resumes": 3,
        "max_parallel_workers": None,
        "max_gate_attempts": 5,
        "max_workflow_runs": None,
        "allow_real_execution": True,
        "allow_downloads": False,
        "allow_hpc_submit": False,
        "git_commit": True,
        "git_push": False,
        "git_merge": False,
        "spec_required": False,
        "sources": {key: "default" for key in state.POLICY_KEYS},
    }
    policy.update(overrides)
    return policy


def valid_roles():
    """构造合法 roles 块（恰五键）。"""
    return {
        "worker_model": VALID_MODEL,
        "scout_model": None,
        "reviewer_model": None,
        "effective": {"worker": VALID_MODEL, "scout": "unknown",
                      "reviewer": "unknown"},
        "sources": {"worker": "task", "scout": "default",
                    "reviewer": "default"},
    }


def wake_at_iso(offset_seconds):
    """相对当前 UTC 时刻偏移 offset_seconds 秒的 ISO 串（+00:00 形式）。

    正数 = 未来时刻（武装计时器用），负数 = 过去时刻（expired 构造用）。
    """
    moment = datetime.now(timezone.utc) + timedelta(seconds=offset_seconds)
    return moment.isoformat()


class TempRepoCase(unittest.TestCase):
    """提供每测试隔离的临时仓库根 + Windows 安全清理的测试基类。"""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._force_cleanup)
        self.repo = self._tmp.name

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


GIT_MISSING = shutil.which("git") is None


class GitTaskCase(TempRepoCase):
    """git init + 身份配置 + core.autocrlf=false + 初始提交（含 base.txt）。"""

    def setUp(self):
        TempRepoCase.setUp(self)
        if GIT_MISSING:
            self.skipTest("no git executable; skip git fixture tests")
        run_git(self.repo, "init")
        for key, value in (("user.email", "task@example.com"),
                           ("user.name", "Task Layer"),
                           ("core.autocrlf", "false")):
            run_git(self.repo, "config", key, value)
        self.write("base.txt", b"base content\n")
        run_git(self.repo, "add", ".")
        run_git(self.repo, "commit", "-m", "init")

    # —— 夹具助手 ——

    def write(self, rel, data):
        """写入仓库相对路径文件（bytes 内容），父目录自动创建。"""
        target = Path(self.repo) / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)

    def head(self):
        """当前 HEAD 修订号（测试装置自取，不经被测模块）。"""
        return run_git(self.repo, "rev-parse", "HEAD").strip()

    def canonical(self):
        """仓库规范根（测试装置自取）。"""
        return writer_guard.canonical_root(self.repo)

    def script_for(self, task_id, number):
        """第 number 批的合法 script（绝对路径正斜杠形式，批间不重复）。"""
        return (Path(self.repo) / ".glm-conductor"
                / ("workflow-%s-%d.ts" % (task_id, number))).as_posix()

    def state_bytes(self, task_id):
        """读取任务 state.json 当前原始字节。"""
        return state.state_path(self.repo, task_id).read_bytes()

    def write_state_bytes(self, payload, task_id):
        """绕过全部写入口直接落盘原始字节（构造损坏 / 旧账本盘面用）。"""
        path = state.state_path(self.repo, task_id)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(payload)
        return path

    def patch_batch_field(self, field, value, task_id="t-main", number=1):
        """绕过写入口直改盘上 state.json 某批次的单个字段（构造正门产生
        不出来的盘面形状用——released + run 只能这样构造；改前必须已有
        该批次，否则断言失败）。"""
        path = state.state_path(self.repo, task_id)
        with open(str(path), "r", encoding="utf-8") as fh:
            payload = json.load(fh)
        changed = False
        for batch in payload.get("batches") or []:
            if batch.get("batch") == number:
                batch[field] = value
                changed = True
        self.assertTrue(
            changed, "patch_batch_field: no batch %s" % number)
        with open(str(path), "w", encoding="utf-8") as fh:
            json.dump(payload, fh, ensure_ascii=False)

    def patch_resume_field(self, field, value, task_id="t-main"):
        """绕过写入口直改盘上 state.json 的 resume 块单个字段（构造正
        门产生不出来的盘面形状用——armed 任务撤掉计时器只能这样构造
        ；改前必须已有 resume 块，否则断言失败）。"""
        path = state.state_path(self.repo, task_id)
        with open(str(path), "r", encoding="utf-8") as fh:
            payload = json.load(fh)
        self.assertIn("resume", payload)
        payload["resume"][field] = value
        with open(str(path), "w", encoding="utf-8") as fh:
            json.dump(payload, fh, ensure_ascii=False)

    def journal_names(self, task_id="t-main"):
        """任务 journal 全部事件名的有序清单。"""
        return [event.get("event")
                for event in journal.read_events(self.repo, task_id)]

    def node(self, node_id, deps=()):
        """构造合法静态节点（经 work_unit.new_node 正门）。"""
        return new_node(node_id, "实现 %s 节点" % node_id,
                        depends_on=deps, ownership=("src/%s.py" % node_id,))

    def start(self, task_id="t-main", blocks=(), **option_overrides):
        """正门启动一个 standard 保障级任务（options 恰三键）。"""
        options = {"policy": valid_policy(), "roles": valid_roles(),
                   "resume": None}
        options.update(option_overrides)
        return task.start_task(self.repo, task_id, "v3.2 任务层测试任务",
                               list(blocks), options)

    def make_batch(self, task_id="t-main", nodes=("b1",), number=None,
                   kind="implement", deps=()):
        """正门登记一个批次（script 由夹具按批号生成）。"""
        if number is None:
            st = state.load_state(self.repo, task_id)
            number = (len(st["batches"]) + 1) if st else 1
        return task.record_batch(
            self.repo, task_id, [self.node(n) for n in nodes],
            self.script_for(task_id, number), kind=kind,
            depends_on_batches=deps)

    def run_batch(self, task_id="t-main", nodes=("b1",), number=None,
                  run_id="run-1", run_state="completed", blocks=None,
                  **result_kwargs):
        """正门走完 reserve → bind_run → record_result 一条龙。

        blocks 缺省（None）且 run_state == "completed" 时自动上报每块
        complete / passed（新合同：passed 验收要求 completed 的 run 都
        登记过块结果）；显式给出 None 以外的值即原样转交。"""
        auto = ({node: {"status": "complete", "gate": "passed"}
                 for node in nodes}
                if (blocks is None and run_state == "completed") else blocks)
        self.make_batch(task_id, nodes=nodes, number=number)
        st = task.reserve(self.repo, task_id, number or 1)
        task.bind_run(self.repo, task_id, number or 1, run_id)
        task.record_result(self.repo, task_id, number or 1, run_id,
                           run_state, blocks=auto, **result_kwargs)
        return st

    def validated_task(self, task_id="t-main"):
        """正门构造「一批已绑定 run 并验收通过」的任务（completed 的
        run 自动上报 complete / passed 的块结果）。"""
        self.run_batch(task_id, run_id="run-1", run_state="completed")
        return task.record_validation(self.repo, task_id, "passed")


class TestStartTask(GitTaskCase):

    def test_start_writes_state_and_event(self):
        st = self.start()
        self.assertEqual(st["schema"], 3)
        self.assertEqual(st["status"], "active")
        self.assertEqual(st["batches"], [])
        self.assertEqual(st["fix_rounds"], 0)
        self.assertIsNone(st["delivery"])
        self.assertIsNone(st["validation"])
        self.assertIsNone(st["review"])
        self.assertIsNone(st["cancel"])
        self.assertEqual(sorted(st.keys()), sorted(state._REQUIRED_TOP_KEYS))
        repository = st["repository"]
        self.assertEqual(sorted(repository.keys()),
                         sorted(("root", "branch", "start_head",
                                 "dirty_at_start", "worktree")))
        self.assertEqual(repository["root"], self.canonical())
        self.assertEqual(repository["start_head"], self.head())
        self.assertEqual(repository["branch"], "master")
        self.assertEqual(repository["dirty_at_start"], [])
        self.assertIsNone(repository["worktree"])
        # 本函数绝不取预约
        self.assertIsNone(writer_guard.inspect(self.canonical()))
        loaded = state.load_state(self.repo, "t-main")
        self.assertEqual(loaded, st)
        self.assertEqual(self.journal_names(), ["task_started"])
        started = journal.read_events(self.repo, "t-main")[0]
        self.assertEqual(started["assure"], "standard")
        self.assertIs(started["final_review"], True)
        self.assertEqual(started["worker_model"], VALID_MODEL)

    def test_start_rejects_existing_including_pre32(self):
        self.start()
        with self.assertRaises(ValueError):
            self.start()
        # pre-3.2 旧账本也算已存在（绝不覆盖）
        self.write_state_bytes(
            b'{"task_id": "t-legacy", "worker_model": "x"}', "t-legacy")
        with self.assertRaises(ValueError) as cm:
            self.start(task_id="t-legacy")
        self.assertIn("already exists", str(cm.exception))
        # 损坏文件也算已存在（load_state 抛 ValueError）
        self.write_state_bytes(b'{"task_id": "t-corrupt", broken', "t-corrupt")
        with self.assertRaises(ValueError):
            self.start(task_id="t-corrupt")

    def test_start_refuses_null_ledger_and_leaves_bytes(self):
        """null 账本是损坏不是缺失（fix round 2 must-fix）：state.json
        含 JSON null → start_task 预检 load_state 抛 not-a-dict
        ValueError（base 口径），字节逐位不变——绝不把 null 盘面覆盖
        成新任务；发现也不把它归 orphaned。"""
        self.write_state_bytes(b"null", "t-null")
        before = self.state_bytes("t-null")
        with self.assertRaises(ValueError) as cm:
            self.start(task_id="t-null")
        self.assertEqual(str(cm.exception),
                         messages.STATE_NORMALIZE_NOT_DICT)
        self.assertEqual(self.state_bytes("t-null"), before)
        discovery = state.discover_tasks(self.repo)
        self.assertIn("t-null", dict(discovery["corrupt"]))
        self.assertNotIn("t-null", dict(discovery["orphaned"]))

    def test_start_options_shape(self):
        for bad_options in (None, "x", 42, ["policy"]):
            with self.assertRaises(TypeError):
                task.start_task(self.repo, "t-opt", "g", [], bad_options)
        # 恰三键：缺键 / 多键都拒绝（直接调 start_task，绕过夹具补键）
        with self.assertRaises(TypeError):
            task.start_task(self.repo, "t-opt2", "g", [],
                            {"policy": valid_policy(),
                             "roles": valid_roles()})
        with self.assertRaises(TypeError):
            task.start_task(self.repo, "t-opt3", "g", [],
                            {"policy": valid_policy(), "roles": valid_roles(),
                             "resume": None, "extra": 1})
        # policy / roles 必须 dict；resume 必须 dict 或 None
        with self.assertRaises(TypeError):
            self.start(task_id="t-opt4", policy="nope")
        with self.assertRaises(TypeError):
            self.start(task_id="t-opt5", resume="nope")

    def test_start_invalid_state_rejected_zero_disk(self):
        bad_policy = valid_policy(final_review="yes")
        with self.assertRaises(ValueError):
            self.start(task_id="t-bad", policy=bad_policy)
        self.assertIsNone(state.load_state(self.repo, "t-bad"))
        # blocks 非 list → new_task_state TypeError（零落盘）

    def test_start_invalid_state_blocks_typeerror(self):
        # blocks 非 list → new_task_state TypeError（零落盘）
        with self.assertRaises(TypeError):
            task.start_task(self.repo, "t-bad2", "g", "not-a-list",
                            {"policy": valid_policy(),
                             "roles": valid_roles(), "resume": None})
        self.assertIsNone(state.load_state(self.repo, "t-bad2"))

    def test_start_records_dirty_baseline(self):
        self.write("dirty.txt", b"pre-existing\n")
        st = self.start()
        paths = [fact["path"] for fact in st["repository"]["dirty_at_start"]]
        self.assertIn("dirty.txt", paths)
        layers = set(fact["layer"]
                     for fact in st["repository"]["dirty_at_start"])
        self.assertEqual(layers, {"untracked"})

    def test_start_lock_recheck_concurrent_create(self):
        """锁内复核：外部预检读到空盘、锁内读到并发写入的盘面即拒绝。"""
        real_load = state.load_state
        calls = {"n": 0}

        def spy_load(repo_root, tid):
            calls["n"] += 1
            if calls["n"] == 1:
                racer = state.new_task_state(
                    tid, "concurrent", repository={
                        "root": self.repo, "branch": "main",
                        "start_head": COMMIT, "dirty_at_start": [],
                        "worktree": None},
                    policy=valid_policy(), roles=valid_roles())
                atomic_write_json(
                    state.state_path(repo_root, tid), racer,
                    sort_keys=False)
                return None
            return real_load(repo_root, tid)

        with mock.patch.object(state, "load_state", spy_load):
            with self.assertRaises(ValueError):
                self.start(task_id="t-race")
        self.assertIsNotNone(state.load_state(self.repo, "t-race"))


class TestStartTaskWorktree(GitTaskCase):
    """start_task(worktree=...)：独立工作区上的基线观测与账本落点。"""

    def make_worktree(self, task_id):
        """夹具自建真实 git worktree（不经被测的 worktree 模块）。"""
        path = Path(self.repo).parent / (
            Path(self.repo).name + "-conductor-%s" % task_id)
        run_git(self.repo, "worktree", "add", str(path), "-b",
                "conductor/%s" % task_id)
        self.addCleanup(self.drop_worktree, path)
        return path

    def drop_worktree(self, path):
        # 用例收尾：删掉夹具自建的 worktree（失败不追问）——worktree 建在
        # 夹具仓库旁边，夹具自己的收尾删不到
        try:
            run_git(self.repo, "worktree", "remove", "--force", str(path))
        except AssertionError:
            pass

    def test_start_task_with_worktree(self):
        path = self.make_worktree("t-wt")
        # 独立工作区里的脏文件进基线；主检出里的脏文件不进基线
        (path / "wt-dirty.txt").write_bytes(b"pre-existing\n")
        self.write("main-dirty.txt", b"main side\n")
        st = task.start_task(
            self.repo, "t-wt", "worktree task", [],
            {"policy": valid_policy(), "roles": valid_roles(),
             "resume": None},
            worktree={"path": str(path), "branch": "conductor/t-wt"})
        repository = st["repository"]
        self.assertEqual(repository["root"],
                         writer_guard.canonical_root(str(path)))
        self.assertEqual(repository["branch"], "conductor/t-wt")
        self.assertEqual(repository["worktree"],
                         {"path": Path(path).as_posix(),
                          "branch": "conductor/t-wt"})
        paths = [fact["path"]
                 for fact in repository["dirty_at_start"]]
        self.assertIn("wt-dirty.txt", paths)
        self.assertNotIn("main-dirty.txt", paths)
        # 账本仍落在 repo_root 参数所指的主检出
        self.assertIsNotNone(state.load_state(self.repo, "t-wt"))

    def test_start_task_worktree_shape_rejections(self):
        path = self.make_worktree("t-shape")
        cases = (
            "not-a-dict",
            42,
            {"path": str(path)},
            {"branch": "conductor/x"},
            {"path": str(path), "branch": "b", "extra": 1},
            {"path": "", "branch": "conductor/x"},
            {"path": str(path), "branch": 42},
        )
        for bad in cases:
            with self.assertRaises(ValueError):
                task.start_task(
                    self.repo, "t-shape", "g", [],
                    {"policy": valid_policy(), "roles": valid_roles(),
                     "resume": None},
                    worktree=bad)
        self.assertIsNone(state.load_state(self.repo, "t-shape"))

    def test_start_task_spec_into_journal(self):
        st = task.start_task(
            self.repo, "t-spec", "g", [],
            {"policy": valid_policy(), "roles": valid_roles(),
             "resume": None},
            spec_path="docs/spec.md", spec_blob="abc123")
        self.assertIsNotNone(st)
        started = journal.read_events(self.repo, "t-spec")[0]
        self.assertEqual(started["spec_path"], "docs/spec.md")
        self.assertEqual(started["spec_blob"], "abc123")
        # 没给规格 → payload 不含 spec 两键
        self.start(task_id="t-nospec")
        started = journal.read_events(self.repo, "t-nospec")[0]
        self.assertNotIn("spec_path", started)
        self.assertNotIn("spec_blob", started)

    def test_start_task_spec_shape_rejections(self):
        for kwargs in ({"spec_path": ""}, {"spec_path": 42},
                       {"spec_blob": ""},
                       {"spec_path": "x", "spec_blob": 7}):
            with self.assertRaises(ValueError):
                task.start_task(
                    self.repo, "t-bad-spec", "g", [],
                    {"policy": valid_policy(), "roles": valid_roles(),
                     "resume": None},
                    **kwargs)
        self.assertIsNone(state.load_state(self.repo, "t-bad-spec"))


class TestRecordBatch(GitTaskCase):

    def test_record_batch_shape_and_event(self):
        self.start()
        st = self.make_batch()
        batch = st["batches"][0]
        self.assertEqual(batch["batch"], 1)
        self.assertEqual(batch["kind"], "implement")
        self.assertEqual(batch["blocks"], ["b1"])
        self.assertEqual(batch["script"], self.script_for("t-main", 1))
        self.assertTrue(batch["compiled_at"])
        self.assertEqual(batch["depends_on_batches"], [])
        self.assertEqual(batch["reservation"], "none")
        self.assertEqual(batch["submit"], "not_submitted")
        self.assertIsNone(batch["run"])
        self.assertEqual(self.journal_names(),
                         ["task_started", "batch_compiled"])
        event = journal.read_events(self.repo, "t-main")[1]
        self.assertEqual(event["batch"], 1)
        self.assertEqual(event["blocks"], ["b1"])
        self.assertEqual(event["kind"], "implement")

    def test_record_batch_merges_blocks_and_increments_number(self):
        self.start()
        self.make_batch(nodes=("b1",))
        st = self.make_batch(nodes=("b1", "b2"))
        batch = st["batches"][1]
        self.assertEqual(batch["batch"], 2)
        self.assertEqual(batch["blocks"], ["b1", "b2"])
        ids = [node["id"] for node in st["blocks"]]
        self.assertEqual(ids, ["b1", "b2"])
        # 同 id 替换：节点内容换成第二次登记的版本
        self.assertEqual(st["blocks"][0]["objective"],
                         self.node("b1")["objective"])

    def test_record_batch_shape_rejections(self):
        self.start()
        before = self.state_bytes("t-main")
        with self.assertRaises(ValueError):
            self.make_batch(kind="deploy")
        with self.assertRaises(ValueError):
            task.record_batch(self.repo, "t-main", [self.node("b9")],
                              "rel/script.ts")
        with self.assertRaises(ValueError):
            task.record_batch(self.repo, "t-main", [self.node("b9")],
                              self.script_for("t-main", 9).replace("/", "\\"))
        with self.assertRaises(ValueError):
            task.record_batch(self.repo, "t-main", "not-a-list",
                              self.script_for("t-main", 9))
        with self.assertRaises(ValueError):
            task.record_batch(self.repo, "t-main", [self.node("b9")],
                              self.script_for("t-main", 9),
                              depends_on_batches=["1"])
        with self.assertRaises(ValueError):
            task.record_batch(self.repo, "t-main", ["no-id-dict"],
                              self.script_for("t-main", 9))
        with self.assertRaises(ValueError):
            self.make_batch(nodes=("b9",), deps=("ghost",))
        # 全部拒绝后零写入、零事件
        self.assertEqual(self.state_bytes("t-main"), before)
        self.assertEqual(self.journal_names(), ["task_started"])

    def test_record_batch_dep_bounds_rejected(self):
        self.start()
        self.make_batch(nodes=("b1",))
        before = self.state_bytes("t-main")
        for bad_deps in ((0,), (True,), (2,), ("1",)):
            with self.assertRaises(ValueError):
                self.make_batch(nodes=("b9",), deps=bad_deps)
        self.assertEqual(self.state_bytes("t-main"), before)

    def test_record_batch_script_reuse_rejected(self):
        self.start()
        script = self.script_for("t-main", 1)
        self.make_batch(nodes=("b1",))
        before = self.state_bytes("t-main")
        with self.assertRaises(ValueError) as cm:
            task.record_batch(self.repo, "t-main", [self.node("b2")], script)
        self.assertIn("already the script of batch 1", str(cm.exception))
        self.assertEqual(self.state_bytes("t-main"), before)

    def test_assert_script_unused_direct(self):
        """assert_script_unused 直接用例：既有批次 script 相同 →
        ValueError（点名路径与既有批号）；路径不同 → 放行（无批次时
        同样放行）。"""
        self.start()
        script = self.script_for("t-main", 1)
        # 无批次 → 放行
        task.assert_script_unused(
            state.load_state(self.repo, "t-main"), script)
        self.make_batch(nodes=("b1",))
        st = state.load_state(self.repo, "t-main")
        # 不命中：别的路径 → 放行
        task.assert_script_unused(st, self.script_for("t-main", 2))
        # 命中：既有批次的 script → ValueError（点名路径与批号）
        with self.assertRaises(ValueError) as cm:
            task.assert_script_unused(st, script)
        self.assertIn("already the script of batch 1", str(cm.exception))

    def test_record_batch_missing_task_and_terminal(self):
        with self.assertRaises(ValueError):
            self.make_batch(task_id="ghost")
        self.start(task_id="t-term")
        task.complete(self.repo, "t-term")
        with self.assertRaises(ValueError) as cm:
            self.make_batch(task_id="t-term")
        self.assertIn("terminal state", str(cm.exception))

    def test_record_batch_records_script_sha256(self):
        """H5：record_batch 登记 script_sha256（编译产物脚本的 SHA-256
        小写 hex；文件存在时等于盘上字节的 hashlib.sha256）。脚本文件
        读不到 → digest 为 None 且批次照常登记（十键形状闭合）。"""
        self.start()
        script = self.script_for("t-main", 1)
        content = b"// compiled workflow script\n"
        target = Path(script)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(content)
        st = self.make_batch()
        batch = st["batches"][0]
        self.assertEqual(
            batch["script_sha256"], hashlib.sha256(content).hexdigest())
        self.assertEqual(
            sorted(batch.keys()),
            sorted(state._BATCH_KEYS + state._BATCH_OPTIONAL_KEYS))
        # 脚本文件不存在：digest 记 None，批次照常登记（reserve 同样
        # 不要求文件存在，本函数不触及 reserve）
        st2 = self.make_batch(nodes=("b2",), number=2)
        batch2 = st2["batches"][1]
        self.assertIsNone(batch2["script_sha256"])
        self.assertEqual(
            sorted(batch2.keys()),
            sorted(state._BATCH_KEYS + state._BATCH_OPTIONAL_KEYS))

    def test_record_batch_digest_read_exactly_once(self):
        """摘要恰好读盘一次：把 _script_digest 包上计数桩——
        record_batch 对其恰调用一次，登记的摘要与盘上字节的 SHA-256
        一致（读锁前预读，不因锁内重放而重复读盘）。"""
        self.start()
        script = self.script_for("t-main", 1)
        content = b"// compiled workflow script\n"
        Path(script).parent.mkdir(parents=True, exist_ok=True)
        Path(script).write_bytes(content)
        calls = []
        real_digest = task._script_digest

        def counting_digest(path):
            calls.append(path)
            return real_digest(path)

        with mock.patch.object(task, "_script_digest",
                               side_effect=counting_digest):
            st = self.make_batch()
        self.assertEqual(calls, [script])
        self.assertEqual(
            st["batches"][0]["script_sha256"],
            hashlib.sha256(content).hexdigest())

    def test_record_batch_callback_no_file_read(self):
        """锁内回调零文件读取：包住 update_task_state 的 mutate——回调
        期间任何 open 即 AssertionError。digest 已在锁外预读，回调零
        open，record_batch 照常登记（digest 复用锁外内存值）。"""
        self.start()
        script = self.script_for("t-main", 1)
        Path(script).parent.mkdir(parents=True, exist_ok=True)
        Path(script).write_bytes(b"// compiled workflow script\n")
        real_update = state.update_task_state

        def guarded_update(repo_root, task_id, mutate, **kwargs):
            def guarded_mutate(current):
                with mock.patch("builtins.open", side_effect=AssertionError(
                        "file read inside update_task_state callback")):
                    return mutate(current)
            return real_update(repo_root, task_id, guarded_mutate, **kwargs)

        with mock.patch.object(state, "update_task_state",
                               side_effect=guarded_update):
            st = self.make_batch()
        self.assertEqual(len(st["batches"]), 1)
        self.assertIsNotNone(st["batches"][0]["script_sha256"])


class TestReserve(GitTaskCase):

    def test_reserve_sets_reserved_and_holds_guard(self):
        self.start()
        self.make_batch()
        st = task.reserve(self.repo, "t-main", 1)
        self.assertEqual(st["batches"][0]["reservation"], "reserved")
        self.assertEqual(
            [b["batch"] for b in task.live_reservation_batches(st)], [1])
        holder = writer_guard.inspect(self.canonical())
        self.assertEqual(holder["task_id"], "t-main")
        self.assertEqual(sorted(holder.keys()),
                         sorted(writer_guard.RECORD_FIELDS))
        self.assertEqual(self.journal_names(),
                         ["task_started", "batch_compiled",
                          "batch_reserved"])
        event = journal.read_events(self.repo, "t-main")[2]
        self.assertEqual(event["batch"], 1)

    def test_reserve_idempotent(self):
        self.start()
        self.make_batch()
        task.reserve(self.repo, "t-main", 1)
        created_at = writer_guard.inspect(self.canonical())["created_at"]
        st = task.reserve(self.repo, "t-main", 1)
        self.assertEqual(st["batches"][0]["reservation"], "reserved")
        self.assertEqual(
            writer_guard.inspect(self.canonical())["created_at"], created_at)
        # 幂等重放不落新事件
        self.assertEqual(self.journal_names().count("batch_reserved"), 1)

    def test_reserve_already_bound_rejected(self):
        """预约已释放（released）却带 run 的批次仍被拒绝——这条拒绝只
        落在该形状上（正门产生不出来，直改盘面构造）；已预约批次带 run
        走幂等路径补守卫，不再被这条拒绝拦截（另见
        test_reserve_bound_run_restores_missing_guard）。"""
        self.start()
        self.run_batch(run_id="run-1", run_state="completed")
        self.patch_batch_field("reservation", "released")
        before = self.state_bytes("t-main")
        with self.assertRaises(ValueError) as cm:
            task.reserve(self.repo, "t-main", 1)
        self.assertIn("already has a bound run", str(cm.exception))
        self.assertIn("reservation was released", str(cm.exception))
        self.assertEqual(self.state_bytes("t-main"), before)

    def test_reserve_live_reservation_conflict(self):
        self.start()
        self.make_batch(nodes=("b1",))     # batch 1
        self.make_batch(nodes=("b2",))     # batch 2
        task.reserve(self.repo, "t-main", 1)
        before = self.state_bytes("t-main")
        with self.assertRaises(ValueError) as cm:
            task.reserve(self.repo, "t-main", 2)
        self.assertIn("while batch 1 holds", str(cm.exception))
        self.assertEqual(self.state_bytes("t-main"), before)

    def test_reserve_guard_conflict_zero_writes(self):
        self.start("t-main")
        self.start("t-other")
        self.make_batch(task_id="t-main")
        self.make_batch(task_id="t-other")
        writer_guard.acquire(self.canonical(), "t-other")
        before = self.state_bytes("t-main")
        guard_before = writer_guard.inspect(self.canonical())
        with self.assertRaises(ValueError) as cm:
            task.reserve(self.repo, "t-main", 1)
        self.assertIn("held by task t-other", str(cm.exception))
        self.assertEqual(self.state_bytes("t-main"), before)
        self.assertEqual(writer_guard.inspect(self.canonical()), guard_before)
        writer_guard.release(self.canonical(), "t-other")

    def test_reserve_compensation_releases_guard(self):
        """补偿（新规则）：主状态事务抛错（mock 只让第一次调用抛
        ValueError，补偿自己的一次状态事务放行）→ reserve 原样上抛；
        补偿在它自己的一次状态事务里锁内读已提交状态——本任务没有
        reserved 批次 → 释放守卫（inspect 为 None；是否由本次调用新
        建无关——新规则不再问这个问题）。"""
        self.start()
        self.make_batch()
        real_update = state.update_task_state
        calls = []

        def raise_once(*args, **kwargs):
            if not calls:
                calls.append(1)
                raise ValueError("boom")
            return real_update(*args, **kwargs)

        with mock.patch.object(state, "update_task_state",
                               side_effect=raise_once):
            with self.assertRaises(ValueError):
                task.reserve(self.repo, "t-main", 1)
        self.assertIsNone(writer_guard.inspect(self.canonical()))
        st = state.load_state(self.repo, "t-main")
        self.assertEqual(st["batches"][0]["reservation"], "none")

    def test_reserve_journal_failure_state_consistent(self):
        """journal 追加失败时状态已提交且预约与状态一致。"""
        self.start()
        self.make_batch()
        with mock.patch.object(journal, "append_event",
                               side_effect=OSError("disk full")):
            with self.assertRaises(OSError):
                task.reserve(self.repo, "t-main", 1)
        st = state.load_state(self.repo, "t-main")
        self.assertEqual(st["batches"][0]["reservation"], "reserved")
        self.assertEqual(
            writer_guard.inspect(self.canonical())["task_id"], "t-main")
        # 还原夹具：journal 正常，补一笔释放（保持其它测试隔离）
        journal.append_event(self.repo, "t-main",
                             {"event": "batch_reserved", "batch": 1})
        task.release_reservation(self.repo, "t-main", 1)

    def test_reserve_missing_task_batch_and_terminal(self):
        with self.assertRaises(ValueError):
            task.reserve(self.repo, "ghost", 1)
        self.start(task_id="t-term")
        self.make_batch(task_id="t-term")
        task.complete(self.repo, "t-term")
        with self.assertRaises(ValueError) as cm:
            task.reserve(self.repo, "t-term", 1)
        self.assertIn("terminal state", str(cm.exception))
        with self.assertRaises(ValueError):
            task.reserve(self.repo, "t-main", 99)
        with self.assertRaises(ValueError):
            task.reserve(self.repo, "t-main", 0)
        with self.assertRaises(ValueError):
            task.reserve(self.repo, "t-main", "1")

    def test_release_reservation_releases_batch_and_guard(self):
        self.start()
        self.make_batch()
        task.reserve(self.repo, "t-main", 1)
        st = task.release_reservation(self.repo, "t-main", 1)
        self.assertEqual(st["batches"][0]["reservation"], "released")
        self.assertIsNone(writer_guard.inspect(self.canonical()))
        event = journal.tail_events(self.repo, "t-main",
                                    event="batch_reserved")[-1]
        self.assertEqual(event["batch"], 1)
        self.assertIs(event["released"], True)

    def test_release_preconditions(self):
        self.start()
        self.make_batch()
        # 未预约的批次不能释放
        with self.assertRaises(ValueError) as cm:
            task.release_reservation(self.repo, "t-main", 1)
        self.assertIn("must be a reserved batch", str(cm.exception))
        # 释放后可再次 reserve（任务保持可重试）
        task.reserve(self.repo, "t-main", 1)
        task.release_reservation(self.repo, "t-main", 1)
        task.reserve(self.repo, "t-main", 1)
        # 已绑定 run 的预约不能这样释放
        task.bind_run(self.repo, "t-main", 1, "run-1")
        with self.assertRaises(ValueError) as cm2:
            task.release_reservation(self.repo, "t-main", 1)
        self.assertIn("must be a reserved batch", str(cm2.exception))
        # 收尾：记到终态并取消（释放守卫，还原夹具）
        task.record_result(self.repo, "t-main", 1, "run-1", "completed")
        task.cancel(self.repo, "t-main")

    def test_mark_submit_unknown_keeps_reservation(self):
        self.start()
        self.make_batch()
        task.reserve(self.repo, "t-main", 1)
        st = task.mark_submit(self.repo, "t-main", 1, "unknown")
        batch = st["batches"][0]
        self.assertEqual(batch["submit"], "unknown")
        self.assertEqual(batch["reservation"], "reserved")
        self.assertIsNotNone(writer_guard.inspect(self.canonical()))
        event = journal.tail_events(self.repo, "t-main",
                                    event="batch_reserved")[-1]
        self.assertEqual(event["submit"], "unknown")

    def test_mark_submit_rejected_releases(self):
        self.start()
        self.make_batch()
        task.reserve(self.repo, "t-main", 1)
        st = task.mark_submit(self.repo, "t-main", 1, "rejected")
        batch = st["batches"][0]
        self.assertEqual(batch["submit"], "rejected")
        self.assertEqual(batch["reservation"], "released")
        self.assertIsNone(writer_guard.inspect(self.canonical()))

    def test_mark_submit_shape_gates(self):
        self.start()
        self.make_batch()
        for bad in ("accepted", "not_submitted", "", None):
            with self.assertRaises(ValueError):
                task.mark_submit(self.repo, "t-main", 1, bad)
        # 非 reserved 批次上 mark_submit 也拒绝
        with self.assertRaises(ValueError):
            task.mark_submit(self.repo, "t-main", 1, "unknown")

    def test_reserve_run_budget_none_unlimited(self):
        """policy.max_workflow_runs=None（缺省）→ 不设上限：两批各绑一
        个 run 后第三批照常取得预约。"""
        self.start(policy=valid_policy(max_workflow_runs=None))
        self.run_batch(run_id="run-1", run_state="completed")
        self.make_batch(nodes=("b2",), number=2)
        st = task.reserve(self.repo, "t-main", 2)
        self.assertEqual(st["batches"][1]["reservation"], "reserved")
        task.release_reservation(self.repo, "t-main", 2)

    def test_reserve_run_budget_exhausted_parks_and_refuses(self):
        """run 预算命中：不取预约（批次保持 none、守卫未取得），任务
        停泊 waiting_user（恰落一次事件）后拒绝（点名已用 / 上限）；
        wake --resume（= set_status active）后再 reserve 仍被拒并再次
        停泊——预算不自动扩大。"""
        self.start(policy=valid_policy(max_workflow_runs=1))
        self.run_batch(run_id="run-1", run_state="completed")
        self.make_batch(nodes=("b2",), number=2)
        with self.assertRaises(ValueError) as cm:
            task.reserve(self.repo, "t-main", 2)
        message = str(cm.exception)
        self.assertIn("run budget of task t-main is exhausted", message)
        self.assertIn("1 of 1", message)
        self.assertIn("wake", message)
        # 不取预约：批次保持 none；任务停泊 waiting_user；守卫仍由本
        # 任务持有（第一批 reserve 的既有事实，拒绝路径零改动）
        st = state.load_state(self.repo, "t-main")
        self.assertEqual(st["status"], "waiting_user")
        self.assertEqual(st["batches"][1]["reservation"], "none")
        holder = writer_guard.inspect(self.canonical())
        self.assertEqual(holder["task_id"], "t-main")
        # 恰落一次 waiting_user 事件；batch_reserved 只有一笔（第一批
        # reserve 的既有事实，拒绝路径零新事件）
        names = self.journal_names()
        self.assertEqual(names.count("waiting_user"), 1)
        self.assertEqual(names.count("batch_reserved"), 1)
        # 用户经 wake --resume 转回 active（waiting_user 的「继续」不
        # 消耗自动预算，等价 set_status active）→ 再 reserve 仍被拒
        task.set_status(self.repo, "t-main", "active")
        with self.assertRaises(ValueError):
            task.reserve(self.repo, "t-main", 2)
        st = state.load_state(self.repo, "t-main")
        self.assertEqual(st["status"], "waiting_user")
        self.assertEqual(st["batches"][1]["reservation"], "none")
        self.assertEqual(self.journal_names().count("waiting_user"), 2)


    def test_release_reservation_resets_submit_after_unknown(self):
        """release_reservation 清掉提交结果（新合同）：reserved →
        mark_submit unknown → release → reservation=released 且
        submit=not_submitted；next_action 不再是 verify_submit；完成判
        定不再拦在「提交结果未知」。"""
        self.start()
        self.make_batch()
        task.reserve(self.repo, "t-main", 1)
        task.mark_submit(self.repo, "t-main", 1, "unknown")
        st = task.release_reservation(self.repo, "t-main", 1)
        batch = st["batches"][0]
        self.assertEqual(batch["reservation"], "released")
        self.assertEqual(batch["submit"], "not_submitted")
        # next_action 不再是 verify_submit（已预约未提交分叉落在
        # await_submit 之前也无妨——断言「不是 verify_submit」即可）
        self.assertNotEqual(
            recovery.next_action(st), recovery.NEXT_ACTION_VERIFY_SUBMIT)
        # 完成判定不再以「提交结果未知」拦截（落到无 run 拦截）
        record = completion.evaluate(self.repo, "t-main")
        self.assertEqual(record["decision"], "block")
        self.assertEqual(record["check"], "validation")
        self.assertEqual(record["detail"], {"no_run": True})

    def test_reserve_after_rejected_resets_submit(self):
        """mark_submit rejected（预约释放）后同一批次再次 reserve：
        submit 重置回 not_submitted、reservation=reserved。"""
        self.start()
        self.make_batch()
        task.reserve(self.repo, "t-main", 1)
        task.mark_submit(self.repo, "t-main", 1, "rejected")
        st = task.reserve(self.repo, "t-main", 1)
        batch = st["batches"][0]
        self.assertEqual(batch["reservation"], "reserved")
        self.assertEqual(batch["submit"], "not_submitted")

    def test_reserve_idempotent_restores_missing_guard(self):
        """幂等预约补回写者守卫：批次已 reserved 时删掉守卫记录，再
        reserve 同一批次 → 状态不变（幂等），守卫记录回来且持有者是
        本任务。"""
        self.start()
        self.make_batch()
        task.reserve(self.repo, "t-main", 1)
        record_path = writer_guard.record_path(self.repo)
        self.assertTrue(os.path.isfile(record_path))
        os.remove(record_path)
        self.assertIsNone(writer_guard.inspect(self.canonical()))
        before = self.state_bytes("t-main")
        st = task.reserve(self.repo, "t-main", 1)
        # 状态零变更（幂等）
        self.assertEqual(self.state_bytes("t-main"), before)
        self.assertEqual(st["batches"][0]["reservation"], "reserved")
        holder = writer_guard.inspect(self.canonical())
        self.assertEqual(holder["task_id"], "t-main")

    def test_reserve_idempotent_guard_conflict_unchanged(self):
        """幂等预约遇守卫被别的任务持有 → 冲突拒绝；状态与守卫记录都
        不变。"""
        self.start()
        self.make_batch()
        task.reserve(self.repo, "t-main", 1)
        writer_guard.release(self.canonical(), "t-main")
        writer_guard.acquire(self.canonical(), "t-other")
        before = self.state_bytes("t-main")
        guard_before = writer_guard.inspect(self.canonical())
        with self.assertRaises(ValueError) as cm:
            task.reserve(self.repo, "t-main", 1)
        self.assertIn("held by task t-other", str(cm.exception))
        self.assertEqual(self.state_bytes("t-main"), before)
        self.assertEqual(writer_guard.inspect(self.canonical()),
                         guard_before)
        writer_guard.release(self.canonical(), "t-other")

    def test_reserve_bound_run_restores_missing_guard(self):
        """已预约批次带 run（run 在途）且守卫记录丢失 → reserve 走幂等
        路径补回守卫：状态逐字节不变、守卫持有者回到本任务。"""
        self.start()
        self.make_batch()
        task.reserve(self.repo, "t-main", 1)
        task.bind_run(self.repo, "t-main", 1, "run-1")
        self.assertEqual(
            state.load_state(self.repo, "t-main")["batches"][0]["run"]
            ["state"], "running")
        record_path = writer_guard.record_path(self.repo)
        self.assertTrue(os.path.isfile(record_path))
        os.remove(record_path)
        self.assertIsNone(writer_guard.inspect(self.canonical()))
        before = self.state_bytes("t-main")
        st = task.reserve(self.repo, "t-main", 1)
        # 状态零变更（幂等，逐字节）；守卫记录回来且持有者是本任务
        self.assertEqual(self.state_bytes("t-main"), before)
        self.assertEqual(st["batches"][0]["reservation"], "reserved")
        self.assertIsNotNone(st["batches"][0]["run"])
        holder = writer_guard.inspect(self.canonical())
        self.assertEqual(holder["task_id"], "t-main")

    def test_reserve_bound_run_guard_conflict_finished_holder_cleared(self):
        """已预约批次带 run 且守卫被已结束任务持有 → 幂等路径与正常路
        径共用 _acquire_writer_guard 的清理规则：清理后由本任务取得，
        状态逐字节不变。"""
        self.start("t-a")
        self.make_batch(task_id="t-a")
        task.reserve(self.repo, "t-a", 1)
        task.fail(self.repo, "t-a")
        # 模拟 journal 写失败留下的残留：终态任务仍持有守卫
        writer_guard.acquire(self.canonical(), "t-a")
        self.start()
        self.make_batch()
        task.reserve(self.repo, "t-main", 1)
        task.bind_run(self.repo, "t-main", 1, "run-1")
        # 夹具：守卫记录被终态的 t-a 持有（t-main 已取过一次守卫，释放
        # 后转给 t-a 构造冲突）
        writer_guard.release(self.canonical(), "t-main")
        writer_guard.acquire(self.canonical(), "t-a")
        before = self.state_bytes("t-main")
        task.reserve(self.repo, "t-main", 1)
        # 清理规则生效：t-a 的残留记录被清、守卫回到 t-main
        self.assertEqual(self.state_bytes("t-main"), before)
        self.assertEqual(writer_guard.inspect(self.canonical())
                         ["task_id"], "t-main")

    def test_reserve_clears_finished_holder_guard(self):
        """已终态持有者的守卫残留恢复规则（规格 3.7）：任务 A 已
        failed 但守卫仍被它持有（夹具：fail 之后重建记录）→ 任务 B
        reserve 成功，守卫持有者是 B。"""
        self.start("t-a")
        self.make_batch(task_id="t-a")
        task.reserve(self.repo, "t-a", 1)
        task.fail(self.repo, "t-a")
        # 模拟 journal 写失败留下的残留：终态任务仍持有守卫
        writer_guard.acquire(self.canonical(), "t-a")
        self.assertEqual(writer_guard.inspect(self.canonical())
                         ["task_id"], "t-a")
        # 任务 B 正常取得预约：残留记录被自动清理
        self.start("t-b")
        self.make_batch(task_id="t-b")
        st = task.reserve(self.repo, "t-b", 1)
        self.assertEqual(st["batches"][0]["reservation"], "reserved")
        self.assertEqual(writer_guard.inspect(self.canonical())
                         ["task_id"], "t-b")

    def test_reserve_conflict_with_unknown_submit_holder(self):
        """持有者已终态但仍有提交结果未知的批次 → 不猜，照常冲突拒绝
        （A 的守卫记录原样）。"""
        self.start("t-a")
        self.make_batch(task_id="t-a")
        task.reserve(self.repo, "t-a", 1)
        task.mark_submit(self.repo, "t-a", 1, "unknown")
        task.complete(self.repo, "t-a")
        writer_guard.acquire(self.canonical(), "t-a")
        guard_before = writer_guard.inspect(self.canonical())
        self.start("t-b")
        self.make_batch(task_id="t-b")
        with self.assertRaises(ValueError) as cm:
            task.reserve(self.repo, "t-b", 1)
        self.assertIn("held by task t-a", str(cm.exception))
        self.assertEqual(writer_guard.inspect(self.canonical()),
                         guard_before)

    def test_reserve_conflict_with_missing_holder(self):
        """持有者任务目录不存在（状态两个账本根都读不出）→ 不猜，照常
        冲突拒绝，守卫记录原样。"""
        self.start("t-b")
        self.make_batch(task_id="t-b")
        writer_guard.acquire(self.canonical(), "t-ghost")
        guard_before = writer_guard.inspect(self.canonical())
        with self.assertRaises(ValueError) as cm:
            task.reserve(self.repo, "t-b", 1)
        self.assertIn("held by task t-ghost", str(cm.exception))
        self.assertEqual(writer_guard.inspect(self.canonical()),
                         guard_before)

    def test_reserve_clears_finished_holder_ledger_in_subdir(self):
        """守卫残留的自动清理要找对账本（工作区是 Git 仓库的子目录）：
        持有者 t-a 的账本在子目录 ws/ 的 .glm-conductor/tasks/ 下且已终
        态，仓库根的守卫记录被它持有 → 在子目录里 reserve 成功（清理
        先在调用方的账本根找到持有者账本）。清理只看仓库根时这条路径
        照常冲突拒绝，与「下一次 reserve 自动清理」的承诺不符。"""
        ws = os.path.join(self.repo, "ws")
        os.makedirs(ws)
        options = {"policy": valid_policy(), "roles": valid_roles(),
                   "resume": None}
        task.start_task(ws, "t-a", "子目录账本持有者", [], options)
        task.record_batch(ws, "t-a", [self.node("b1")],
                          self.script_for("t-a", 1))
        task.reserve(ws, "t-a", 1)
        self.assertEqual(writer_guard.inspect(self.canonical())
                         ["task_id"], "t-a")
        task.fail(ws, "t-a")
        # 模拟 journal 写失败留下的残留：终态任务仍持有守卫
        writer_guard.acquire(self.canonical(), "t-a")
        # 新任务同样在子目录账本根下 reserve：清理找到 t-a 的子目录账本
        task.start_task(ws, "t-b", "子目录账本新任务", [], options)
        task.record_batch(ws, "t-b", [self.node("b1")],
                          self.script_for("t-b", 1))
        st = task.reserve(ws, "t-b", 1)
        self.assertEqual(st["batches"][0]["reservation"], "reserved")
        self.assertEqual(
            writer_guard.inspect(self.canonical())["task_id"], "t-b")

    def test_reserve_guard_veto_unfinished_same_name_holder(self):
        """清理的一票否决（同名任务）：仓库根账本里另有一个已终态的同
        名 t-a，但调用方账本根（子目录 ws）下的同名 t-a 读出且未结束
        （active）→ 一票否决，不清理：t-b reserve 冲突拒绝，守卫记录
        仍属 t-a。"""
        self.start("t-a")
        self.make_batch(task_id="t-a")
        task.reserve(self.repo, "t-a", 1)
        task.fail(self.repo, "t-a")
        ws = os.path.join(self.repo, "ws")
        os.makedirs(ws)
        options = {"policy": valid_policy(), "roles": valid_roles(),
                   "resume": None}
        # 子目录账本根下的同名 t-a：reserve 取得守卫，任务保持 active
        task.start_task(ws, "t-a", "子目录同名持有者", [], options)
        task.record_batch(ws, "t-a", [self.node("b1")],
                          self.script_for("t-a", 1))
        task.reserve(ws, "t-a", 1)
        self.assertEqual(writer_guard.inspect(self.canonical())
                         ["task_id"], "t-a")
        task.start_task(ws, "t-b", "子目录新任务", [], options)
        task.record_batch(ws, "t-b", [self.node("b1")],
                          self.script_for("t-b", 1))
        guard_before = writer_guard.inspect(self.canonical())
        with self.assertRaises(ValueError) as cm:
            task.reserve(ws, "t-b", 1)
        self.assertIn("held by task t-a", str(cm.exception))
        self.assertEqual(writer_guard.inspect(self.canonical()),
                         guard_before)

    def test_reserve_guard_veto_corrupt_holder_ledger(self):
        """清理的一票否决（账本损坏）：调用方账本根（子目录 ws）下的
        t-a 的 state.json 被写成损坏的 JSON → 读取抛异常即否决，不
        清理（仓库根账本里另有已终态的同名 t-a 也不能救）：t-b
        reserve 冲突拒绝，守卫记录原样。"""
        self.start("t-a")
        self.make_batch(task_id="t-a")
        task.reserve(self.repo, "t-a", 1)
        task.fail(self.repo, "t-a")
        ws = os.path.join(self.repo, "ws")
        os.makedirs(ws)
        options = {"policy": valid_policy(), "roles": valid_roles(),
                   "resume": None}
        task.start_task(ws, "t-a", "子目录同名持有者", [], options)
        task.record_batch(ws, "t-a", [self.node("b1")],
                          self.script_for("t-a", 1))
        task.reserve(ws, "t-a", 1)
        # 直接落盘损坏的 state.json（绕过全部写入口）
        state.state_path(ws, "t-a").write_bytes(b"{ not json")
        task.start_task(ws, "t-b", "子目录新任务", [], options)
        task.record_batch(ws, "t-b", [self.node("b1")],
                          self.script_for("t-b", 1))
        guard_before = writer_guard.inspect(self.canonical())
        with self.assertRaises(ValueError) as cm:
            task.reserve(ws, "t-b", 1)
        self.assertIn("held by task t-a", str(cm.exception))
        self.assertEqual(writer_guard.inspect(self.canonical()),
                         guard_before)

    def test_reserve_compensation_catches_lock_busy(self):
        """补偿做不了决定时不盲放（新规则）：update_task_state 恒抛
        LockBusyError（连补偿自己的一次状态事务也取不到锁）→ 补偿放
        弃，守卫保持持有（宁留残留——下一次 reserve 可经持有者已结束
        清理规则回收，绝不盲放），LockBusyError 原样上抛。"""
        self.start()
        self.make_batch()
        with mock.patch.object(state, "update_task_state",
                               side_effect=LockBusyError("busy")):
            with self.assertRaises(LockBusyError):
                task.reserve(self.repo, "t-main", 1)
        # 锁内做不了「没有 reserved 批次」的判定 → 守卫不盲放
        self.assertEqual(writer_guard.inspect(self.canonical())
                         ["task_id"], "t-main")
        st = state.load_state(self.repo, "t-main")
        self.assertEqual(st["batches"][0]["reservation"], "none")

    def test_reserve_compensation_lock_wait_is_bounded(self):
        """补偿的锁等待有上界（fix round 2 note, taken）：reserve 自身
        的状态事务不带 lock_timeout_seconds（默认等待），补偿的零变更
        状态事务带 lock_timeout_seconds ==
        _COMPENSATION_LOCK_WAIT_SECONDS（2.0 秒）——不在已经等满一个
        默认锁等待之后再等一个。包住 state.update_task_state 记录关键
        字参数：第 1 次调用（reserve 自身事务）抛 ValueError 触发补
        偿，第 2 次调用（补偿）原样委托。"""
        self.start()
        self.make_batch()
        real_update = state.update_task_state
        kwargs_seen = []

        def recording_update(*args, **kwargs):
            kwargs_seen.append(dict(kwargs))
            if len(kwargs_seen) == 1:
                raise ValueError("boom")
            return real_update(*args, **kwargs)

        with mock.patch.object(state, "update_task_state",
                               side_effect=recording_update):
            with self.assertRaises(ValueError):
                task.reserve(self.repo, "t-main", 1)
        self.assertGreaterEqual(len(kwargs_seen), 2)
        # reserve 自身事务：默认等待（不带 lock_timeout_seconds）
        self.assertNotIn("lock_timeout_seconds", kwargs_seen[0])
        # 补偿：至多等 2 秒
        self.assertEqual(kwargs_seen[1].get("lock_timeout_seconds"), 2.0)
        # 补偿锁内依已提交状态判定：无 reserved 批次 → 释放守卫（既有规则不变）
        self.assertIsNone(writer_guard.inspect(self.canonical()))

    def test_reserve_compensation_keeps_preexisting_guard(self):
        """补偿做不了决定（update_task_state 恒抛 LockBusyError，锁内
        判定不了「没有 reserved 批次」）→ 守卫保持持有（宁留残留不盲
        放）；守卫本来就由本任务持有 → 断言它仍归本任务、批次保持
        released（状态零变更）。"""
        self.start()
        self.make_batch()
        task.reserve(self.repo, "t-main", 1)
        task.release_reservation(self.repo, "t-main", 1)
        writer_guard.acquire(self.canonical(), "t-main")
        with mock.patch.object(state, "update_task_state",
                               side_effect=LockBusyError("busy")):
            with self.assertRaises(LockBusyError):
                task.reserve(self.repo, "t-main", 1)
        self.assertEqual(writer_guard.inspect(self.canonical())
                         ["task_id"], "t-main")
        st = state.load_state(self.repo, "t-main")
        self.assertEqual(st["batches"][0]["reservation"], "released")

    def test_reserve_refuses_waiting_user(self):
        """暂停 / 停泊（waiting_user）的任务不派发：reserve 拒绝（消息
        含 waiting for the user），状态与守卫记录不变；已预约的批次也
        不因幂等路径放行（闸在幂等路径之前）；回 active 后照常取得。"""
        self.start()
        self.make_batch()
        task.reserve(self.repo, "t-main", 1)
        task.set_status(self.repo, "t-main", "waiting_user")
        before = self.state_bytes("t-main")
        guard_before = writer_guard.inspect(self.canonical())
        with self.assertRaises(ValueError) as cm:
            task.reserve(self.repo, "t-main", 1)
        self.assertIn("waiting for the user", str(cm.exception))
        self.assertEqual(self.state_bytes("t-main"), before)
        self.assertEqual(writer_guard.inspect(self.canonical()),
                         guard_before)
        # 回 active 后照常取得（幂等放行）
        task.set_status(self.repo, "t-main", "active")
        st = task.reserve(self.repo, "t-main", 1)
        self.assertEqual(st["batches"][0]["reservation"], "reserved")

    def test_mark_submit_stale_prelock_rejected_in_lock(self):
        """H1：mark_submit 的锁外预检读到陈旧快照（批次还是 reserved），
        盘上批次已被并发释放 → 锁内复核拒绝（点名 mark_submit）；盘上
        批次保持 released / not_submitted，绝不写出 released + unknown
        的孤岛状态（state 的逐批不变量兜底同一断言）。"""
        self.start()
        self.make_batch()
        task.reserve(self.repo, "t-main", 1)
        stale = copy.deepcopy(state.load_state(self.repo, "t-main"))
        task.release_reservation(self.repo, "t-main", 1)
        on_disk = state.load_state(self.repo, "t-main")
        self.assertEqual(on_disk["batches"][0]["reservation"], "released")
        with mock.patch.object(task, "_load_task_state",
                               return_value=stale):
            with self.assertRaises(ValueError) as cm:
                task.mark_submit(self.repo, "t-main", 1, "unknown")
        self.assertIn("mark_submit", str(cm.exception))
        after = state.load_state(self.repo, "t-main")
        self.assertEqual(after["batches"][0]["reservation"], "released")
        self.assertEqual(after["batches"][0]["submit"], "not_submitted")

    def test_release_reserve_interleave_guard_reacquired_in_lock(self):
        """H2 交错：A（release_reservation）的守卫释放在其状态事务的
        after_commit 钩子里进行，B（reserve 批次 2）恰在 A 释放守卫之
        前完成锁外预取——批次 2 记成 reserved 时守卫已被人清掉，旧代
        码就落在这里；新代码在锁内确认守卫归属（_ensure_guard_held）
        ：被并发的释放清掉就在锁内补取，reserved 落盘时守卫必归本任务。

        确定性时序（threading.Event + 真实文件锁，零 sleep）：
          1. A 进入钩子（已提交批次 1 为 released、仍持状态锁）→ 事件
             a_enter；
          2. 测试等 a_enter 后起 B：B 锁外预取守卫（守卫仍归 t-main，
             重入幂等成功）→ 事件 b_acquired；
          3. 测试等 b_acquired 后放行 A（事件 a_go）：release_at 真正
             释放守卫 → 钩子返回 → A 释放状态锁；
          4. B 取到状态锁：锁内确认发现守卫已不在 → 补取 → 批次 2 置
             reserved。
        """
        self.start()
        self.make_batch(nodes=("b1",))     # batch 1
        self.make_batch(nodes=("b2",))     # batch 2
        task.reserve(self.repo, "t-main", 1)

        a_enter = threading.Event()
        a_go = threading.Event()
        b_acquired = threading.Event()
        real_release_at = writer_guard.release_at
        real_acquire_helper = task._acquire_writer_guard

        def slow_release_at(root, tid):
            a_enter.set()
            self.assertTrue(
                a_go.wait(EVENT_TIMEOUT),
                "测试未在时限内放行 A（release_at 卡住）")
            return real_release_at(root, tid)

        def spy_acquire(root, tid, ledger_root):
            outcome = real_acquire_helper(root, tid, ledger_root)
            b_acquired.set()
            return outcome

        errors = []

        def run_a():
            try:
                with mock.patch.object(writer_guard, "release_at",
                                       slow_release_at):
                    task.release_reservation(self.repo, "t-main", 1)
            except Exception as exc:  # pragma: no cover - 失败上报用
                errors.append(("a", exc))

        def run_b():
            try:
                with mock.patch.object(task, "_acquire_writer_guard",
                                       spy_acquire):
                    task.reserve(self.repo, "t-main", 2)
            except Exception as exc:  # pragma: no cover - 失败上报用
                errors.append(("b", exc))

        thread_a = threading.Thread(target=run_a)
        thread_a.start()
        self.assertTrue(a_enter.wait(EVENT_TIMEOUT),
                        "A 未在时限内进入守卫释放钩子")
        thread_b = threading.Thread(target=run_b)
        thread_b.start()
        self.assertTrue(b_acquired.wait(EVENT_TIMEOUT),
                        "B 未在时限内完成锁外预取守卫")
        # B 已完成锁外预取；此刻放 A：守卫被 A 清掉后 B 才进锁
        a_go.set()
        for thread in (thread_a, thread_b):
            thread.join(THREAD_JOIN_TIMEOUT)
            self.assertFalse(
                thread.is_alive(),
                "线程在 %.0f 秒内未结束（疑似状态锁死锁）"
                % THREAD_JOIN_TIMEOUT)
        self.assertEqual(errors, [])
        st = state.load_state(self.repo, "t-main")
        self.assertEqual(st["batches"][0]["reservation"], "released")
        self.assertEqual(st["batches"][1]["reservation"], "reserved")
        self.assertEqual(
            writer_guard.inspect(self.canonical())["task_id"], "t-main")

    def test_reserve_compensation_decided_from_committed_state(self):
        """H3：守卫早被本任务持有（批次 1 reserved），reserve 另一批次
        在锁内复核失败时，补偿不再问「守卫是否本次新建」——它在锁内读
        已提交状态：批次 1 仍 reserved → 守卫不动。writer_guard.inspect
        被打补丁返回 None（旧代码会据 prior=None 判定「本次新建」而把
        本任务自己的守卫释放掉）也不再影响结果。预检喂陈旧快照（补丁
        包住 _load_task_state），让活预约拒绝在锁内而非锁外浮出——补
        偿路径才真正被执行。"""
        self.start()
        self.make_batch(nodes=("b1",))
        self.make_batch(nodes=("b2",))
        snapshot = copy.deepcopy(state.load_state(self.repo, "t-main"))
        st = task.reserve(self.repo, "t-main", 1)
        self.assertEqual(st["batches"][0]["reservation"], "reserved")
        self.assertEqual(
            writer_guard.inspect(self.canonical())["task_id"], "t-main")
        with mock.patch.object(writer_guard, "inspect", return_value=None), \
                mock.patch.object(task, "_load_task_state",
                                  return_value=snapshot):
            with self.assertRaises(ValueError) as cm:
                task.reserve(self.repo, "t-main", 2)
        self.assertIn("while batch 1 holds", str(cm.exception))
        # 补偿依已提交状态判定：批次 1 仍 reserved → 守卫不动
        self.assertEqual(
            writer_guard.inspect(self.canonical())["task_id"], "t-main")
        st = state.load_state(self.repo, "t-main")
        self.assertEqual(st["batches"][0]["reservation"], "reserved")
        self.assertEqual(st["batches"][1]["reservation"], "none")


class TestBindRun(GitTaskCase):

    def test_bind_requires_reservation(self):
        self.start()
        self.make_batch()
        before = self.state_bytes("t-main")
        with self.assertRaises(ValueError) as cm:
            task.bind_run(self.repo, "t-main", 1, "run-1")
        self.assertIn("without a reservation", str(cm.exception))
        self.assertIn("reserve", str(cm.exception))
        self.assertEqual(self.state_bytes("t-main"), before)
        self.assertEqual(self.journal_names(),
                         ["task_started", "batch_compiled"])

    def test_bind_run_success_shape_and_event(self):
        self.start()
        self.make_batch()
        task.reserve(self.repo, "t-main", 1)
        st = task.bind_run(self.repo, "t-main", 1, "run-1")
        batch = st["batches"][0]
        self.assertEqual(batch["submit"], "accepted")
        run = batch["run"]
        self.assertEqual(sorted(run.keys()),
                         sorted(("run_id", "bound_at", "state",
                                 "stop_reason", "source", "observed_at",
                                 "blocks")))
        self.assertEqual(run["run_id"], "run-1")
        self.assertEqual(run["state"], "running")
        self.assertIsNone(run["stop_reason"])
        self.assertEqual(run["source"], "agent_attested")
        self.assertEqual(run["blocks"], {})
        self.assertEqual(self.journal_names()[-1], "run_bound")
        event = journal.tail_events(self.repo, "t-main",
                                    event="run_bound")[0]
        self.assertEqual(event["batch"], 1)
        self.assertEqual(event["run_id"], "run-1")

    def test_bind_run_idempotent(self):
        self.start()
        self.make_batch()
        task.reserve(self.repo, "t-main", 1)
        first = task.bind_run(self.repo, "t-main", 1, "run-1")
        bound_at = first["batches"][0]["run"]["bound_at"]
        second = task.bind_run(self.repo, "t-main", 1, "run-1")
        self.assertEqual(second["batches"][0]["run"]["bound_at"], bound_at)
        # 幂等重放不落新事件
        self.assertEqual(self.journal_names().count("run_bound"), 1)

    def test_bind_run_id_conflict_across_batches(self):
        self.start()
        self.run_batch(nodes=("b1",), run_id="run-1",
                       run_state="completed")
        self.make_batch(nodes=("b2",), number=2)
        task.reserve(self.repo, "t-main", 2)
        with self.assertRaises(ValueError) as cm:
            task.bind_run(self.repo, "t-main", 2, "run-1")
        self.assertIn("already bound to batch 1", str(cm.exception))

    def test_bind_in_flight_replacement_gates(self):
        self.start()
        self.make_batch()
        task.reserve(self.repo, "t-main", 1)
        task.bind_run(self.repo, "t-main", 1, "run-1")
        before = self.state_bytes("t-main")
        # 在途 run 不可替换
        with self.assertRaises(ValueError) as cm:
            task.bind_run(self.repo, "t-main", 1, "run-1b")
        self.assertIn("in flight", str(cm.exception))
        self.assertEqual(self.state_bytes("t-main"), before)
        # 记到终态后可替换（AmendWorkflow 修订情形）
        task.record_result(self.repo, "t-main", 1, "run-1", "stopped",
                           stop_reason="user")
        st = task.bind_run(self.repo, "t-main", 1, "run-1b")
        run = st["batches"][0]["run"]
        self.assertEqual(run["run_id"], "run-1b")
        self.assertEqual(run["state"], "running")

    def test_bind_run_shape_and_missing_gates(self):
        self.start()
        self.make_batch()
        task.reserve(self.repo, "t-main", 1)
        for bad_run_id in ("", None, 42):
            with self.assertRaises(ValueError):
                task.bind_run(self.repo, "t-main", 1, bad_run_id)
        with self.assertRaises(ValueError):
            task.bind_run(self.repo, "t-main", 99, "run-9")
        with self.assertRaises(ValueError):
            task.bind_run(self.repo, "t-main", True, "run-9")
        task.complete(self.repo, "t-main")
        writer_guard.release(self.canonical(), "t-main")

    def test_bind_run_terminal_freeze(self):
        self.start()
        self.make_batch()
        task.reserve(self.repo, "t-main", 1)
        task.complete(self.repo, "t-main")
        writer_guard.release(self.canonical(), "t-main")
        with self.assertRaises(ValueError) as cm:
            task.bind_run(self.repo, "t-main", 1, "run-9")
        self.assertIn("terminal state", str(cm.exception))


class TestRecordResult(GitTaskCase):

    def setUp(self):
        GitTaskCase.setUp(self)
        # 公共前置：一批已绑定 run-1（在途）
        self.start()
        self.make_batch()
        task.reserve(self.repo, "t-main", 1)
        task.bind_run(self.repo, "t-main", 1, "run-1")

    def test_record_result_updates_facts_and_event(self):
        blocks = {"b1": {"status": "complete", "gate": "passed"}}
        st = task.record_result(self.repo, "t-main", 1, "run-1",
                                "completed", source="host_observed",
                                blocks=blocks)
        run = st["batches"][0]["run"]
        self.assertEqual(run["state"], "completed")
        self.assertEqual(run["source"], "host_observed")
        self.assertIsNone(run["stop_reason"])
        self.assertEqual(run["blocks"], blocks)
        event = journal.tail_events(self.repo, "t-main",
                                    event="run_recorded")[0]
        self.assertEqual(event["state"], "completed")
        self.assertEqual(event["source"], "host_observed")
        self.assertEqual(event["stop_reason"], None)
        # 在途清零后验收放行
        task.record_validation(self.repo, "t-main", "passed")

    def test_record_result_run_mismatch(self):
        for wrong in ("run-x",):
            with self.assertRaises(ValueError) as cm:
                task.record_result(self.repo, "t-main", 1, wrong,
                                   "completed")
            self.assertIn("no bound run", str(cm.exception))
        with self.assertRaises(ValueError):
            task.record_result(self.repo, "t-main", 2, "run-1", "completed")

    def test_record_result_vocabulary_gates(self):
        with self.assertRaises(ValueError):
            task.record_result(self.repo, "t-main", 1, "run-1", "done")
        with self.assertRaises(ValueError):
            task.record_result(self.repo, "t-main", 1, "run-1", "stopped")
        with self.assertRaises(ValueError):
            task.record_result(self.repo, "t-main", 1, "run-1", "running",
                               stop_reason="user")
        with self.assertRaises(ValueError):
            task.record_result(self.repo, "t-main", 1, "run-1", "completed",
                               source="magic")
        with self.assertRaises(ValueError):
            task.record_result(self.repo, "t-main", 1, "run-1", "unknown",
                               source="host_observed")
        with self.assertRaises(ValueError):
            task.record_result(self.repo, "t-main", 1, "run-1", "completed",
                               source="unknown")
        st = state.load_state(self.repo, "t-main")
        self.assertEqual(st["batches"][0]["run"]["state"], "running")

    def test_record_result_blocks_gates_and_replace(self):
        blocks = {"b1": {"status": "complete", "gate": "passed"}}
        st = task.record_result(self.repo, "t-main", 1, "run-1",
                                "completed", blocks=blocks)
        # 未知键拒绝
        with self.assertRaises(ValueError) as cm:
            task.record_result(self.repo, "t-main", 1, "run-1", "running",
                               blocks={"ghost": {"status": "complete",
                                                 "gate": "passed"}})
        self.assertIn("does not belong to batch 1", str(cm.exception))
        # 形状 / 词汇拒绝
        for bad in ({"b1": {"status": "complete"}},
                    {"b1": {"status": "done", "gate": "passed"}},
                    {"b1": {"status": "complete", "gate": "maybe"}},
                    {"b1": "complete"}):
            with self.assertRaises(ValueError):

                task.record_result(self.repo, "t-main", 1, "run-1",
                                   "completed", blocks=bad)
        # 给出即整体替换（旧键消失）
        replaced = {"b1": {"status": "partial", "gate": "failed"}}
        st = task.record_result(self.repo, "t-main", 1, "run-1", "running",
                                blocks=replaced)
        self.assertEqual(st["batches"][0]["run"]["blocks"], replaced)
        task.record_result(self.repo, "t-main", 1, "run-1", "completed",
                           blocks={"b1": {"status": "complete",
                                          "gate": "passed"}})
        task.record_validation(self.repo, "t-main", "passed")


class TestRequestCancel(GitTaskCase):

    def test_request_cancel_records_and_idempotent(self):
        self.start()
        self.make_batch()
        task.reserve(self.repo, "t-main", 1)
        outcome = task.request_cancel(self.repo, "t-main")
        st = outcome["state"]
        self.assertEqual(st["status"], "active")
        self.assertEqual(st["cancel"]["confirmed_at"], None)
        self.assertTrue(st["cancel"]["requested_at"])
        self.assertEqual(
            [b["batch"] for b in outcome["in_flight"]], [])
        self.assertEqual(self.journal_names()[-1], "cancel_requested")
        # 幂等：第二次不改 requested_at、不落新事件
        requested_at = st["cancel"]["requested_at"]
        outcome2 = task.request_cancel(self.repo, "t-main")
        self.assertEqual(outcome2["state"]["cancel"]["requested_at"],
                         requested_at)
        self.assertEqual(self.journal_names().count("cancel_requested"), 1)

    def test_request_cancel_reports_in_flight(self):
        self.start()
        self.run_batch(run_id="run-1", run_state="running")
        outcome = task.request_cancel(self.repo, "t-main")
        self.assertEqual([b["batch"] for b in outcome["in_flight"]], [1])
        st = state.load_state(self.repo, "t-main")
        self.assertEqual(st["status"], "active")
        task.record_result(self.repo, "t-main", 1, "run-1", "completed")
        task.cancel(self.repo, "t-main")

    def test_request_cancel_terminal_rejected(self):
        self.start(task_id="t-term")
        task.complete(self.repo, "t-term")
        with self.assertRaises(ValueError):
            task.request_cancel(self.repo, "t-term")


class TestRecordValidation(GitTaskCase):

    def test_validation_requires_run(self):
        self.start()
        self.make_batch()
        before = self.state_bytes("t-main")
        with self.assertRaises(ValueError) as cm:
            task.record_validation(self.repo, "t-main", "passed")
        self.assertIn("no batch with a bound run", str(cm.exception))
        self.assertEqual(self.state_bytes("t-main"), before)
        self.assertEqual(self.journal_names(),
                         ["task_started", "batch_compiled"])

    def test_validation_in_flight_rejected(self):
        self.start()
        self.run_batch(run_id="run-1", run_state="running")
        before = self.state_bytes("t-main")
        with self.assertRaises(ValueError) as cm:
            task.record_validation(self.repo, "t-main", "passed")
        self.assertIn("still has a run in flight", str(cm.exception))
        self.assertIn("run-1", str(cm.exception))
        self.assertEqual(self.state_bytes("t-main"), before)

    def test_validation_passed_with_in_scope_change(self):
        self.start()
        self.run_batch(run_id="run-1", run_state="completed")
        self.write("src/b1.py", b"print('b1')\n")
        st = task.record_validation(self.repo, "t-main", "passed",
                                    checks=[{"command": "python3 -m unittest",
                                             "exit_code": 0, "note": None}],
                                    summary="ok")
        validation = st["validation"]
        self.assertEqual(sorted(validation.keys()),
                         sorted(("status", "delivery", "checks", "evidence",
                                 "batches", "summary", "recorded_at")))
        self.assertEqual(validation["status"], "passed")
        self.assertEqual(validation["batches"], [1])
        self.assertEqual(validation["evidence"], "run")
        self.assertEqual(validation["summary"], "ok")
        # delivery = 一次真实观测
        self.assertIn("head", validation["delivery"])
        self.assertTrue(validation["delivery"]["observed_at"])
        # 顶层 delivery 同步为同一份观测
        self.assertEqual(st["delivery"], validation["delivery"])
        event = journal.tail_events(self.repo, "t-main",
                                    event="validation_recorded")[0]
        self.assertEqual(event["status"], "passed")
        self.assertEqual(event["batches"], [1])
        self.assertEqual(event["evidence"], "run")

    def test_validation_out_of_scope_rejected_for_passed(self):
        self.start()
        self.run_batch(run_id="run-1", run_state="completed")
        self.write("rogue.txt", b"out of scope\n")
        before = self.state_bytes("t-main")
        with self.assertRaises(ValueError) as cm:
            task.record_validation(self.repo, "t-main", "passed")
        self.assertIn("outside the task's ownership scopes", str(cm.exception))
        self.assertIn("rogue.txt", str(cm.exception))
        self.assertEqual(self.state_bytes("t-main"), before)
        # failed 不受范围检查阻挡
        st = task.record_validation(self.repo, "t-main", "failed",
                                    evidence="not_run")
        self.assertEqual(st["validation"]["status"], "failed")
        self.assertEqual(st["validation"]["evidence"], "not_run")

    def test_validation_committed_out_of_scope_rejected(self):
        self.start()
        self.run_batch(run_id="run-1", run_state="completed")
        self.write("rogue.txt", b"committed rogue\n")
        run_git(self.repo, "add", ".")
        run_git(self.repo, "commit", "-m", "rogue")
        with self.assertRaises(ValueError) as cm:
            task.record_validation(self.repo, "t-main", "passed")
        self.assertIn("rogue.txt", str(cm.exception))

    def test_validation_dirty_baseline_exempt(self):
        self.write("rogue.txt", b"pre-existing rogue\n")
        self.start()
        self.run_batch(run_id="run-1", run_state="completed")
        # 既有改动保持原样 → pre_existing 豁免 → passed 放行
        st = task.record_validation(self.repo, "t-main", "passed")
        self.assertEqual(st["validation"]["status"], "passed")

    def test_validation_dirty_baseline_change_not_exempt(self):
        self.write("rogue.txt", b"pre-existing rogue\n")
        self.start()
        self.run_batch(run_id="run-1", run_state="completed")
        # 既有改动在启动后被修改 → 不再豁免 → out_of_scope → passed 拒绝
        self.write("rogue.txt", b"changed after start\n")
        with self.assertRaises(ValueError) as cm:
            task.record_validation(self.repo, "t-main", "passed")
        self.assertIn("rogue.txt", str(cm.exception))

    def test_validation_shape_gates(self):
        self.start()
        self.run_batch(run_id="run-1", run_state="completed")
        before = self.state_bytes("t-main")
        with self.assertRaises(ValueError):
            task.record_validation(self.repo, "t-main", "skipped")
        with self.assertRaises(ValueError):
            task.record_validation(self.repo, "t-main", "passed",
                                   evidence="magic")
        with self.assertRaises(ValueError):
            task.record_validation(self.repo, "t-main", "passed",
                                   checks="not-a-list")
        for bad_checks in (
                [{"command": "", "exit_code": 0, "note": None}],
                [{"command": "ls", "exit_code": True, "note": None}],
                [{"command": "ls", "exit_code": 0, "note": 1}],
                [{"command": "ls", "exit_code": 0}],
                [{"command": "ls", "exit_code": 0, "note": None, "extra": 1}],
        ):
            with self.assertRaises(ValueError):
                task.record_validation(self.repo, "t-main", "passed",
                                       checks=bad_checks)
        self.assertEqual(self.state_bytes("t-main"), before)

    def test_validation_completed_run_without_results_rejected(self):
        """passed 新闸一：completed 的 run 没登记块结果 → 拒绝（点名批
        号与 run_id）；failed 的 run 不要求块结果。"""
        self.start()
        self.make_batch()
        task.reserve(self.repo, "t-main", 1)
        task.bind_run(self.repo, "t-main", 1, "run-1")
        task.record_result(self.repo, "t-main", 1, "run-1", "completed")
        with self.assertRaises(ValueError) as cm:
            task.record_validation(self.repo, "t-main", "passed")
        self.assertIn("batch 1's run 'run-1' completed without",
                      str(cm.exception))
        self.assertIn("--blocks", str(cm.exception))
        # errored 的 run 不要求块结果（非 completed 状态的验收照常可记）
        task.record_result(self.repo, "t-main", 1, "run-1", "errored")
        st = task.record_validation(self.repo, "t-main", "failed")
        self.assertEqual(st["validation"]["status"], "failed")

    def test_validation_blocks_not_passed_rejected(self):
        """passed 新闸二：块结果里有未成功块 → 拒绝并逐块点名；从未上
        报的块写 status=None gate=None。"""
        self.start()
        self.make_batch(nodes=("b1", "b2"))
        task.reserve(self.repo, "t-main", 1)
        task.bind_run(self.repo, "t-main", 1, "run-1")
        task.record_result(
            self.repo, "t-main", 1, "run-1", "completed",
            blocks={"b1": {"status": "complete", "gate": "passed"},
                    "b2": {"status": "partial", "gate": "failed"}})
        with self.assertRaises(ValueError) as cm:
            task.record_validation(self.repo, "t-main", "passed")
        self.assertIn("b2: status=partial gate=failed", str(cm.exception))
        # 从未上报的块（b3 在后续批次声明）→ status=None gate=None 点名
        self.make_batch(nodes=("b3",), number=2)
        task.reserve(self.repo, "t-main", 2)
        task.bind_run(self.repo, "t-main", 2, "run-2")
        task.record_result(
            self.repo, "t-main", 2, "run-2", "completed",
            blocks={"b3": {"status": "failed", "gate": "error"}})
        with self.assertRaises(ValueError) as cm2:
            task.record_validation(self.repo, "t-main", "passed")
        self.assertIn("b2: status=partial gate=failed", str(cm2.exception))
        self.assertIn("b3: status=failed gate=error", str(cm2.exception))

    def test_validation_not_run_evidence_rejected(self):
        """passed 新闸三 a：evidence=not_run 不能配 passed。"""
        self.start()
        self.run_batch(run_id="run-1", run_state="completed")
        with self.assertRaises(ValueError) as cm:
            task.record_validation(self.repo, "t-main", "passed",
                                   evidence="not_run")
        self.assertIn("not_run", str(cm.exception))

    def test_validation_static_only_gated(self):
        """passed 新闸三 b：static_only 只在 allow_real_execution 为假
        或被覆盖批次里所有块都没有 gate 时允许。"""
        # 块声明了 gate → static_only 拒绝（点名声明 gate 的块）
        node = self.node("b1")
        node["gate"] = ["python3", "-m", "unittest"]
        self.start()
        task.record_batch(self.repo, "t-main", [node],
                          self.script_for("t-main", 1))
        task.reserve(self.repo, "t-main", 1)
        task.bind_run(self.repo, "t-main", 1, "run-1")
        task.record_result(
            self.repo, "t-main", 1, "run-1", "completed",
            blocks={"b1": {"status": "complete", "gate": "passed"}})
        with self.assertRaises(ValueError) as cm:
            task.record_validation(self.repo, "t-main", "passed",
                                   evidence="static_only")
        self.assertIn("static_only", str(cm.exception))
        self.assertIn("b1", str(cm.exception))
        # 收尾 t-main 释放写者守卫（同一仓库只能有一个任务持预约）
        task.cancel(self.repo, "t-main")
        # 块没有 gate → static_only 放行
        self.start(task_id="t-nogate")
        self.make_batch(task_id="t-nogate", nodes=("b1",))
        task.reserve(self.repo, "t-nogate", 1)
        task.bind_run(self.repo, "t-nogate", 1, "run-1")
        task.record_result(
            self.repo, "t-nogate", 1, "run-1", "completed",
            blocks={"b1": {"status": "complete", "gate": "passed"}})
        st = task.record_validation(self.repo, "t-nogate", "passed",
                                    evidence="static_only")
        self.assertEqual(st["validation"]["evidence"], "static_only")
        # 收尾 t-nogate 释放写者守卫
        task.cancel(self.repo, "t-nogate")
        # allow_real_execution=False → 即使有 gate 也放行
        self.start(task_id="t-noreal",
                   policy=valid_policy(allow_real_execution=False))
        self.make_batch(task_id="t-noreal", nodes=("b1",))
        task.reserve(self.repo, "t-noreal", 1)
        task.bind_run(self.repo, "t-noreal", 1, "run-1")
        task.record_result(
            self.repo, "t-noreal", 1, "run-1", "completed",
            blocks={"b1": {"status": "complete", "gate": "passed"}})
        st = task.record_validation(self.repo, "t-noreal", "passed",
                                    evidence="static_only")
        self.assertEqual(st["validation"]["evidence"], "static_only")

    def test_validation_skipped_dependency_then_fix_passes(self):
        """块在早期批次 skipped_dependency、在后续修复批次 complete →
        block_results 取最大批次的条目 → passed 可通过。"""
        self.start()
        self.make_batch(nodes=("b1", "b2"))
        task.reserve(self.repo, "t-main", 1)
        task.bind_run(self.repo, "t-main", 1, "run-1")
        task.record_result(
            self.repo, "t-main", 1, "run-1", "completed",
            blocks={"b1": {"status": "complete", "gate": "passed"},
                    "b2": {"status": "skipped_dependency",
                           "gate": "not_applicable"}})
        self.make_batch(nodes=("b2",), number=2, kind="fix")
        task.reserve(self.repo, "t-main", 2)
        task.bind_run(self.repo, "t-main", 2, "run-2")
        task.record_result(
            self.repo, "t-main", 2, "run-2", "completed",
            blocks={"b2": {"status": "complete", "gate": "passed"}})
        st = task.record_validation(self.repo, "t-main", "passed")
        self.assertEqual(st["validation"]["status"], "passed")

    def test_validation_stale_downstream_rejected_for_passed(self):
        """passed 新闸四：上游在下游最后一次交付之后又被修复（修复批
        只含上游）→ passed 拒绝（逐边点名 a -> b）；failed 不受限。"""
        self.start()
        task.record_batch(
            self.repo, "t-main",
            [self.node("a"), self.node("b", deps=("a",))],
            self.script_for("t-main", 1))
        task.reserve(self.repo, "t-main", 1)
        task.bind_run(self.repo, "t-main", 1, "run-1")
        task.record_result(
            self.repo, "t-main", 1, "run-1", "completed",
            blocks={"a": {"status": "complete", "gate": "passed"},
                    "b": {"status": "complete", "gate": "passed"}})
        # 修复批只含上游 a：a 的最新批号 > b → stale 边 (a, b)
        task.record_batch(self.repo, "t-main", [self.node("a")],
                          self.script_for("t-main", 2), kind="fix")
        task.reserve(self.repo, "t-main", 2)
        task.bind_run(self.repo, "t-main", 2, "run-2")
        task.record_result(
            self.repo, "t-main", 2, "run-2", "completed",
            blocks={"a": {"status": "complete", "gate": "passed"}})
        with self.assertRaises(ValueError) as blocks_arg:
            task.record_validation(self.repo, "t-main", "passed")
        self.assertIn("stale downstream edge", str(blocks_arg.exception))
        self.assertIn("a -> b", str(blocks_arg.exception))
        # failed 不受限
        st = task.record_validation(self.repo, "t-main", "failed",
                                    evidence="not_run")
        self.assertEqual(st["validation"]["status"], "failed")

    def test_validation_terminal_and_missing(self):
        self.start(task_id="t-term")
        self.run_batch(task_id="t-term", run_id="run-1",
                       run_state="completed")
        task.complete(self.repo, "t-term")
        with self.assertRaises(ValueError) as cm:
            task.record_validation(self.repo, "t-term", "passed")
        self.assertIn("terminal state", str(cm.exception))
        with self.assertRaises(ValueError):
            task.record_validation(self.repo, "ghost", "passed")


class TestRecordReview(GitTaskCase):

    def test_review_requires_passed_validation(self):
        self.start()
        self.make_batch()
        # 无验收记录 → 顺序闸一
        with self.assertRaises(ValueError) as cm:
            task.record_review(self.repo, "t-main", "glm-reviewer", "ship")
        self.assertIn("no validation record", str(cm.exception))
        # 验收 failed → 顺序闸一 b
        self.run_batch(run_id="run-1", run_state="completed")
        task.record_validation(self.repo, "t-main", "failed",
                               evidence="not_run")
        with self.assertRaises(ValueError) as cm2:
            task.record_review(
                self.repo, "t-main", "glm-reviewer", "ship")
        self.assertIn("requires a passed validation", str(cm2.exception))

    def test_review_stale_after_new_run(self):
        self.start()
        self.validated_task()
        # 验收后又有新 run（在途）→ 顺序闸二（点名批次）
        self.make_batch(nodes=("b2",), number=2)
        task.reserve(self.repo, "t-main", 2)
        task.bind_run(self.repo, "t-main", 2, "run-2")
        with self.assertRaises(ValueError) as cm:
            task.record_review(self.repo, "t-main", "glm-reviewer", "ship")
        self.assertIn("missing from the validation record or still in",
                      str(cm.exception))
        self.assertIn("2", str(cm.exception))
        # 记到终态后仍拒绝：带 run 但不在 validation.batches 里
        task.record_result(
            self.repo, "t-main", 2, "run-2", "completed",
            blocks={"b2": {"status": "complete", "gate": "passed"}})
        with self.assertRaises(ValueError) as cm2:
            task.record_review(self.repo, "t-main", "glm-reviewer", "ship")
        self.assertIn("missing from the validation record or still in",
                      str(cm2.exception))
        # 重新验收（batches=[1,2]）后放行
        task.record_validation(self.repo, "t-main", "passed")
        st = task.record_review(self.repo, "t-main", "glm-reviewer", "ship")
        self.assertEqual(st["review"]["verdict"], "ship")

    def test_review_fix_first_counting_and_cap_park(self):
        """fix-first 计数与上限停泊（含新闸：同一交付不得审两次）。
        fix-first 之后对同一交付登记 ship / pending → 拒绝（消息含
        same delivery），fix_rounds 不变；同一裁决重复登记仍幂等；交
        付变化（owned 文件改动 + 重新验收）后才能登记新裁决与继续计
        数；上限命中停泊 waiting_user。"""
        self.start()
        self.validated_task()
        s1 = task.record_review(self.repo, "t-main", "glm-reviewer",
                                "fix-first", max_fix_rounds=2)
        self.assertEqual(s1["fix_rounds"], 1)
        self.assertEqual(s1["review"]["round"], 0)
        # 同一裁决重复登记：幂等返回（fix_rounds 不动、零新事件）
        s1b = task.record_review(self.repo, "t-main", "glm-reviewer",
                                 "fix-first", max_fix_rounds=2)
        self.assertEqual(s1b["review"], s1["review"])
        self.assertEqual(self.journal_names().count("review_recorded"), 1)
        # 同一交付登记别的裁决 → 拒绝（没有新实施不得重复审同一交付）
        for verdict in ("ship", "pending"):
            with self.assertRaises(ValueError) as cm:
                task.record_review(self.repo, "t-main", "glm-reviewer",
                                   verdict, max_fix_rounds=2)
            self.assertIn("same delivery", str(cm.exception))
        st = state.load_state(self.repo, "t-main")
        self.assertEqual(st["fix_rounds"], 1)
        # 交付变化（owned 文件改动 + 重新验收）→ ship 成功、
        # fix_rounds 仍为 1（ship 不消耗修复轮）
        self.write("src/b1.py", b"fixed content\n")
        task.record_validation(self.repo, "t-main", "passed")
        s2 = task.record_review(self.repo, "t-main", "glm-reviewer",
                                "ship", max_fix_rounds=2)
        self.assertEqual(s2["review"]["verdict"], "ship")
        self.assertEqual(s2["fix_rounds"], 1)
        # 重新验收后 fix-first 加一（又一次交付变化）
        self.write("src/b1.py", b"second fix\n")
        task.record_validation(self.repo, "t-main", "passed")
        s3 = task.record_review(self.repo, "t-main", "glm-reviewer",
                                "fix-first", max_fix_rounds=2)
        self.assertEqual(s3["fix_rounds"], 2)
        # 交付又变、重新验收 → 上限命中：不记录评审，任务停泊
        # waiting_user（交付变了才不算重复登记）
        self.write("src/b1.py", b"fixed content 2\n")
        task.record_validation(self.repo, "t-main", "passed")
        with self.assertRaises(ValueError) as cm:
            task.record_review(self.repo, "t-main", "glm-reviewer",
                               "fix-first", max_fix_rounds=2)
        self.assertIn("fix round cap (2) reached", str(cm.exception))
        self.assertIn("parked in waiting_user", str(cm.exception))
        self.assertIn("--extra-round", str(cm.exception))
        st = state.load_state(self.repo, "t-main")
        self.assertEqual(st["status"], "waiting_user")
        self.assertEqual(st["fix_rounds"], 2)
        # 停泊恰好落一次 waiting_user 事件
        self.assertEqual(self.journal_names().count("waiting_user"), 1)

    def test_review_same_delivery_gate_before_cap_park(self):
        """闸序：同一交付闸在修复轮上限预检之前——fix-first 之后交付
        未变时，即使 cap=max_fix_rounds=0（再记 fix-first 必停泊），登
        记别的裁决也是「同一交付」拒绝（不误停泊、不误报上限）。"""
        self.start()
        self.validated_task()
        task.record_review(self.repo, "t-main", "glm-reviewer",
                           "fix-first", max_fix_rounds=2)
        self.assertEqual(
            state.load_state(self.repo, "t-main")["status"], "active")
        # max_fix_rounds=0：fix_rounds=1 时再记 fix 语义裁决必命中上
        # 限；但 ship 与既有裁决不同且交付未变 → 同一交付闸先拒绝
        with self.assertRaises(ValueError) as cm:
            task.record_review(self.repo, "t-main", "glm-reviewer",
                               "ship", max_fix_rounds=0)
        self.assertIn("same delivery", str(cm.exception))
        self.assertEqual(
            state.load_state(self.repo, "t-main")["status"], "active")

    def test_review_round_and_event_payload(self):
        """rethink 与 fix-first 同样加一（重做也消耗预算）；round 取
        裁决前 fix_rounds；事件 payload 逐字锚定。裁决之间的重新验收
        必须伴随交付变化（改 owned 文件）——同一交付不得审两次。"""
        self.start()
        self.validated_task()
        task.record_review(self.repo, "t-main", "glm-reviewer",
                           "fix-first")
        self.write("src/b1.py", b"fix for rethink\n")
        task.record_validation(self.repo, "t-main", "passed")
        s2 = task.record_review(self.repo, "t-main", "glm-reviewer",
                                "rethink")
        # rethink 与 fix-first 同样加一（重做也消耗预算，不再归零）
        self.assertEqual(s2["fix_rounds"], 2)
        self.assertEqual(s2["review"]["round"], 1)
        review_events = journal.tail_events(self.repo, "t-main",
                                            event="review_recorded")
        self.assertEqual([e["round"] for e in review_events], [0, 1])
        self.assertEqual(review_events[0]["reviewer"], "glm-reviewer")
        self.assertEqual(review_events[0]["verdict"], "fix-first")

    def test_review_pending_dispatch_and_shape(self):
        self.start()
        self.validated_task()
        st = task.record_review(self.repo, "t-main", "glm-reviewer",
                                "pending", dispatch_agent="agent-7")
        review = st["review"]
        self.assertEqual(sorted(review.keys()),
                         sorted(("reviewer", "verdict", "delivery",
                                 "findings", "round", "dispatch",
                                 "recorded_at")))
        self.assertEqual(review["verdict"], "pending")
        self.assertIsNone(review["findings"])
        self.assertEqual(review["round"], 0)
        self.assertEqual(review["dispatch"],
                         {"agent_id": "agent-7", "state": "dispatched"})
        self.assertEqual(st["fix_rounds"], 0)
        self.assertEqual(st["status"], "active")
        # pending + findings 拒绝
        with self.assertRaises(ValueError) as cm:
            task.record_review(self.repo, "t-main", "glm-reviewer",
                               "pending", findings="no findings on pending")
        self.assertIn("records no findings", str(cm.exception))
        # ship 覆盖 pending；dispatch.state 回 none
        st2 = task.record_review(self.repo, "t-main", "glm-reviewer",
                                 "ship")
        self.assertEqual(st2["review"]["dispatch"]["state"], "none")
        self.assertIsNone(st2["review"]["findings"])
        # delivery 是验收观测的深拷贝（与 validation.delivery 同值）
        self.assertEqual(st2["review"]["delivery"],
                         st2["validation"]["delivery"])
        # 顶层 delivery 不动
        self.assertEqual(st2["delivery"], st2["validation"]["delivery"])

    def test_review_repeat_same_verdict_idempotent(self):
        """重复登记幂等：同一裁决 + 中间没有新验收（交付一致）→ 直接返
        回当前状态（fix_rounds 不动、recorded_at 不动、零新事件）；对
        四个裁决都成立。"""
        for verdict in ("pending", "ship", "fix-first", "rethink"):
            task_id = "t-idem-" + verdict.replace("-", "")
            self.start(task_id=task_id)
            self.validated_task(task_id)
            first = task.record_review(self.repo, task_id, "glm-reviewer",
                                       verdict, max_fix_rounds=2)
            rounds = [event.get("event")
                      for event in journal.read_events(self.repo, task_id)]
            self.assertEqual(rounds.count("review_recorded"), 1)
            again = task.record_review(self.repo, task_id, "glm-reviewer",
                                       verdict, max_fix_rounds=2)
            # 状态零改动：fix_rounds / review 块原样
            self.assertEqual(again["fix_rounds"], first["fix_rounds"])
            self.assertEqual(again["review"], first["review"])
            rounds = [event.get("event")
                      for event in journal.read_events(self.repo, task_id)]
            self.assertEqual(rounds.count("review_recorded"), 1)
            self.assertEqual(rounds.count("waiting_user"), 0)
            # 复原夹具（写者守卫随终态释放）
            task.complete(self.repo, task_id)

    def test_review_same_verdict_after_new_validation_not_duplicate(self):
        """中间有过新验收（交付真的变了）的同裁决不算重复：照常加一并
        记录。"""
        self.start()
        self.validated_task()
        first = task.record_review(self.repo, "t-main", "glm-reviewer",
                                   "fix-first", max_fix_rounds=3)
        self.assertEqual(first["fix_rounds"], 1)
        # 修复改动 owned 文件 → 重新验收（新交付）→ 同裁决再登记不算重复
        self.write("src/b1.py", b"fix applied\n")
        task.record_validation(self.repo, "t-main", "passed")
        second = task.record_review(self.repo, "t-main", "glm-reviewer",
                                    "fix-first", max_fix_rounds=3)
        self.assertEqual(second["fix_rounds"], 2)
        self.assertEqual(second["review"]["round"], 1)
        events = journal.tail_events(self.repo, "t-main",
                                     event="review_recorded")
        self.assertEqual(len(events), 2)

    def test_review_rethink_cap_parks(self):
        """上限对 rethink 同样停泊（fix_rounds + 1 > max 且无授权）。"""
        self.start()
        self.validated_task()
        with self.assertRaises(ValueError) as cm:
            task.record_review(self.repo, "t-main", "glm-reviewer",
                               "rethink", max_fix_rounds=0)
        self.assertIn("fix round cap (0) reached", str(cm.exception))
        self.assertIn("parked in waiting_user", str(cm.exception))
        st = state.load_state(self.repo, "t-main")
        self.assertEqual(st["status"], "waiting_user")
        self.assertIsNone(st["review"])
        self.assertEqual(st["fix_rounds"], 0)

    def test_review_extra_round_unpark_payload_and_verdict_gate(self):
        """extra_round：跳过上限照常加一并记录；停泊中的任务同一事务
        转回 active；journal payload 带 extra_round: true；对其它裁决
        给出 ValueError。"""
        self.start()
        self.validated_task()
        task.record_review(self.repo, "t-main", "glm-reviewer",
                           "fix-first", max_fix_rounds=2)
        self.write("src/b1.py", b"fix 1\n")
        task.record_validation(self.repo, "t-main", "passed")
        task.record_review(self.repo, "t-main", "glm-reviewer",
                           "fix-first", max_fix_rounds=2)
        self.write("src/b1.py", b"fix 2\n")
        task.record_validation(self.repo, "t-main", "passed")
        with self.assertRaises(ValueError):
            task.record_review(self.repo, "t-main", "glm-reviewer",
                               "fix-first", max_fix_rounds=2)
        self.assertEqual(
            state.load_state(self.repo, "t-main")["status"],
            "waiting_user")
        # 用户明确授权追加一轮：照常记录 + 转回 active + payload 标记
        st = task.record_review(self.repo, "t-main", "glm-reviewer",
                                "fix-first", max_fix_rounds=2,
                                extra_round=True)
        self.assertEqual(st["status"], "active")
        self.assertEqual(st["fix_rounds"], 3)
        self.assertEqual(st["review"]["round"], 2)
        event = journal.tail_events(self.repo, "t-main",
                                    event="review_recorded")[-1]
        self.assertIs(event.get("extra_round"), True)
        # extra_round 对 ship 给出被拒
        with self.assertRaises(ValueError) as cm2:
            task.record_review(self.repo, "t-main", "glm-reviewer",
                               "ship", extra_round=True)
        self.assertIn("extra_round", str(cm2.exception))

    def test_review_pending_interrupted_records_dispatch_state(self):
        """interrupted=True（仅 pending）：dispatch.state 记 interrupted
        （agent_id 保留传入值）；重复登记 interrupted 幂等；非 pending
        给出 interrupted → ValueError。"""
        self.start()
        self.validated_task()
        st = task.record_review(self.repo, "t-main", "glm-reviewer",
                                "pending", dispatch_agent="agent-7",
                                interrupted=True)
        self.assertEqual(st["review"]["dispatch"],
                         {"agent_id": "agent-7",
                          "state": "interrupted"})
        self.assertEqual(self.journal_names().count("review_recorded"), 1)
        # 已是 interrupted 再登记一次 → 幂等（不落新事件）
        again = task.record_review(self.repo, "t-main", "glm-reviewer",
                                   "pending", dispatch_agent="agent-7",
                                   interrupted=True)
        self.assertEqual(again["review"], st["review"])
        self.assertEqual(self.journal_names().count("review_recorded"), 1)
        # 非 pending 给出 interrupted → ValueError
        with self.assertRaises(ValueError) as cm:
            task.record_review(self.repo, "t-main", "glm-reviewer",
                               "ship", interrupted=True)
        self.assertIn("interrupted", str(cm.exception))

    def test_review_interrupted_resumed_by_pending_dispatch(self):
        """被中断的终审重新登记在途：interrupted 记录上再登记 pending
        且给了 dispatch_agent（不带 interrupted）→ 照常写入，dispatch
        回到 {"agent_id": <传入值>, "state": "dispatched"}，第二次
        review_recorded，next_action 回 review_pending。"""
        self.start()
        self.validated_task()
        st = task.record_review(self.repo, "t-main", "glm-reviewer",
                                "pending", dispatch_agent="agent-8",
                                interrupted=True)
        self.assertEqual(st["review"]["dispatch"],
                         {"agent_id": "agent-8",
                          "state": "interrupted"})
        resumed = task.record_review(self.repo, "t-main", "glm-reviewer",
                                     "pending", dispatch_agent="agent-8")
        self.assertEqual(resumed["review"]["dispatch"],
                         {"agent_id": "agent-8", "state": "dispatched"})
        self.assertEqual(self.journal_names().count("review_recorded"), 2)
        self.assertEqual(recovery.next_action(resumed), "review_pending")

    def test_review_interrupted_pending_without_agent_idempotent(self):
        """被中断的记录上 pending 不带 dispatch_agent → 仍是重复登记
        （幂等）：review 原样（dispatch 仍 interrupted）、零新事件。"""
        self.start()
        self.validated_task()
        st = task.record_review(self.repo, "t-main", "glm-reviewer",
                                "pending", dispatch_agent="agent-8",
                                interrupted=True)
        again = task.record_review(self.repo, "t-main", "glm-reviewer",
                                   "pending")
        self.assertEqual(again["review"], st["review"])
        self.assertEqual(self.journal_names().count("review_recorded"), 1)

    def test_review_dispatched_repeat_pending_idempotent(self):
        """已在途（dispatched）的 pending 记录重复登记同一裁决 → 幂等
        （回到 dispatched 后再登记不再写入）：记录原样、零新事件。"""
        self.start()
        self.validated_task()
        st = task.record_review(self.repo, "t-main", "glm-reviewer",
                                "pending", dispatch_agent="agent-8",
                                interrupted=True)
        self.assertEqual(st["review"]["dispatch"],
                         {"agent_id": "agent-8",
                          "state": "interrupted"})
        resumed = task.record_review(self.repo, "t-main", "glm-reviewer",
                                     "pending", dispatch_agent="agent-8")
        self.assertEqual(resumed["review"]["dispatch"],
                         {"agent_id": "agent-8", "state": "dispatched"})
        again = task.record_review(self.repo, "t-main", "glm-reviewer",
                                   "pending", dispatch_agent="agent-8")
        self.assertEqual(again["review"], resumed["review"])
        self.assertEqual(self.journal_names().count("review_recorded"), 2)

    def test_review_shape_gates(self):
        self.start()
        self.validated_task()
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
        for bad in (-1, True, "2", None):
            with self.assertRaises(ValueError):
                task.record_review(self.repo, "t-main", "r", "ship",
                                   max_fix_rounds=bad)
        with self.assertRaises(ValueError):
            task.record_review(self.repo, "t-main", "r", "ship",
                               dispatch_agent=42)
        st = state.load_state(self.repo, "t-main")
        self.assertEqual(st["review"], None)

    def test_review_terminal_freeze(self):
        self.start()
        self.validated_task()
        task.complete(self.repo, "t-main")
        with self.assertRaises(ValueError) as cm:
            task.record_review(self.repo, "t-main", "glm-reviewer", "ship")
        self.assertIn("terminal state", str(cm.exception))


class TestFinish(GitTaskCase):

    def test_fail_cancel_in_flight_rejected(self):
        self.start()
        self.run_batch(run_id="run-1", run_state="running")
        before = self.state_bytes("t-main")
        for finisher, name in ((task.fail, "fail"), (task.cancel, "cancel")):
            with self.assertRaises(ValueError) as cm:
                finisher(self.repo, "t-main")
            self.assertIn("run-1", str(cm.exception))
            self.assertIn("batch 1", str(cm.exception))
            self.assertIn("record_result", str(cm.exception))
            self.assertIn(name, str(cm.exception))
        self.assertEqual(self.state_bytes("t-main"), before)
        # 记到终态后放行
        task.record_result(self.repo, "t-main", 1, "run-1", "completed")
        st = task.cancel(self.repo, "t-main")
        self.assertEqual(st["status"], "cancelled")

    def test_cancel_sets_confirmed_at(self):
        self.start(task_id="t-c1")
        self.make_batch(task_id="t-c1")
        task.reserve(self.repo, "t-c1", 1)
        task.request_cancel(self.repo, "t-c1")
        st = task.cancel(self.repo, "t-c1")
        self.assertEqual(st["status"], "cancelled")
        self.assertTrue(st["cancel"]["requested_at"])
        self.assertTrue(st["cancel"]["confirmed_at"])
        self.assertEqual(self.journal_names("t-c1")[-1], "task_finished")
        event = journal.tail_events(self.repo, "t-c1",
                                    event="task_finished")[0]
        self.assertEqual(event["outcome"], "cancelled")
        self.assertEqual(event["from"], "active")
        # 写者守卫已释放
        self.assertIsNone(writer_guard.inspect(self.canonical()))

    def test_cancel_without_request_creates_block(self):
        self.start(task_id="t-c2")
        task.cancel(self.repo, "t-c2")
        st = state.load_state(self.repo, "t-c2")
        self.assertTrue(st["cancel"]["requested_at"])
        self.assertTrue(st["cancel"]["confirmed_at"])

    def test_fail_terminal_path(self):
        self.start(task_id="t-fail")
        self.run_batch(task_id="t-fail", run_id="run-1",
                       run_state="completed")
        st = task.fail(self.repo, "t-fail")
        self.assertEqual(st["status"], "failed")
        self.assertIsNone(writer_guard.inspect(self.canonical()))

    def test_complete_has_no_in_flight_gate(self):
        """complete 不加在途闸（判定归 completion.evaluate）；迁移 +
        事件 + 守卫释放。"""
        self.start()
        self.run_batch(run_id="run-1", run_state="running")
        st = task.complete(self.repo, "t-main")
        self.assertEqual(st["status"], "completed")
        self.assertEqual(self.journal_names()[-1], "task_finished")
        event = journal.tail_events(self.repo, "t-main",
                                    event="task_finished")[0]
        self.assertEqual(event["outcome"], "completed")
        self.assertEqual(event["from"], "active")
        self.assertIsNone(writer_guard.inspect(self.canonical()))

    def test_cross_terminal_rejected_and_replay_idempotent(self):
        self.start(task_id="t-cross")
        task.complete(self.repo, "t-cross")
        for finisher in (task.fail, task.cancel):
            with self.assertRaises(ValueError):
                finisher(self.repo, "t-cross")
        # 同终态重放幂等成功
        st = task.complete(self.repo, "t-cross")
        self.assertEqual(st["status"], "completed")
        before = self.state_bytes("t-cross")
        again = task.complete(self.repo, "t-cross")
        self.assertEqual(again["status"], "completed")
        self.assertEqual(self.state_bytes("t-cross"), before)

    def test_finish_missing_task(self):
        with self.assertRaises(ValueError):
            task.complete(self.repo, "ghost")

    def test_finish_clears_armed_wake_state_all_terminals(self):
        # 收尾清计时状态（施加终态的同一状态事务）：completed / failed /
        # cancelled 三种收尾前 wake_state == "armed"，收尾后为 "none"，
        # carrier_id / wake_at / armed_at 保留作历史；同终态重放走零变更
        # 放行，不重复改
        for finisher, terminal in ((task.complete, "completed"),
                                   (task.fail, "failed"),
                                   (task.cancel, "cancelled")):
            task_id = "t-fin-%s" % terminal
            self.start(task_id=task_id, resume={"mode": "auto", "max": 2})
            task.arm_wake(self.repo, task_id,
                          "carrier-bg-%s" % terminal, "w")
            st = finisher(self.repo, task_id)
            self.assertEqual(st["status"], terminal)
            block = st["resume"]
            self.assertEqual(block["wake_state"], "none")
            self.assertEqual(block["carrier_id"],
                             "carrier-bg-%s" % terminal)
            self.assertEqual(block["wake_at"], "w")
            self.assertTrue(block["armed_at"])
        # 同终态重放：零变更放行（历史字段原样保留、盘面字节不变）
        before = self.state_bytes("t-fin-completed")
        again = task.complete(self.repo, "t-fin-completed")
        self.assertEqual(again["resume"]["wake_state"], "none")
        self.assertEqual(self.state_bytes("t-fin-completed"), before)

    def test_finish_unknown_submit_refused(self):
        """未知提交闸（新合同）：任务持有 reserved + unknown + 无 run
        的批次时，fail / cancel 拒绝——状态不变、守卫仍由它持有、
        journal 没有新的 task_finished；释放预约（submit 复位）后
        cancel 成功。"""
        self.start()
        self.make_batch()
        task.reserve(self.repo, "t-main", 1)
        task.mark_submit(self.repo, "t-main", 1, "unknown")
        before = self.state_bytes("t-main")
        journal_names_before = self.journal_names()
        for finisher, name in ((task.fail, "failed"), (task.cancel,
                                                       "cancelled")):
            with self.assertRaises(ValueError) as cm:
                finisher(self.repo, "t-main")
            message = str(cm.exception)
            self.assertIn("finish %s refused" % name, message)
            self.assertIn("submission outcome is unknown", message)
            self.assertIn("launch", message)
            self.assertIn("--release", message)
        self.assertEqual(self.state_bytes("t-main"), before)
        self.assertEqual(writer_guard.inspect(self.canonical())
                         ["task_id"], "t-main")
        self.assertEqual(self.journal_names(), journal_names_before)
        # 释放预约（submit 复位 not_submitted）→ cancel 成功
        task.release_reservation(self.repo, "t-main", 1)
        st = task.cancel(self.repo, "t-main")
        self.assertEqual(st["status"], "cancelled")

    def test_finish_releases_guard_before_journal(self):
        """收尾顺序（规格 3.7）：状态事务提交后先释放写者守卫、再追加
        journal 事件——journal 写失败不会留下「终态任务仍持有守卫」
        的残留。注入 journal 失败：fail 抛 OSError，但任务已是终态、
        守卫记录已不在。"""
        self.start()
        self.run_batch(run_id="run-1", run_state="completed")
        with mock.patch.object(journal, "append_event",
                               side_effect=OSError("disk full")):
            with self.assertRaises(OSError):
                task.fail(self.repo, "t-main")
        st = state.load_state(self.repo, "t-main")
        self.assertEqual(st["status"], "failed")
        self.assertIsNone(writer_guard.inspect(self.canonical()))
        events = journal.read_events(self.repo, "t-main")
        self.assertNotIn("task_finished", [e.get("event") for e in events])


class TestWakeAndStatus(GitTaskCase):

    def test_arm_wake_success_shape_and_event(self):
        self.start(task_id="t-auto", resume={"mode": "auto", "max": 2})
        st = task.arm_wake(self.repo, "t-auto", "carrier-bg-1",
                           "2026-01-02T00:00:00+00:00")
        block = st["resume"]
        self.assertEqual(block["carrier_id"], "carrier-bg-1")
        self.assertEqual(block["wake_at"], "2026-01-02T00:00:00+00:00")
        self.assertTrue(block["armed_at"])
        self.assertEqual(block["wake_state"], "armed")
        self.assertEqual(self.journal_names("t-auto")[-1], "wake_armed")
        event = journal.tail_events(self.repo, "t-auto",
                                    event="wake_armed")[0]
        self.assertEqual(event["carrier_id"], "carrier-bg-1")
        self.assertEqual(event["count"], 0)

    def test_arm_wake_gates(self):
        self.start(task_id="t-manual")
        with self.assertRaises(ValueError) as cm:
            task.arm_wake(self.repo, "t-manual", "carrier-bg", "w")
        self.assertIn('resume.mode "auto"', str(cm.exception))
        self.start(task_id="t-auto", resume={"mode": "auto", "max": 2})
        task.set_status(self.repo, "t-auto", "waiting_user")
        with self.assertRaises(ValueError) as cm2:
            task.arm_wake(self.repo, "t-auto", "carrier-bg", "w")
        self.assertIn("waiting_user", str(cm2.exception))
        for carrier_id in ("", None, 42):
            with self.assertRaises(ValueError):
                task.arm_wake(self.repo, "t-x", carrier_id, "w")
        for wake_at in ("", None, 42):
            with self.assertRaises(ValueError):
                task.arm_wake(self.repo, "t-x", "a", wake_at)
        with self.assertRaises(ValueError):
            task.arm_wake(self.repo, "ghost", "a", "w")

    def test_record_wake_resumed_budget_and_transitions(self):
        self.start(task_id="t-auto", resume={"mode": "auto", "max": 2})
        task.arm_wake(self.repo, "t-auto", "carrier-bg-1", "w")
        task.set_status(self.repo, "t-auto", "waiting_user")
        st = task.record_wake_resumed(self.repo, "t-auto")
        self.assertEqual(st["resume"]["count"], 1)
        self.assertEqual(st["resume"]["wake_state"], "fired")
        self.assertEqual(st["resume"]["carrier_id"], "carrier-bg-1")
        self.assertEqual(st["status"], "active")
        names = self.journal_names("t-auto")
        self.assertEqual(names, ["task_started", "wake_armed",
                                 "waiting_user", "wake_resumed"])
        resumed = journal.tail_events(self.repo, "t-auto",
                                      event="wake_resumed")[0]
        self.assertEqual(resumed["count"], 1)
        self.assertEqual(resumed["max"], 2)
        # 预算耗尽拒绝
        task.record_wake_resumed(self.repo, "t-auto")
        with self.assertRaises(ValueError) as cm:
            task.record_wake_resumed(self.repo, "t-auto")
        self.assertIn("budget", str(cm.exception))
        self.assertEqual(
            state.load_state(self.repo, "t-auto")["resume"]["count"], 2)

    def test_record_wake_resumed_gates(self):
        self.start(task_id="t-manual")
        with self.assertRaises(ValueError):
            task.record_wake_resumed(self.repo, "t-manual")
        self.start(task_id="t-term")
        task.complete(self.repo, "t-term")
        with self.assertRaises(ValueError):
            task.record_wake_resumed(self.repo, "t-term")
        with self.assertRaises(ValueError):
            task.record_wake_resumed(self.repo, "ghost")

    def test_set_status_matrix_and_events(self):
        self.start(task_id="t-st")
        st = task.set_status(self.repo, "t-st", "waiting_user")
        self.assertEqual(st["status"], "waiting_user")
        st = task.set_status(self.repo, "t-st", "active")
        self.assertEqual(st["status"], "active")
        # 迁入 waiting_user 落事件、迁回 active 不落事件
        self.assertEqual(self.journal_names("t-st"),
                         ["task_started", "waiting_user"])
        # 同态幂等重放不落事件
        task.set_status(self.repo, "t-st", "active")
        task.set_status(self.repo, "t-st", "waiting_user")
        task.set_status(self.repo, "t-st", "waiting_user")
        # 再迁一次 waiting_user 恰好新增一次事件；同态重放与转 active 不落事件
        self.assertEqual(self.journal_names("t-st").count("waiting_user"), 2)
        self.assertEqual(self.journal_names("t-st").count("active"), 0)
        # 词汇外拒绝；终态迁移拒绝
        for bad in ("completed", "cancelled", "failed", "waiting_quota",
                    "blocked", "", None):
            with self.assertRaises(ValueError):
                task.set_status(self.repo, "t-st", bad)
        task.complete(self.repo, "t-st")
        with self.assertRaises(ValueError):
            task.set_status(self.repo, "t-st", "active")

    def test_set_status_clears_armed_wake(self):
        self.start(task_id="t-auto", resume={"mode": "auto", "max": 2})
        task.arm_wake(self.repo, "t-auto", "carrier-bg-1", "w")
        st = task.set_status(self.repo, "t-auto", "waiting_user")
        self.assertEqual(st["resume"]["wake_state"], "none")
        self.assertEqual(st["resume"]["carrier_id"], "carrier-bg-1")
        # 其它目标状态不受影响：回 active 后再武装，同态转 active 不被误清
        task.set_status(self.repo, "t-auto", "active")
        task.arm_wake(self.repo, "t-auto", "carrier-bg-2", "w2")
        st = task.set_status(self.repo, "t-auto", "active")
        self.assertEqual(st["resume"]["wake_state"], "armed")


class TestContinuityGate(GitTaskCase):
    """reserve 的延续性闸（ContinuityRefused / _ensure_continuity）。

    自动任务夹具照既有 resume 测试的构造：start_task 的 options 带
    resume={"mode": "auto", "max": N}，arm_wake 用未来时刻武装（过去
    时刻构造 expired）。
    """

    def test_reserve_refuses_unarmed_auto_without_verdict(self):
        self.start(task_id="t-auto", resume={"mode": "auto", "max": 3})
        self.make_batch("t-auto")
        with self.assertRaises(task.ContinuityRefused) as cm:
            task.reserve(self.repo, "t-auto", 1)
        verdict = cm.exception.verdict
        self.assertEqual(sorted(verdict.keys()),
                         sorted(continuity.VERDICT_KEYS))
        self.assertIs(verdict["required"], True)
        self.assertEqual(verdict["state"], "unarmed")
        self.assertEqual(verdict["reason"], "not_armed")
        self.assertIsNone(verdict["carrier_id"])
        self.assertIsNone(verdict["wake_at"])
        self.assertIsNone(verdict["liveness"])
        self.assertIsNone(verdict["wake"])
        # 拒绝零副作用：预约未取得、守卫未持有、无 batch_reserved 事件
        st = state.load_state(self.repo, "t-auto")
        self.assertEqual(st["batches"][0]["reservation"], "none")
        self.assertIsNone(writer_guard.inspect(self.canonical()))
        self.assertEqual(self.journal_names("t-auto"),
                         ["task_started", "batch_compiled"])

    def test_reserve_armed_future_passes_gate(self):
        self.start(task_id="t-auto", resume={"mode": "auto", "max": 3})
        task.arm_wake(self.repo, "t-auto", "carrier-bg-1", wake_at_iso(3600))
        self.make_batch("t-auto")
        st = task.reserve(self.repo, "t-auto", 1)
        self.assertEqual(st["batches"][0]["reservation"], "reserved")
        holder = writer_guard.inspect(self.canonical())
        self.assertEqual(holder["task_id"], "t-auto")
        self.assertEqual(self.journal_names("t-auto")[-1], "batch_reserved")

    def test_reserve_expired_wake_refused(self):
        self.start(task_id="t-auto", resume={"mode": "auto", "max": 3})
        wake_at = wake_at_iso(-3600)
        task.arm_wake(self.repo, "t-auto", "carrier-bg-1", wake_at)
        self.make_batch("t-auto")
        with self.assertRaises(task.ContinuityRefused) as cm:
            task.reserve(self.repo, "t-auto", 1)
        verdict = cm.exception.verdict
        self.assertIs(verdict["required"], True)
        self.assertEqual(verdict["state"], "unarmed")
        self.assertEqual(verdict["reason"], "expired")
        self.assertEqual(verdict["carrier_id"], "carrier-bg-1")
        self.assertEqual(verdict["wake_at"], wake_at)
        # 拒绝零副作用：预约未取得、守卫未持有、无 batch_reserved 事件
        self.assertEqual(
            state.load_state(self.repo, "t-auto")["batches"][0]["reservation"],
            "none")
        self.assertIsNone(writer_guard.inspect(self.canonical()))
        self.assertEqual(self.journal_names("t-auto")[-1], "batch_compiled")

    def test_reserve_required_verdict_refused_with_same_object(self):
        self.start(task_id="t-auto", resume={"mode": "auto", "max": 3})
        self.make_batch("t-auto")
        verdict = {
            "required": True,
            "state": "unarmed",
            "reason": "carrier_not_running",
            "carrier_id": "carrier-bg-1",
            "wake_at": None,
            "liveness": "absent",
            "wake": None,
        }
        self.assertTrue(continuity.verdict_ok(verdict))
        with self.assertRaises(task.ContinuityRefused) as cm:
            task.reserve(self.repo, "t-auto", 1, continuity=verdict)
        self.assertIs(cm.exception.verdict, verdict)
        self.assertIn("unarmed", str(cm.exception))
        self.assertIn("carrier_not_running", str(cm.exception))

    def test_reserve_malformed_verdict_plain_value_error(self):
        self.start(task_id="t-auto", resume={"mode": "auto", "max": 3})
        self.make_batch("t-auto")
        base = {
            "required": True,
            "state": "unarmed",
            "reason": "not_armed",
            "carrier_id": None,
            "wake_at": None,
            "liveness": None,
            "wake": None,
        }
        missing = dict(base)
        del missing["wake"]
        not_bool = dict(base)
        not_bool["required"] = 1
        wrong_required = dict(base)
        wrong_required["required"] = False
        for bad in (missing, not_bool, wrong_required):
            with self.assertRaises(ValueError) as cm:
                task.reserve(self.repo, "t-auto", 1, continuity=bad)
            self.assertNotIsInstance(cm.exception, task.ContinuityRefused)
            self.assertIn("verdict", str(cm.exception))
        # 拒绝零副作用：预约未取得
        self.assertEqual(
            state.load_state(self.repo, "t-auto")["batches"][0]["reservation"],
            "none")

    def test_reserve_waived_verdict_passes(self):
        self.start(task_id="t-auto", resume={"mode": "auto", "max": 3})
        self.make_batch("t-auto")
        waived = continuity.not_required(continuity.STATE_WAIVED,
                                         "budget_exhausted")
        st = task.reserve(self.repo, "t-auto", 1, continuity=waived)
        self.assertEqual(st["batches"][0]["reservation"], "reserved")
        self.assertEqual(writer_guard.inspect(self.canonical())["task_id"],
                         "t-auto")

    def test_reserve_manual_mode_not_gated(self):
        self.start(task_id="t-manual")
        self.make_batch("t-manual")
        st = task.reserve(self.repo, "t-manual", 1)
        self.assertEqual(st["batches"][0]["reservation"], "reserved")

    def test_reserve_idempotent_path_gated_after_disarm(self):
        self.start(task_id="t-auto", resume={"mode": "auto", "max": 3})
        task.arm_wake(self.repo, "t-auto", "carrier-bg-1", wake_at_iso(3600))
        self.make_batch("t-auto")
        task.reserve(self.repo, "t-auto", 1)
        # 直改盘面撤掉计时器（武装过的任务没有「撤计时器」正门入口）
        self.patch_resume_field("wake_state", "none", task_id="t-auto")
        with self.assertRaises(task.ContinuityRefused) as cm:
            task.reserve(self.repo, "t-auto", 1)
        self.assertEqual(cm.exception.verdict["reason"], "not_armed")
        # 拒绝零副作用：预约与守卫原样保留（闸在守卫补回之前把关）
        self.assertEqual(
            state.load_state(self.repo, "t-auto")["batches"][0]["reservation"],
            "reserved")
        self.assertEqual(
            writer_guard.inspect(self.canonical())["task_id"], "t-auto")

    def test_release_and_mark_submit_not_gated(self):
        # release_reservation：armed 任务 reserve 后撤计时器，释放照常
        self.start(task_id="t-rel", resume={"mode": "auto", "max": 3})
        task.arm_wake(self.repo, "t-rel", "carrier-bg-1", wake_at_iso(3600))
        self.make_batch("t-rel")
        task.reserve(self.repo, "t-rel", 1)
        self.patch_resume_field("wake_state", "none", task_id="t-rel")
        st = task.release_reservation(self.repo, "t-rel", 1)
        self.assertEqual(st["batches"][0]["reservation"], "released")
        self.assertIsNone(writer_guard.inspect(self.canonical()))
        # mark_submit：unknown 保留预约、rejected 释放预约——均不问计时器
        self.start(task_id="t-sub", resume={"mode": "auto", "max": 3})
        task.arm_wake(self.repo, "t-sub", "carrier-bg-2", wake_at_iso(3600))
        self.make_batch("t-sub")
        task.reserve(self.repo, "t-sub", 1)
        self.patch_resume_field("wake_state", "none", task_id="t-sub")
        st = task.mark_submit(self.repo, "t-sub", 1, "unknown")
        self.assertEqual(st["batches"][0]["submit"], "unknown")
        self.assertEqual(st["batches"][0]["reservation"], "reserved")
        st = task.mark_submit(self.repo, "t-sub", 1, "rejected")
        self.assertEqual(st["batches"][0]["reservation"], "released")


class TestWakeFired(GitTaskCase):
    """record_wake_fired：定时唤醒到点记账（计数档 counted=True 落
    wake_resumed；巡视档 counted=False 落 wake_patrol、不消耗预算）。"""

    def test_wake_fired_counted_counts_and_journals_wake_resumed(self):
        self.start(task_id="t-auto", resume={"mode": "auto", "max": 2})
        task.arm_wake(self.repo, "t-auto", "carrier-bg-1", wake_at_iso(3600))
        st = task.record_wake_fired(self.repo, "t-auto", "carrier-bg-1",
                                    counted=True)
        self.assertEqual(st["resume"]["count"], 1)
        self.assertEqual(st["resume"]["wake_state"], "fired")
        self.assertEqual(st["resume"]["carrier_id"], "carrier-bg-1")
        last = journal.read_events(self.repo, "t-auto")[-1]
        self.assertEqual(last["event"], "wake_resumed")
        self.assertEqual(last["count"], 1)
        self.assertEqual(last["max"], 2)
        self.assertEqual(last["carrier_id"], "carrier-bg-1")

    def test_wake_fired_patrol_keeps_count_and_journals_wake_patrol(self):
        self.start(task_id="t-auto", resume={"mode": "auto", "max": 2})
        task.arm_wake(self.repo, "t-auto", "carrier-bg-1", wake_at_iso(3600))
        st = task.record_wake_fired(self.repo, "t-auto", "carrier-bg-1",
                                    counted=False)
        self.assertEqual(st["resume"]["count"], 0)
        self.assertEqual(st["resume"]["wake_state"], "fired")
        last = journal.read_events(self.repo, "t-auto")[-1]
        self.assertEqual(last["event"], "wake_patrol")
        self.assertEqual(last["count"], 0)
        self.assertEqual(last["max"], 2)
        self.assertEqual(last["carrier_id"], "carrier-bg-1")

    def test_wake_fired_carrier_mismatch_zero_writes(self):
        self.start(task_id="t-auto", resume={"mode": "auto", "max": 2})
        task.arm_wake(self.repo, "t-auto", "carrier-bg-1", wake_at_iso(3600))
        before = self.state_bytes("t-auto")
        with self.assertRaises(ValueError) as cm:
            task.record_wake_fired(self.repo, "t-auto", "carrier-bg-9",
                                   counted=True)
        self.assertIn("carrier", str(cm.exception))
        self.assertEqual(self.state_bytes("t-auto"), before)
        self.assertEqual(self.journal_names("t-auto"),
                         ["task_started", "wake_armed"])

    def test_wake_fired_budget_gate_counts_only_when_counted(self):
        self.start(task_id="t-auto", resume={"mode": "auto", "max": 1})
        task.arm_wake(self.repo, "t-auto", "carrier-bg-1", wake_at_iso(3600))
        task.record_wake_resumed(self.repo, "t-auto", "carrier-bg-1")
        # count == max：重新武装后 counted=True 拒绝（预算耗尽，零写入）
        task.arm_wake(self.repo, "t-auto", "carrier-bg-1", wake_at_iso(7200))
        before = self.state_bytes("t-auto")
        with self.assertRaises(ValueError) as cm:
            task.record_wake_fired(self.repo, "t-auto", "carrier-bg-1",
                                   counted=True)
        self.assertIn("budget", str(cm.exception))
        self.assertEqual(self.state_bytes("t-auto"), before)
        # counted=False 在 count == max 照常成功（巡视唤醒不消耗预算）
        st = task.record_wake_fired(self.repo, "t-auto", "carrier-bg-1",
                                    counted=False)
        self.assertEqual(st["resume"]["count"], 1)
        self.assertEqual(st["resume"]["wake_state"], "fired")
        self.assertEqual(self.journal_names("t-auto")[-1], "wake_patrol")

    def test_wake_fired_shape_and_freeze_gates(self):
        # counted / carrier_id 形状闸（先于任务存在性检查）
        self.start(task_id="t-auto", resume={"mode": "auto", "max": 2})
        task.arm_wake(self.repo, "t-auto", "carrier-bg-1", wake_at_iso(3600))
        for bad in (1, "yes", None):
            with self.assertRaises(ValueError) as cm:
                task.record_wake_fired(self.repo, "t-auto", "carrier-bg-1",
                                       counted=bad)
            self.assertIn("counted", str(cm.exception))
        for bad in ("", None, 42):
            with self.assertRaises(ValueError) as cm:
                task.record_wake_fired(self.repo, "t-auto", bad,
                                       counted=True)
            self.assertIn("carrier_id", str(cm.exception))
        # 手动档拒绝；任务缺失拒绝；终态冻结拒绝
        self.start(task_id="t-manual")
        with self.assertRaises(ValueError) as cm:
            task.record_wake_fired(self.repo, "t-manual", "carrier-bg-1",
                                   counted=True)
        self.assertIn('resume.mode "auto"', str(cm.exception))
        with self.assertRaises(ValueError):
            task.record_wake_fired(self.repo, "ghost", "carrier-bg-1",
                                   counted=True)
        self.start(task_id="t-term", resume={"mode": "auto", "max": 2})
        task.complete(self.repo, "t-term")
        with self.assertRaises(ValueError):
            task.record_wake_fired(self.repo, "t-term", "carrier-bg-1",
                                   counted=True)


class TestDerivedHelpers(unittest.TestCase):
    """派生助手：纯 dict 单元测试（无仓库 / 无 git）。"""

    def test_live_reservation_batches(self):
        st = {"batches": [
            {"batch": 1, "reservation": "reserved", "run": None},
            {"batch": 2, "reservation": "reserved",
             "run": {"state": "running"}},
            {"batch": 3, "reservation": "reserved",
             "run": {"state": "completed"}},
            {"batch": 4, "reservation": "released", "run": None},
        ]}
        self.assertEqual(
            [b["batch"] for b in task.live_reservation_batches(st)],
            [1, 2])
        self.assertEqual(task.live_reservation_batches({}), [])
        self.assertEqual(task.live_reservation_batches(None), [])

    def test_in_flight_batches(self):
        st = {"batches": [
            {"batch": 1, "run": {"state": "running"}},
            {"batch": 2, "run": {"state": "completed"}},
            {"batch": 3, "run": {"state": "unknown"}},
            {"batch": 4, "run": None},
            {"batch": 5, "run": {"state": "errored"}},
            {"batch": 6, "run": {"state": "stopped"}},
        ]}
        self.assertEqual(
            [b["batch"] for b in task.in_flight_batches(st)], [1, 3])
        self.assertEqual(task.in_flight_batches({}), [])

    def test_block_results(self):
        """block_results：取包含该块的最大批次号的 run.blocks（后到覆
        盖先到）；从未上报 → status / gate 为 None；按块 id 升序。"""
        st = {
            "blocks": [{"id": "b2"}, {"id": "b1"}],
            "batches": [
                {"batch": 1, "run": {"blocks": {
                    "b1": {"status": "complete", "gate": "passed"},
                    "b2": {"status": "partial", "gate": "failed"}}}},
                {"batch": 2, "run": {"blocks": {
                    "b2": {"status": "complete",
                           "gate": "not_applicable"}}}},
            ],
        }
        self.assertEqual(task.block_results(st), [
            {"id": "b1", "status": "complete", "gate": "passed"},
            {"id": "b2", "status": "complete", "gate": "not_applicable"},
        ])
        # 从未上报的块 → None / None；声明序不影响输出序（升序）
        st_none = {"blocks": [{"id": "b1"}], "batches": []}
        self.assertEqual(task.block_results(st_none),
                         [{"id": "b1", "status": None, "gate": None}])
        self.assertEqual(task.block_results({}), [])
        self.assertEqual(task.block_results(None), [])

    def test_latest_batch_by_block(self):
        """latest_batch_by_block：每块取包含它的最大批次号（只算批次里
        出现过的块）；形状异常容错跳过。"""
        st = {"batches": [
            {"batch": 1, "blocks": ["a", "b"]},
            {"batch": 2, "blocks": ["b", "c"]},
        ]}
        self.assertEqual(task.latest_batch_by_block(st),
                         {"a": 1, "b": 2, "c": 2})
        # 无批次 / 空 / None → 空映射；非 dict 批次与缺批号容错跳过
        self.assertEqual(task.latest_batch_by_block({"batches": []}), {})
        self.assertEqual(task.latest_batch_by_block({}), {})
        self.assertEqual(task.latest_batch_by_block(None), {})
        self.assertEqual(task.latest_batch_by_block({"batches": [
            "junk",
            {"blocks": ["a"]},
            {"batch": 1},
            {"batch": 3, "blocks": ["junk-id", 42, "ok"]},
        ]}), {"junk-id": 3, "ok": 3})

    def test_stale_downstream(self):
        """stale_downstream：按 (上游, 下游) 排序的去重边清单——上游在
        下游最后一次交付之后又被修订过才入列。"""
        def graph(st):
            nodes = {
                "a": [], "b": ["a"], "c": ["b"],
                "x": [], "y": ["x"],
            }
            return {
                "blocks": [{"id": uid, "depends_on": deps}
                           for uid, deps in nodes.items()],
                "batches": st,
            }

        # 无批次 / 无边图 → 空
        self.assertEqual(task.stale_downstream(graph([])), [])
        self.assertEqual(task.stale_downstream({"blocks": [], "batches": []}),
                         [])
        # 单批含上下游 → 批号相等 → 不 stale
        self.assertEqual(
            task.stale_downstream(
                graph([{"batch": 1, "blocks": ["a", "b"]}])), [])
        # 修复批只含上游 → stale 边 (a, b)
        self.assertEqual(
            task.stale_downstream(graph([
                {"batch": 1, "blocks": ["a", "b"]},
                {"batch": 2, "blocks": ["a"]}]),
            ), [("a", "b")])
        # 修复批同时含上下游 → 不 stale
        self.assertEqual(
            task.stale_downstream(graph([
                {"batch": 1, "blocks": ["a", "b"]},
                {"batch": 2, "blocks": ["a", "b"]}]),
            ), [])
        # 多级链 a→b→c：修复批只含 a → 只有 (a, b) 入列；含 a 与 b →
        # (a, b) 与 (b, c) 都入列
        self.assertEqual(
            task.stale_downstream(graph([
                {"batch": 1, "blocks": ["a", "b", "c"]},
                {"batch": 2, "blocks": ["a"]}]),
            ), [("a", "b")])
        self.assertEqual(
            task.stale_downstream(graph([
                {"batch": 1, "blocks": ["a", "b", "c"]},
                {"batch": 2, "blocks": ["a", "b"]}]),
            ), [("b", "c")])
        # 无关分支不受影响：修复批重交 a → 只有 (a, b) 入列，x→y 不动
        self.assertEqual(
            task.stale_downstream(graph([
                {"batch": 1, "blocks": ["a", "b", "x", "y"]},
                {"batch": 2, "blocks": ["a"]}]),
            ), [("a", "b")])

    def test_ownership_scopes(self):
        st = {"blocks": [
            {"id": "a", "ownership": ["src/a/**", "src/shared.py"]},
            {"id": "b", "ownership": ["src/shared.py"]},
            {"id": "c", "ownership": []},
            {"id": "d", "ownership": "not-a-list"},
            "not-a-dict",
        ]}
        self.assertEqual(task.ownership_scopes(st),
                         ["src/a/**", "src/shared.py"])
        self.assertEqual(task.ownership_scopes({}), [])
        self.assertEqual(task.ownership_scopes(None), [])

    def test_merge_blocks(self):
        existing = [{"id": "a", "v": 1}, {"id": "b", "v": 2}]
        merged = task.merge_blocks(existing, [{"id": "b", "v": 3},
                                              {"id": "c", "v": 4}])
        self.assertEqual(merged, [{"id": "a", "v": 1}, {"id": "b", "v": 3},
                                  {"id": "c", "v": 4}])
        # 入参不被改动
        self.assertEqual(existing, [{"id": "a", "v": 1},
                                    {"id": "b", "v": 2}])
        # 非 list / 条目缺 id / 非 dict 条目 → ValueError
        with self.assertRaises(ValueError):
            task.merge_blocks([], "not-a-list")
        with self.assertRaises(ValueError):
            task.merge_blocks([], [{"objective": "no id"}])
        with self.assertRaises(ValueError):
            task.merge_blocks([], ["junk"])


class TestLoadTask(GitTaskCase):

    def test_load_task_contract(self):
        self.assertIsNone(task.load_task(self.repo, "ghost"))
        st = self.start()
        loaded = task.load_task(self.repo, "t-main")
        self.assertEqual(loaded, st)
        self.write_state_bytes(b'{"task_id": "t-corrupt", broken',
                               "t-corrupt")
        with self.assertRaises(ValueError):
            task.load_task(self.repo, "t-corrupt")


if __name__ == "__main__":
    unittest.main()
