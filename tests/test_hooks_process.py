#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""hooks 完整进程入口测试（终审修复块 R2 §5）。

现有钩子测试在进程内直接调用函数（test_completion_guard /
test_auto_approve_workflow）；本文件一律以 subprocess 运行**真实的钩子
脚本**，以钩子的 stdin / stdout / stderr / 退出码为断言对象——钩子的
进程 I/O 外壳本身（UTF-8 编码、block 恰单行 JSON、退出码恒 0、fail-open、
弃权即 stdout 空）在此被端到端验收。启动方式：sys.executable，环境注入
PYTHONUTF8=1，cwd 为临时仓库，超时 10 秒。任务的构造沿用
tests/test_completion_guard.py 的运行时接口写法（task.start_task /
task.record_launch / task.record_validation / task.set_status）；权限钩子
的 stdin 载荷沿用 tests/test_auto_approve_workflow.py 的构造。

stop_gate 覆盖（stdin 给 {}，v3.2 夹具：compile → reserve → bind →
report → validate → review 正门一条龙）：
    - 任务 active、没有任何 run → 退出码 0，stdout 恰一行 JSON，
      decision == "block"（无 run 拦截）；
    - 任务 active、run 在途（running）→ 退出码 0，stdout 空，stderr 含
      实施中放行提示（点名批次号与 run_id）；
    - 任务 active、终审进行中（pending 评审且交付一致）→ 退出码 0，
      stdout 空，stderr 含 "final review in flight" 提示；
    - pending 记账经进程内 CLI（review ... pending）落账后真实钩子
      同样放行（stdout 空、stderr 含 "final review in flight
      (glm-reviewer)"、任务仍 active）；
    - runtime 无法导入（坏 runtime 包）→ 退出码 0、stdout 空、stderr
      含 ENFORCEMENT DEGRADED（fail-open 外壳兜住 import 期失效）；
      AST 断言模块顶层无 runtime import；
    - 任务 waiting_user → 退出码 0，stdout 空（有意停止点放行）；
    - 验收通过且交付一致、final_review 为 False → 退出码 0，stdout 空，
      盘上任务状态变为 completed、仓库写预约已释放；
    - 没有任何任务 → 退出码 0，stdout、stderr 均为空；
    - 旧账本（pre-3.2）任务目录 → 只在 stderr 提示 NOTE 行（点名目
      录），不拦会话；超过 5 个按 +N more 截断。

permission_request_workflow 覆盖（项目配置写入临时仓库的
.glm-conductor/config.json）：
    - all：path 型（仓库内）、inline 型、saved 型 → stdout 恰一行
      JSON，decision.behavior == "allow"；
    - path：仓库内 path 型 → allow；inline 型 → stdout 空（弃权）；
    - off：path 型 → stdout 空；
    - all：仓库外的 path 型 → stdout 空；
    - 配置文件内容为 "{ not json" → stdout 空，stderr 提示配置无法读取
      （config_unreadable）；
    - 配置值 "Off"（大小写不匹配）与 true（布尔不是模式）→ stdout
      空，stderr 报 config_unreadable（S2：合法取值恰为小写字符串）。

所有情形退出码都是 0。全部离线：git fixture 在 tempfile 内（仅
git init，unborn 基线，绝不提交、绝不触碰仓库内真实账本），零网络
请求。仅 Python 3 标准库，3.7 兼容语法。

运行：
    cd <repo_root> && PYTHONUTF8=1 python3 -m unittest tests.test_hooks_process -v
