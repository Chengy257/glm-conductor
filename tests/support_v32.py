#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""GLM Conductor v3.2 共享测试夹具（tests/ 各块共用的任务构造装置）。

文件名不以 test_ 开头（unittest 不收集）；只做装置、不含断言逻辑。
后续块的测试经本模块构造合法的 v3.2 任务：临时 git 仓库（git init +
首次提交；无 git 可执行时 skipTest；Windows 清理前解除 .git 只读属
性）、能过 state.validate_state 的冻结 policy / roles（十四策略键字
面写死，绝不读 runtime.config——同批次的另一块正在改它的默认值表）、
一条合法静态节点、以及批次生命周期正门一条龙（make_task → compile_
batch → reserve → bind → report → validate → review）。

运行时依赖：runtime.state / runtime.task / runtime.work_unit；仅
Python 3 标准库，3.7 兼容语法（注解引号形式）。
"""

import os
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

PLUGIN_TESTS_ROOT = Path(__file__).resolve().parents[1]
PLUGIN_ROOT = PLUGIN_TESTS_ROOT / "plugins" / "glm-conductor"
if str(PLUGIN_ROOT) not in sys.path:
    sys.path.insert(0, str(PLUGIN_ROOT))

from runtime import state, task, work_unit  # noqa: E402

VALID_MODEL = "account:team-a/GLM-5.3-Flash"

GIT_MISSING = shutil.which("git") is None


def run_git(repo, *args):
    """在 fixture 仓库里执行 git 子命令（测试装置专用，失败即 AssertionError）。"""
    proc = subprocess.run(
        ["git"] + list(args), cwd=str(repo),
        stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    if proc.returncode != 0:
        raise AssertionError(
            "git fixture %s failed (returncode=%d): %s"
            % (" ".join(args), proc.returncode,
               proc.stderr.decode("utf-8", errors="replace")))
    return proc.stdout.decode("utf-8", errors="replace")


def policy(**overrides):
    """构造合法的冻结 policy 块（十四键 + sources；overrides 逐键覆盖）。

    十四个键的取值全部字面写死（不读 runtime.config——同批次的另一个
    块正在改它的默认值表）；sources 恒为全 "default"。
    """
    values = {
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
    }
    values.update(overrides)
    values["sources"] = {key: "default" for key in state.POLICY_KEYS}
    return values


def roles():
    """构造合法的冻结 roles 块（恰五键）。"""
    return {
        "worker_model": VALID_MODEL,
        "scout_model": None,
        "reviewer_model": None,
        "effective": {"worker": VALID_MODEL, "scout": "unknown",
                      "reviewer": "unknown"},
        "sources": {"worker": "task", "scout": "default",
                    "reviewer": "default"},
    }


def node(node_id="build", ownership=None):
    """构造一条合法静态块节点（work_unit.new_node 正门）。

    缺省 ownership = ("src/<id>.py",)，可整表覆盖。
    """
    if ownership is None:
        ownership = ("src/%s.py" % node_id,)
    return work_unit.new_node(
        node_id, "实现 %s 节点" % node_id, ownership=ownership)


class TempRepoCase(unittest.TestCase):
    """提供每测试隔离的临时目录 + Windows 安全清理的测试基类。"""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._force_cleanup)
        self.repo = self._tmp.name

    def _force_cleanup(self):
        """解除全部 .git 目录（含嵌套 fixture 仓库）内文件的只读属性后
        清理临时目录（Windows 只读位会导致
        TemporaryDirectory.cleanup() PermissionError）。"""
        tmp_root = self._tmp.name
        for dirpath, dirnames, _filenames in os.walk(tmp_root):
            if os.path.basename(dirpath) == ".git":
                for current, _subdirs, filenames in os.walk(dirpath):
                    for name in filenames:
                        try:
                            os.chmod(os.path.join(current, name),
                                     stat.S_IWRITE)
                        except OSError:
                            pass
        self._tmp.cleanup()


class GitRepoCase(TempRepoCase):
    """git init + 身份配置 + core.autocrlf=false + 首次提交（含 base.txt）。

    无 git 可执行时 skipTest；每次测试全新仓库（首个提交即启动基线
    start_head），测试内的后续提交产生 committed 层事实。
    """

    def setUp(self):
        TempRepoCase.setUp(self)
        if GIT_MISSING:
            self.skipTest("no git executable; skip git fixture tests")
        run_git(self.repo, "init")
        for key, value in (("user.email", "support@example.com"),
                           ("user.name", "Support Fixture"),
                           ("core.autocrlf", "false")):
            run_git(self.repo, "config", key, value)
        self.write("base.txt", b"base content\n")
        run_git(self.repo, "add", ".")
        run_git(self.repo, "commit", "-m", "init")

    # —— 装置助手 ——

    def write(self, rel, data=b"content\n"):
        """写入仓库相对路径文件（bytes 内容），父目录自动创建。"""
        target = Path(self.repo) / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)
        return target

    def head(self):
        """当前 HEAD 修订号（测试装置自取，不经被测模块）。"""
        return run_git(self.repo, "rev-parse", "HEAD").strip()

    def canonical(self):
        """仓库规范根（测试装置自取）。"""
        from runtime import writer_guard
        return writer_guard.canonical_root(self.repo)

    def load(self, task_id):
        return state.load_state(self.repo, task_id)

    def bound_root(self, task_id):
        """任务的生效仓库根（守卫 acquire / inspect 用同一形态）。"""
        return state.resolve_repository_root(self.load(task_id), self.repo)

    def events(self, task_id):
        """按文件顺序读取该任务的全部 journal 事件。"""
        from runtime import journal
        return journal.read_events(self.repo, task_id)


def make_task(repo, task_id, nodes=None, final_review=True, goal=None,
              policy_overrides=None):
    """经 task.start_task 正门建任务，返回状态 dict。

    - nodes：静态节点列表（缺省一条 support.node()）；
    - final_review：冻结进 policy（缺省 True）；
    - policy_overrides：policy 其余键的覆盖。
    """
    if nodes is None:
        nodes = [node()]
    values = policy(**(policy_overrides or {}))
    values["final_review"] = final_review
    options = {"policy": values, "roles": roles(), "resume": None}
    return task.start_task(
        repo, task_id, goal or "v3.2 共享夹具测试任务", list(nodes),
        options)


def compile_batch(repo, task_id, blocks, kind="implement"):
    """写一个占位脚本文件后经 task.record_batch 登记批次，返回批号。

    script 落在 <repo>/.glm-conductor/ 之下（交付观测剔除该目录——
    装置自身不污染观测）；批号 = 现有最大号 + 1。
    """
    st = state.load_state(repo, task_id)
    numbers = [b["batch"] for b in (st.get("batches") or [])
               if isinstance(b, dict) and isinstance(b.get("batch"), int)]
    number = (max(numbers) + 1) if numbers else 1
    script = (Path(repo) / ".glm-conductor"
              / ("workflow-%s-%d.ts" % (task_id, number))).as_posix()
    Path(script).parent.mkdir(parents=True, exist_ok=True)
    Path(script).write_bytes(b"// placeholder workflow script\n")
    task.record_batch(repo, task_id, list(blocks), script, kind=kind)
    return number


def reserve(repo, task_id, batch):
    """批次取得预约（task.reserve 正门；写者守卫随之取得）。"""
    return task.reserve(repo, task_id, batch)


def bind(repo, task_id, batch, run_id):
    """把宿主 run 绑定到已预约批次（task.bind_run 正门；submit → accepted）。"""
    return task.bind_run(repo, task_id, batch, run_id)


def report(repo, task_id, batch, run_id, state="completed", blocks=None):
    """登记批次 run 的事实（task.record_result 正门；缺省 completed 终态）。"""
    return task.record_result(repo, task_id, batch, run_id, state,
                              blocks=blocks)


def validate(repo, task_id, status="passed"):
    """记录任务级验收（task.record_validation 正门；缺省 passed）。"""
    return task.record_validation(repo, task_id, status)


def review(repo, task_id, verdict, dispatch_agent=None):
    """记录任务级终审裁决（task.record_review 正门；reviewer 恒
    "glm-reviewer"）。"""
    return task.record_review(repo, task_id, "glm-reviewer", verdict,
                              dispatch_agent=dispatch_agent)


def release(repo, task_id, batch):
    """释放「明确未提交 / 被拒」批次的预约（task.release_reservation 正门）。"""
    return task.release_reservation(repo, task_id, batch)


def mark_unknown(repo, task_id, batch):
    """登记批次提交结果未知（task.mark_submit 正门；预约保留）。"""
    return task.mark_submit(repo, task_id, batch, "unknown")


def request_cancel(repo, task_id):
    """登记取消请求（task.request_cancel 正门）。"""
    return task.request_cancel(repo, task_id)


def set_status(repo, task_id, status):
    """迁移任务状态（task.set_status 正门；waiting_user 停泊用）。"""
    return task.set_status(repo, task_id, status)


def acquire_guard(repo, task_id):
    """为 task_id 取得本仓库写者守卫（writer_guard.acquire 正门）。"""
    from runtime import writer_guard
    outcome = writer_guard.acquire(repo, task_id)
    if not outcome.get("ok"):
        raise AssertionError(
            "fixture acquire_guard failed: %r" % (outcome,))
    return outcome


def release_guard(repo, task_id):
    """释放 task_id 的写者守卫（writer_guard.release 正门；幂等）。"""
    from runtime import writer_guard
    return writer_guard.release(repo, task_id)