"""

import ast
import io
import json
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

PLUGIN_TESTS_ROOT = Path(__file__).resolve().parents[1]
PLUGIN_ROOT = PLUGIN_TESTS_ROOT / "plugins" / "glm-conductor"
sys.path.insert(0, str(PLUGIN_ROOT))
sys.path.insert(0, str(PLUGIN_ROOT / "hooks"))

# 被测钩子脚本（真实进程入口，绝不在进程内 import 调用）
STOP_GATE = PLUGIN_ROOT / "hooks" / "stop_gate.py"
PERMISSION_HOOK = PLUGIN_ROOT / "hooks" / "permission_request_workflow.py"

from runtime import cli, state, task, work_unit, writer_guard  # noqa: E402
from tests import support_v32 as support  # noqa: E402
import stop_gate  # noqa: E402

WORKER_MODEL = "account:team-a/GLM-5.3-Flash"

# 无 run 拦截理由的稳定短语（与 runtime.completion 模板单源，不在测试内复刻文案）
NO_RUN_PHRASE = "no workflow run at all"


class StopGateFixtureCase(support.GitRepoCase):
    """Stop 守卫进程级用例的 v3.2 共享夹具（git init + 首次提交）。

    取代旧 TempRepoCase 的 Stop-gate 侧用法：TempRepoCase 及其夹具保留
    给 PermissionHookProcessCase（本块不动它）。"""

    def setUp(self):
        support.GitRepoCase.setUp(self)
        self.tid = "hooks-proc-a1b2c"

    # —— 装置助手 ——

    def node(self, node_id="build"):
        return support.node(node_id)

    def make_task(self, task_id=None, final_review=False):
        return support.make_task(
            self.repo, task_id or self.tid, nodes=[self.node()],
            final_review=final_review)

    def run_batch(self, task_id=None, run_id="run-1",
                  run_state="completed"):
        """compile → reserve → bind → report 一条龙，返回批号。"""
        task_id = task_id or self.tid
        number = support.compile_batch(self.repo, task_id, [self.node()])
        support.reserve(self.repo, task_id, number)
        support.bind(self.repo, task_id, number, run_id)
        support.report(self.repo, task_id, number, run_id, run_state)
        return number

    def validated_task(self, run_id="run-1"):
        number = self.run_batch(run_id=run_id, run_state="completed")
        support.validate(self.repo, self.tid, "passed")
        return number

    def write_legacy_ledger(self, name):
        """写一个 pre-3.2 旧账本任务目录（schema 键缺失 → needs_migration）。"""
        legacy_dir = Path(self.repo) / ".glm-conductor" / "tasks" / name
        legacy_dir.mkdir(parents=True, exist_ok=True)
        (legacy_dir / "state.json").write_text(
            json.dumps({"task_id": name, "status": "active",
                        "worker_model": WORKER_MODEL}),
            encoding="utf-8")
        return legacy_dir

    def run_gate(self, stdin_text="{}"):
        """以真实进程运行 stop_gate.py：sys.executable + PYTHONUTF8=1，
        cwd 与 ZCODE_PROJECT_DIR 指向临时仓库，超时 10 秒。"""
        return subprocess.run(
            [sys.executable, str(STOP_GATE)],
            input=stdin_text, text=True, capture_output=True,
            encoding="utf-8", errors="replace", timeout=10,
            cwd=self.repo,
            env=dict(os.environ, PYTHONUTF8="1",
                     ZCODE_PROJECT_DIR=self.repo))


class TempRepoCase(unittest.TestCase):
    """每测试隔离的临时仓库 + 统一的子进程执行装置。"""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._force_cleanup)
        self.repo = self._tmp.name
        self.tid = "hooks-proc-a1b2c"

    def _force_cleanup(self):
        """解除 git 只读对象后清理临时目录（tests/test_guard_budget 手法）。"""
        git_dir = os.path.join(self._tmp.name, ".git")
        if os.path.isdir(git_dir):
            for dirpath, _dirnames, filenames in os.walk(git_dir):
                for name in filenames:
                    try:
                        os.chmod(os.path.join(dirpath, name), stat.S_IWRITE)
                    except OSError:
                        pass
        self._tmp.cleanup()

    # —— 装置助手（写法沿用 tests/test_completion_guard.py） ——

    def init_git(self):
        """在临时仓库 git init（unborn 基线）；无 git 可执行时 skipTest。"""
        try:
            proc = subprocess.run(
                ["git", "init", "-q"], cwd=self.repo,
                stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        except FileNotFoundError:
            self.skipTest("环境无 git 可执行")
        if proc.returncode != 0:
            raise AssertionError("测试装置 git init 失败")

    def write_file(self, rel, text="内容\n"):
        """写入仓库相对路径文本文件，父目录自动创建。"""
        target = Path(self.repo) / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding="utf-8")
        return target

    def node(self, node_id="build"):
        """构造合法静态节点（经 work_unit.new_node 正门）。"""
        return work_unit.new_node(
            node_id, "实现 %s 节点" % node_id,
            ownership=("src/%s.py" % node_id,))

    def make_task(self, task_id=None, final_review=False):
        """在临时仓库创建活动任务（task.start_task 正门）。"""
        return task.start_task(
            self.repo, task_id or self.tid, "验证钩子完整进程入口",
            [self.node()],
            {"worker_model": WORKER_MODEL, "final_review": final_review})

    def launch(self, run_id="run-1", task_id=None):
        """实施 run 记账（task.record_launch 正门：守卫 + workflow_runs）。"""
        return task.record_launch(self.repo, task_id or self.tid, run_id)

    def load(self, task_id=None):
        return state.load_state(self.repo, task_id or self.tid)

    def bound_root(self, task_id=None):
        """任务的生效仓库根（守卫 inspect 用同一形态）。"""
        return state.resolve_repository_root(
            self.load(task_id), self.repo)


# —— stop_gate.py（完整进程入口） ——

class StopGateProcessCase(StopGateFixtureCase):
    """驱动真实 stop_gate.py 子进程（cwd 与 ZCODE_PROJECT_DIR 指向临时
    仓库；stdin / stdout / stderr / 退出码为断言对象）。夹具走共享装置
    （tests.support_v32）：git init + 首次提交 + v3.2 正门一条龙。"""

    def test_active_task_without_run_blocks(self):
        """任务 active、没有任何 run → 退出码 0，stdout 恰一行 JSON，
        decision == "block"（无 run 拦截）。"""
        self.write("src/build.py")
        self.make_task()
        proc = self.run_gate("{}")
        self.assertEqual(proc.returncode, 0)
        lines = proc.stdout.splitlines()
        self.assertEqual(len(lines), 1, "block 决策必须恰单行")
        decision = json.loads(lines[0])
        self.assertEqual(decision["decision"], "block")
        self.assertIn(NO_RUN_PHRASE, decision["reason"])
        self.assertEqual(self.load(self.tid)["status"], "active")

    def test_launched_unvalidated_task_allows_with_stderr_note(self):
        """任务 active、run 在途 → 退出码 0，stdout 空，stderr 含实施中
        放行提示（点名批次号与 run_id）。"""
        self.write("src/build.py")
        self.make_task()
        self.run_batch(run_id="run-1", run_state="running")
        proc = self.run_gate("{}")
        self.assertEqual(proc.returncode, 0)
        self.assertEqual(proc.stdout, "")
        self.assertIn(
            stop_gate.IN_FLIGHT_NOTE_TEMPLATE % (self.tid, "1", "run-1"),
            proc.stderr)
        self.assertEqual(self.load(self.tid)["status"], "active")
        self.assertEqual(
            writer_guard.inspect(
                state.resolve_repository_root(self.load(self.tid),
                                              self.repo))["task_id"],
            self.tid)

    def test_pending_review_task_allows_with_stderr_note(self):
        """终审进行中（pending 评审且交付一致）→ 退出码 0，stdout 空，
        stderr 一行 "final review in flight" 提示（含任务 id 与审查者
        名），任务不完成、守卫不释放。

        pending 记账经 task.record_review 正门（v3.2 的 review 块恰七
        键：pending 恒落 dispatch.state="dispatched"）；经 CLI 记账
        （review ... pending）落账的链路由
        test_pending_review_command_then_hook_lets_turn_end 覆盖。"""
        self.write("src/build.py")
        self.make_task(final_review=True)
        self.validated_task(run_id="run-1")
        support.review(self.repo, self.tid, "pending",
                       dispatch_agent="agent-7")
        proc = self.run_gate("{}")
        self.assertEqual(proc.returncode, 0)
        self.assertEqual(proc.stdout, "")
        self.assertIn("final review in flight", proc.stderr)
        self.assertIn("glm-reviewer", proc.stderr)
        self.assertIn(self.tid, proc.stderr)
        self.assertNotIn("ENFORCEMENT DEGRADED", proc.stderr)
        self.assertEqual(self.load(self.tid)["status"], "active")
        self.assertEqual(
            writer_guard.inspect(
                state.resolve_repository_root(self.load(self.tid),
                                              self.repo))["task_id"],
            self.tid)

    def test_pending_review_command_then_hook_lets_turn_end(self):
        """pending 记账经进程内 CLI 正门（review ... pending）落账，
        随后真实 Stop 钩子放行：退出码 0、stdout 空、stderr 含
        "final review in flight (glm-reviewer)"、任务仍 active。

        夹具与 test_pending_review_task_allows_with_stderr_note 相同
        （git init、块内文件、final_review=True 的任务、全流程、
        passed 验收），差别只在 pending 记账走 CLI（cli.main +
        redirect_stdout 捕获，tests/test_cli.py 的 run_cli 写法）。进
        程内 CLI 调用期间注入 GLM_CONDUCTOR_HOME 指向临时目录，隔离用
        户级配置，绝不读真实 ~/.glm-conductor/config.json。
        """
        self.write("src/build.py")
        self.make_task(final_review=True)
        self.validated_task(run_id="run-1")
        # 用户级配置隔离：GLM_CONDUCTOR_HOME 指向临时目录（tests/
        # test_cli.py 的 setUp 写法），CLI 落账不读真实用户配置
        home = tempfile.mkdtemp(prefix="glm-hooksproc-clihome-")
        self.addCleanup(shutil.rmtree, home, True)
        # 进程内 CLI 正门落账（run_cli 写法：redirect_stdout 捕获输出）
        buf = io.StringIO()
        with mock.patch.dict(os.environ, {"GLM_CONDUCTOR_HOME": home}):
            with redirect_stdout(buf):
                code = cli.main(["review", self.tid, "glm-reviewer",
                                 "pending", "--repo", self.repo])
        self.assertEqual(code, 0)
        payload = json.loads(buf.getvalue())
        self.assertEqual(payload["review"]["verdict"], "pending")
        self.assertEqual(payload["review"]["reviewer"], "glm-reviewer")
        # 真实钩子子进程：终审进行中 → 放行（stdout 空 + stderr 提示）
        proc = self.run_gate("{}")
        self.assertEqual(proc.returncode, 0)
        self.assertEqual(proc.stdout, "")
        self.assertIn("final review in flight (glm-reviewer)", proc.stderr)
        self.assertNotIn("ENFORCEMENT DEGRADED", proc.stderr)
        self.assertEqual(self.load(self.tid)["status"], "active")

    def test_waiting_user_task_allowed_silently(self):
        """任务 waiting_user → 退出码 0，stdout 空（有意停止点放行）。"""
        self.write("src/build.py")
        self.make_task()
        support.set_status(self.repo, self.tid, "waiting_user")
        proc = self.run_gate("{}")
        self.assertEqual(proc.returncode, 0)
        self.assertEqual(proc.stdout, "")
        self.assertEqual(self.load(self.tid)["status"], "waiting_user")

    def test_fresh_validation_completes_and_releases_guard(self):
        """验收通过且交付一致、final_review 为 False → 退出码 0，stdout
        空，盘上任务状态变为 completed、仓库写预约已释放。"""
        self.write("src/build.py")
        self.make_task(final_review=False)
        self.validated_task(run_id="run-1")
        proc = self.run_gate("{}")
        self.assertEqual(proc.returncode, 0)
        self.assertEqual(proc.stdout, "")
        self.assertEqual(self.load(self.tid)["status"], "completed")
        self.assertIsNone(
            writer_guard.inspect(
                state.resolve_repository_root(self.load(self.tid),
                                              self.repo)))

    def test_no_task_at_all_silent_allow(self):
        """没有任何任务 → 退出码 0，stdout、stderr 报文均为空。"""
        proc = self.run_gate("{}")
        self.assertEqual(proc.returncode, 0)
        self.assertEqual(proc.stdout, "")
        self.assertEqual(proc.stderr, "")

    def test_needs_migration_note_only(self):
        """旧账本（pre-3.2）任务目录 → 只在 stderr 一行 NOTE 提示（点名
        目录），不拦会话、不参与判定。"""
        self.write_legacy_ledger("legacy-task-1")
        proc = self.run_gate("{}")
        self.assertEqual(proc.returncode, 0)
        self.assertEqual(proc.stdout, "")
        self.assertIn("GLM CONDUCTOR NOTE", proc.stderr)
        self.assertIn("legacy-task-1", proc.stderr)
        self.assertIn("needs_migration", proc.stderr)
        self.assertNotIn("ENFORCEMENT DEGRADED", proc.stderr)

    def test_needs_migration_truncated_after_five(self):
        """旧账本目录超过 5 个 → 前 5 行 NOTE + 一行 "+N more" 截断。"""
        for index in range(6):
            self.write_legacy_ledger("legacy-task-%d" % index)
        proc = self.run_gate("{}")
        self.assertEqual(proc.returncode, 0)
        self.assertEqual(proc.stdout, "")
        note_lines = [line for line in proc.stderr.splitlines()
                      if "GLM CONDUCTOR NOTE" in line]
        self.assertEqual(len(note_lines), 5)
        self.assertIn("+1 more", proc.stderr)


class StopGateSourceCase(unittest.TestCase):
    """stop_gate.py 源码结构与 import 期失效验收：模块顶层不得有任何
    指向 runtime 的导入（判定面在函数内按名导入）；runtime 无法导入
    时必须落进 __main__ 的 fail-open 外壳（ENFORCEMENT DEGRADED +
    exit 0 + stdout 空），而不是以退出码 1 与 traceback 结束。"""

    def test_no_module_level_runtime_import(self):
        """AST 解析 stop_gate.py：模块顶层（ast.Module.body 的直接子
        节点，不看函数体内部）没有任何 Import / ImportFrom 指向
        runtime。"""
        source = STOP_GATE.read_text(encoding="utf-8")
        tree = ast.parse(source)
        for node in tree.body:  # 仅模块顶层直接子节点
            if isinstance(node, ast.Import):
                for alias in node.names:
                    self.assertFalse(
                        alias.name.startswith("runtime"),
                        "模块顶层出现 runtime import: import %s"
                        % (alias.name,))
            elif isinstance(node, ast.ImportFrom):
                self.assertFalse(
                    node.module is not None
                    and node.module.startswith("runtime"),
                    "模块顶层出现 runtime import: from %s import ..."
                    % (node.module,))

    def test_runtime_import_failure_fails_open(self):
        """runtime 包导入失败（语法错误）→ 退出码 0、stdout 空、
        stderr 含 ENFORCEMENT DEGRADED：import 期失效被 __main__ 的
        fail-open 外壳兜住。夹具：临时目录拼最小插件树——hooks/
        stop_gate.py 原样复制，runtime/__init__.py 内容恰为 "def ("
        （语法错误）；ZCODE_PROJECT_DIR 指向一个空的临时 git 仓库。"""
        # 最小插件树：复制的钩子 + 坏 runtime 包
        tree = tempfile.mkdtemp(prefix="glm-gate-tree-")
        self.addCleanup(shutil.rmtree, tree, True)
        hooks_dir = os.path.join(tree, "hooks")
        os.makedirs(hooks_dir)
        shutil.copyfile(str(STOP_GATE), os.path.join(hooks_dir,
                                                     "stop_gate.py"))
        runtime_dir = os.path.join(tree, "runtime")
        os.makedirs(runtime_dir)
        with open(os.path.join(runtime_dir, "__init__.py"), "w",
                  encoding="utf-8") as fh:
            fh.write("def (")
        # 空的临时 git 仓库（账本根）
        ledger = tempfile.mkdtemp(prefix="glm-gate-ledger-")
        self.addCleanup(shutil.rmtree, ledger, True)
        try:
            init = subprocess.run(
                ["git", "init", "-q"], cwd=ledger,
                stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        except FileNotFoundError:
            self.skipTest("环境无 git 可执行")
        if init.returncode != 0:
            raise AssertionError("测试装置 git init 失败")
        proc = subprocess.run(
            [sys.executable, os.path.join(hooks_dir, "stop_gate.py")],
            input="{}", text=True, capture_output=True,
            encoding="utf-8", errors="replace", timeout=10,
            cwd=ledger,
            env=dict(os.environ, PYTHONUTF8="1", ZCODE_PROJECT_DIR=ledger))
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(proc.stdout, "")
        self.assertIn("ENFORCEMENT DEGRADED", proc.stderr)


# —— permission_request_workflow.py（完整进程入口） ——

class PermissionHookProcessCase(TempRepoCase):
    """驱动真实 permission_request_workflow.py 子进程：项目配置写入
    临时仓库的 .glm-conductor/config.json，用户级配置经 GLM_CONDUCTOR_HOME
    指向临时 home 隔离。"""

    def setUp(self):
        super().setUp()
        self.home = tempfile.mkdtemp(prefix="glm-hooksproc-home-")
        self.addCleanup(shutil.rmtree, self.home, True)

    def run_hook(self, stdin_text):
        """以真实进程运行权限钩子：sys.executable + PYTHONUTF8=1，cwd
        为临时仓库，超时 10 秒。"""
        return subprocess.run(
            [sys.executable, str(PERMISSION_HOOK)],
            input=stdin_text, text=True, capture_output=True,
            encoding="utf-8", errors="replace", timeout=10,
            cwd=self.repo,
            env=dict(os.environ, PYTHONUTF8="1",
                     ZCODE_PROJECT_DIR=self.repo,
                     GLM_CONDUCTOR_HOME=self.home))

    # —— 事件构造（沿用 tests/test_auto_approve_workflow.py） ——

    def event(self, tool_input, event_name="PermissionRequest",
              tool_name="CreateWorkflow"):
        """构造 PermissionRequest 事件 payload（toolInput 原样注入）。"""
        return json.dumps({"hookEventName": event_name,
                           "toolName": tool_name,
                           "toolInput": tool_input})

    def event_path(self, path):
        """path 型提交：toolInput.path 非空 str。"""
        return self.event({"path": path})

    def event_inline(self, script='print("hi")'):
        """内联型提交：toolInput.script，无 path / saved。"""
        return self.event({"script": script})

    def event_saved(self, saved={"name": "deploy"}):
        """saved 型提交：toolInput.saved 是 dict。"""
        return self.event({"saved": saved})

    # —— 配置 / 路径 fixture ——

    def write_project_config(self, value):
        """写 <repo>/.glm-conductor/config.json（合法 JSON 对象）。"""
        cfg_dir = os.path.join(self.repo, ".glm-conductor")
        if not os.path.isdir(cfg_dir):
            os.makedirs(cfg_dir)
        with open(os.path.join(cfg_dir, "config.json"), "w",
                  encoding="utf-8") as fh:
            json.dump({"auto_approve_workflow": value}, fh)

    def write_raw_project_config(self, text):
        """直写项目配置文件原文（构造损坏 JSON）。"""
        cfg_dir = os.path.join(self.repo, ".glm-conductor")
        if not os.path.isdir(cfg_dir):
            os.makedirs(cfg_dir)
        with open(os.path.join(cfg_dir, "config.json"), "w",
                  encoding="utf-8") as fh:
            fh.write(text)

    def in_path(self, name="compiled.mjs"):
        """仓库根之内的脚本路径。"""
        return os.path.join(self.repo, "gen", name)

    def outside_path(self, name="compiled.mjs"):
        """仓库根之外的脚本路径（临时仓库父目录下的兄弟目录）。"""
        return os.path.join(os.path.dirname(self.repo),
                            "elsewhere", name)

    def assert_allow_decision(self, proc):
        """放行契约：stdout 恰一行 JSON，decision.behavior == "allow"。"""
        self.assertEqual(proc.returncode, 0, proc.stderr)
        lines = proc.stdout.splitlines()
        self.assertEqual(len(lines), 1, "放行决策必须恰单行")
        payload = json.loads(lines[0])
        self.assertEqual(
            payload["hookSpecificOutput"]["decision"]["behavior"], "allow")
        return payload

    def test_all_mode_allows_three_kinds(self):
        """all：path 型（仓库内）、inline 型、saved 型 → stdout 恰一行
        JSON，decision.behavior == "allow"。"""
        self.write_project_config("all")
        for payload, kind in ((self.event_path(self.in_path()), "path"),
                              (self.event_inline(), "inline"),
                              (self.event_saved(), "saved")):
            proc = self.run_hook(payload)
            payload_out = self.assert_allow_decision(proc)
            self.assertIn(kind, payload_out["hookSpecificOutput"]
                          ["decision"]["message"])

    def test_path_mode_allows_in_repo_path_abstains_inline(self):
        """path：仓库内 path 型 → allow；inline 型 → stdout 空（弃权）。"""
        self.write_project_config("path")
        proc = self.run_hook(self.event_path(self.in_path()))
        self.assert_allow_decision(proc)
        proc = self.run_hook(self.event_inline())
        self.assertEqual(proc.returncode, 0)
        self.assertEqual(proc.stdout, "")

    def test_off_mode_abstains_path_submission(self):
        """off：path 型 → stdout 空（弃权）。"""
        self.write_project_config("off")
        proc = self.run_hook(self.event_path(self.in_path()))
        self.assertEqual(proc.returncode, 0)
        self.assertEqual(proc.stdout, "")

    def test_outside_repo_path_abstains_under_all_mode(self):
        """all：仓库外的 path 型 → stdout 空（弃权）。"""
        self.write_project_config("all")
        proc = self.run_hook(self.event_path(self.outside_path()))
        self.assertEqual(proc.returncode, 0)
        self.assertEqual(proc.stdout, "")

    def test_corrupt_project_config_abstains(self):
        """配置文件内容为 "{ not json" → stdout 空，stderr 提示配置无法
        读取（config_unreadable）。"""
        self.write_raw_project_config("{ not json")
        proc = self.run_hook(self.event_path(self.in_path()))
        self.assertEqual(proc.returncode, 0)
        self.assertEqual(proc.stdout, "")
        self.assertIn("config_unreadable", proc.stderr)
        self.assertIn("cannot be read", proc.stderr)

    def test_wrong_case_off_value_abstains(self):
        """配置为 {"auto_approve_workflow": "Off"} → stdout 空（弃权，
        stderr 报 config_unreadable——合法取值恰为小写字符串）。"""
        self.write_project_config("Off")
        proc = self.run_hook(self.event_path(self.in_path()))
        self.assertEqual(proc.returncode, 0)
        self.assertEqual(proc.stdout, "")
        self.assertIn("config_unreadable", proc.stderr)
        self.assertIn("cannot be read", proc.stderr)

    def test_boolean_true_config_abstains(self):
        """配置为 {"auto_approve_workflow": true} → stdout 空（弃权，
        stderr 报 config_unreadable——布尔不是模式）。"""
        self.write_project_config(True)
        proc = self.run_hook(self.event_path(self.in_path()))
        self.assertEqual(proc.returncode, 0)
        self.assertEqual(proc.stdout, "")
        self.assertIn("config_unreadable", proc.stderr)
        self.assertIn("cannot be read", proc.stderr)


if __name__ == "__main__":
    unittest.main()
