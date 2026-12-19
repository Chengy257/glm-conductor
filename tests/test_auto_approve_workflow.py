#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""hooks/permission_request_workflow.py v3.2 判定链回归（全分支）。

v3.2 合同（判定链十步，顺序固定；任一不过即弃权 = stdout 空 + exit 0）：
配置只经 runtime.config 的单一实现解析，用户级是上限（取值序
off < conductor < path < all，项目文件只能下调、最高到缺省 conductor）；
conductor 档（缺省档）要求仓库根 ∈ trusted_workspaces（仅用户级清单）
且提交路径是绝对路径、且 realpath 归一后等于「账本里一条活预约批次登记
的脚本」——活预约 = reservation == "reserved"、批次 run 不在途（没有
run 或 run.state 已终结——在途批次的脚本再放行会并发出两份 Worker）且
所属任务 status 是 active（waiting_user 的暂停 / 停泊任务整个跳过）；
账本在会话工作区 .glm-conductor/tasks/ 下，terminal / needs_migration /
orphaned 桶不参与匹配；命中即确凿证据放行（即使别的任务文件损坏），无
命中且 corrupt 非空或读取异常 → ledger_unreadable（不猜）；path 档在
Windows Python 3.7 上对经过 reparse point（junction / 目录符号链接，
realpath 不解析）的路径弃权 path_unresolved_link；stdin 按 UTF-8 字节
读入再解码、stderr 观测行经 sys.stderr.buffer 写 UTF-8（Windows 区域
编码文本流会解坏非 ASCII 路径，修复轮 1 口径）；任何分支都不输出拒绝
决策、退出码恒 0。

harness：子进程直调 permission_request_workflow.py + tempfile 仓库 +
tempfile home，经 ZCODE_PROJECT_DIR 与 GLM_CONDUCTOR_HOME 注入隔离，绝不
触碰真实用户目录与真实仓库 .glm-conductor/。任务账本用「自备最小装置」
手写（schema 3 + status + batches 的最小 state.json）：钩子侧只读
discovery / load_state / batches，不经任何 writer 正门，所以本文件零 git
依赖、不 import runtime。仅 Python 3 标准库，3.7 兼容语法。

运行：
    cd <repo_root> && PYTHONUTF8=1 python3 -m unittest tests.test_auto_approve_workflow -v
"""

import ast
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

# 被测钩子脚本：仓库根 plugins/glm-conductor/hooks/permission_request_workflow.py
HOOK_PATH = (Path(__file__).resolve().parents[1]
             / "plugins/glm-conductor/hooks/permission_request_workflow.py")

# 放行单行 JSON 黄金形态（接口定义：紧凑分隔符 + 尾随换行；硬编码基线
# 逐字节比对，绝不 import 实现常量——实现漂移即测试红）。第三段 %s 是
# conductor 档的 message 附加段（非 conductor 放行为空串）
ALLOW_GOLDEN_TEMPLATE = (
    '{"hookSpecificOutput":{"hookEventName":"PermissionRequest",'
    '"decision":{"behavior":"allow","message":"glm-conductor '
    'auto-approve (config auto_approve_workflow=%s, %s submission)%s"}},'
    '"suppressOutput":true}')


class HookCase(unittest.TestCase):
    """钩子判定链基座：tempfile 仓库（ZCODE_PROJECT_DIR 注入）+
    tempfile home（GLM_CONDUCTOR_HOME 隔离注入）。"""

    def setUp(self):
        self.home = tempfile.mkdtemp(prefix="glm-autoapprove-home-")
        self.addCleanup(shutil.rmtree, self.home, True)
        self.repo = tempfile.mkdtemp(prefix="glm-autoapprove-repo-")
        self.addCleanup(shutil.rmtree, self.repo, True)

    # —— 配置 fixture（项目级 / 用户级 / 原始损坏文件） ——

    def write_project_config_dict(self, payload):
        """以原样 dict 写项目配置（值原样落盘——布尔、非法字符串等取值
        合法性判别是钩子的被测行为）。"""
        cfg_dir = os.path.join(self.repo, ".glm-conductor")
        if not os.path.isdir(cfg_dir):
            os.makedirs(cfg_dir)
        with open(os.path.join(cfg_dir, "config.json"), "w",
                  encoding="utf-8") as fh:
            json.dump(payload, fh)

    def write_project_config(self, value):
        """写 <repo>/.glm-conductor/config.json 只含 auto_approve_workflow。"""
        self.write_project_config_dict({"auto_approve_workflow": value})

    def write_raw_project_config(self, text):
        """直写项目配置文件原文（构造损坏 / 非对象 JSON / 目录占位）。"""
        cfg_dir = os.path.join(self.repo, ".glm-conductor")
        if not os.path.isdir(cfg_dir):
            os.makedirs(cfg_dir)
        with open(os.path.join(cfg_dir, "config.json"), "w",
                  encoding="utf-8") as fh:
            fh.write(text)

    def write_user_config_dict(self, payload):
        """以原样 dict 写用户级 config.json（GLM_CONDUCTOR_HOME 指向临时 home）。"""
        with open(os.path.join(self.home, "config.json"), "w",
                  encoding="utf-8") as fh:
            json.dump(payload, fh)

    def write_user_config(self, value):
        """写用户级 config.json 只含 auto_approve_workflow。"""
        self.write_user_config_dict({"auto_approve_workflow": value})

    def trust_repo(self):
        """把临时仓库加进用户级 trusted_workspaces（信任清单仅用户级）。"""
        cfg = {"trusted_workspaces": [self.repo]}
        if os.path.isfile(os.path.join(self.home, "config.json")):
            with open(os.path.join(self.home, "config.json"), "r",
                      encoding="utf-8") as fh:
                current = json.load(fh)
            current.update(cfg)
            cfg = current
        self.write_user_config_dict(cfg)

    # —— 任务账本 fixture（自备最小装置：手写 state.json，零 git 依赖） ——

    @staticmethod
    def reserved_batch(script, batch=1, reservation="reserved", run=None,
                       submit="not_submitted"):
        """构造一条批次记录（恰九键，形状与 v3.2 合同一致）；run 可选附
        run 事实 dict（在途批次口径用例）、submit 可选覆写（未知提交
        口径用例），缺省 not_submitted，已有用例不受影响。"""
        return {
            "batch": batch,
            "kind": "implement",
            "blocks": [],
            "script": script,
            "compiled_at": "2026-01-01T00:00:00Z",
            "depends_on_batches": [],
            "reservation": reservation,
            "submit": submit,
            "run": run,
        }

    def write_ledger_task(self, task_id, batches, status="active"):
        """手写最小 v3.2 账本任务目录（schema 3 + status + batches）。

        钩子只读 discovery / load_state / batches，不经任何 writer 正门，
        所以最小形状足以驱动 conductor 档的账本扫描。status 传
        "completed" 即得 terminal 桶任务（预约残留不参与匹配）。
        """
        task_dir = os.path.join(self.repo, ".glm-conductor", "tasks",
                                task_id)
        os.makedirs(task_dir, exist_ok=True)
        payload = {"schema": 3, "task_id": task_id, "status": status,
                   "goal": "hook fixture task", "batches": batches}
        with open(os.path.join(task_dir, "state.json"), "w",
                  encoding="utf-8") as fh:
            json.dump(payload, fh)

    def write_corrupt_ledger_task(self, task_id):
        """手写损坏任务目录（state.json 非 JSON → corrupt 桶）。"""
        task_dir = os.path.join(self.repo, ".glm-conductor", "tasks",
                                task_id)
        os.makedirs(task_dir, exist_ok=True)
        with open(os.path.join(task_dir, "state.json"), "w",
                  encoding="utf-8") as fh:
            fh.write("{ not json")

    def write_legacy_ledger_task(self, task_id):
        """手写 pre-3.2 旧账本任务目录（schema 键缺失 → needs_migration 桶）。"""
        task_dir = os.path.join(self.repo, ".glm-conductor", "tasks",
                                task_id)
        os.makedirs(task_dir, exist_ok=True)
        payload = {"task_id": task_id, "status": "active",
                   "worker_model": "account:team-a/GLM-5.3-Flash"}
        with open(os.path.join(task_dir, "state.json"), "w",
                  encoding="utf-8") as fh:
            json.dump(payload, fh)

    # —— 执行装置 ——

    def run_hook(self, stdin_text, with_project_dir=True, cwd=None):
        """子进程直调钩子（UTF-8 解码；ZCODE_PROJECT_DIR 指向临时仓库；
        with_project_dir=False 剥离 ZCODE_PROJECT_DIR——repo_root 回退
        cwd 口径用例；cwd 缺省继承测试进程 cwd）。"""
        env = dict(os.environ, PYTHONUTF8="1",
                   GLM_CONDUCTOR_HOME=self.home)
        if with_project_dir:
            env["ZCODE_PROJECT_DIR"] = str(self.repo)
        else:
            env.pop("ZCODE_PROJECT_DIR", None)
        return subprocess.run(
            [sys.executable, str(HOOK_PATH)],
            input=stdin_text, text=True, capture_output=True,
            encoding="utf-8", errors="replace", env=env, cwd=cwd)

    def run_hook_bytes(self, payload_bytes, extra_env=None):
        """按字节喂 stdin 载荷（宿主写 UTF-8 的真实形态）：input 传
        bytes，env 里剔除 PYTHONUTF8 / PYTHONIOENCODING（测试进程自己的
        环境可能带着 PYTHONUTF8=1，不能继承——子进程回落区域编码，本机
        即 cp936，正是修复轮 1 要修的解码口径），其余与 run_hook 相同；
        stdout / stderr 按 UTF-8 replace 解码后返回。"""
        env = {key: value for key, value in os.environ.items()
               if key not in ("PYTHONUTF8", "PYTHONIOENCODING")}
        env["GLM_CONDUCTOR_HOME"] = self.home
        env["ZCODE_PROJECT_DIR"] = str(self.repo)
        if extra_env:
            env.update(extra_env)
        proc = subprocess.run(
            [sys.executable, str(HOOK_PATH)],
            input=payload_bytes, capture_output=True, env=env)
        # 解码后把 \r\n 归一回 \n：子进程 stdout 是 Windows 文本模式管道，
        # write("\n") 落盘成 \r\n——与 run_hook 的 text=True 读取侧
        # universal-newlines 行为对齐（决策契约是「恰一行 JSON」，\r 是
        # 管道伪影，不是契约字节）
        return subprocess.CompletedProcess(
            proc.args, proc.returncode,
            stdout=proc.stdout.decode("utf-8", "replace").replace(
                "\r\n", "\n"),
            stderr=proc.stderr.decode("utf-8", "replace").replace(
                "\r\n", "\n"))

    # —— 事件构造 ——

    def event(self, tool_input, event_name="PermissionRequest",
              tool_name="CreateWorkflow", ensure_ascii=True):
        """构造 PermissionRequest 事件 payload 字符串（toolInput 原样
        注入；ensure_ascii=False 时非 ASCII 字符原样保留，供 bytes 装置
        喂原始 UTF-8 字节——转义成 \\uXXXX 的纯 ASCII 载荷喂不出区域编
        码解坏的问题）。"""
        return json.dumps({"hookEventName": event_name,
                           "toolName": tool_name,
                           "toolInput": tool_input},
                          ensure_ascii=ensure_ascii)

    def event_path(self, path, ensure_ascii=True):
        """path 型提交：toolInput.path 非空 str（ensure_ascii=False 时
        非 ASCII 路径原样保留）。"""
        return self.event({"path": path}, ensure_ascii=ensure_ascii)

    def event_inline(self, script='print("hi")'):
        """内联型提交：toolInput.script，无 path / saved。"""
        return self.event({"script": script})

    def event_saved(self, saved={"name": "deploy"}):
        """saved 型提交：toolInput.saved 是 dict。"""
        return self.event({"saved": saved})

    # —— 路径 fixture ——

    def script_path(self, name="compiled.mjs", sub=("gen",)):
        """仓库根之内的脚本路径（默认 gen/，可传任意子目录）。"""
        return os.path.join(self.repo, *sub, name)

    def outside_path(self, name="compiled.mjs"):
        """仓库根之外的脚本路径（临时仓库父目录下的兄弟目录）。"""
        return os.path.join(os.path.dirname(self.repo),
                            "elsewhere", name)

    @staticmethod
    def canonical(path):
        """观测行里 path_real 的口径（与钩子 _canonical 同构）：realpath
        归一 + Windows normcase（盘符与大小写）。"""
        resolved = os.path.realpath(path)
        if os.name == "nt":
            resolved = os.path.normcase(resolved)
        return resolved

    def make_symlink(self, target, link, target_is_directory=False):
        """建符号链接（Windows 无特权环境 os.symlink 可能失败 → skipTest）；
        target_is_directory 原样传给 os.symlink（POSIX 上忽略）。"""
        try:
            os.symlink(target, link, target_is_directory=target_is_directory)
        except (OSError, NotImplementedError):
            self.skipTest(
                "os.symlink unavailable (Windows symlink privilege); "
                "skip symlink case")
        return link

    # —— 契约断言 ——

    def assert_abstain(self, result, reason, detail_parts=(),
                       stderr_lines=1):
        """弃权契约：exit 0 + stdout 空 + stderr 恰 stderr_lines 行、首行
        `PERMISSION_HOOK abstain: reason=<code> detail=…`；detail_parts
        为 detail 必含的子串（观测面判别锚）。"""
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, "")
        self.assertEqual(
            result.stderr.count("\n"), stderr_lines,
            "弃权 stderr 应恰 %d 行: %r" % (stderr_lines, result.stderr))
        self.assertTrue(
            result.stderr.startswith(
                "PERMISSION_HOOK abstain: reason=%s detail=" % (reason,)),
            "reason 码不符: %r" % (result.stderr,))
        for part in detail_parts:
            self.assertIn(part, result.stderr)
        self.assertNotIn("ENFORCEMENT DEGRADED", result.stderr)

    def assert_allow(self, result, mode, kind, task_id=None, batch=None):
        """放行契约：exit 0 + stdout 恰为接口定义的单行 JSON——先逐字节
        比对黄金串（含尾随换行），再 json.loads 断言 decision-only 三层
        键形状闭合（无 permissionUpdates / updatedPermissions /
        updatedInput 等持久化面词汇）；stderr 恰一行
        `PERMISSION_HOOK allow: mode=<mode> kind=<kind> repo_root=<root>
        repo_root_source=<源>`（conductor 档末尾附 task=/batch=）。"""
        self.assertEqual(result.returncode, 0, result.stderr)
        suffix = "" if task_id is None else " task %s batch %s" % (
            task_id, batch)
        golden = ALLOW_GOLDEN_TEMPLATE % (mode, kind, suffix)
        self.assertEqual(result.stdout, golden + "\n")
        payload = json.loads(result.stdout)
        # 顶层仅两键：decision-only——无持久化面词汇
        self.assertEqual(sorted(payload.keys()),
                         ["hookSpecificOutput", "suppressOutput"])
        self.assertIs(payload["suppressOutput"], True)
        for forbidden in ("permissionUpdates", "updatedPermissions",
                          "updatedInput"):
            self.assertNotIn(forbidden, payload)
        block = payload["hookSpecificOutput"]
        self.assertEqual(sorted(block.keys()),
                         ["decision", "hookEventName"])
        self.assertEqual(block["hookEventName"], "PermissionRequest")
        decision = block["decision"]
        self.assertEqual(sorted(decision.keys()), ["behavior", "message"])
        self.assertEqual(decision["behavior"], "allow")
        # message 精确闭合（含 auto_approve_workflow=<mode>、kind 与
        # conductor 档的 task/batch 附加段）
        self.assertEqual(
            decision["message"],
            "glm-conductor auto-approve "
            "(config auto_approve_workflow=%s, %s submission)%s"
            % (mode, kind, suffix))
        # 观测行（恰一行 allow：mode / kind / repo_root / 来源四元组齐备；
        # conductor 档末尾附 task=/batch=）
        self.assertEqual(result.stderr.count("\n"), 1,
                         "放行 stderr 应恰一行: %r" % (result.stderr,))
        self.assertTrue(result.stderr.startswith(
            "PERMISSION_HOOK allow: mode=%s kind=%s "
            "repo_root=%s repo_root_source=ZCODE_PROJECT_DIR"
            % (mode, kind, self.repo)), result.stderr)
        if task_id is None:
            self.assertNotIn("task=", result.stderr)
            self.assertNotIn("batch=", result.stderr)
        else:
            self.assertIn(" task=%s batch=%s" % (task_id, batch),
                          result.stderr)
        return payload


class ModeLadderTest(HookCase):
    """四档各自的行为（off / conductor / path / all）。"""

    def test_off_mode_abstains_all_three_kinds(self):
        # 用户级 off → 一律弃权 disabled（三种提交类型同口径）
        self.write_user_config("off")
        for payload in (self.event_path(self.script_path()),
                        self.event_inline(), self.event_saved()):
            self.assert_abstain(
                self.run_hook(payload), "disabled",
                detail_parts=("auto_approve_workflow=off",))

    def test_all_mode_allows_all_three_kinds(self):
        # 用户级 all → 三种提交放行（含仓库外的 path 型——all 档不问边界）
        self.write_user_config("all")
        self.assert_allow(self.run_hook(self.event_path(self.script_path())),
                          "all", "path")
        self.assert_allow(self.run_hook(self.event_path(
            self.outside_path())), "all", "path")
        self.assert_allow(self.run_hook(self.event_inline()),
                          "all", "inline")
        self.assert_allow(self.run_hook(self.event_saved()),
                          "all", "saved")

    def test_all_mode_ignores_ledger_state(self):
        # all 档不读账本：账本里有损坏任务也照常放行
        self.write_user_config("all")
        self.write_corrupt_ledger_task("broken-1")
        self.assert_allow(self.run_hook(self.event_path(self.script_path())),
                          "all", "path")

    def test_path_mode_allows_absolute_inside_repo(self):
        # 用户级 path → 仓库内绝对路径放行
        self.write_user_config("path")
        self.assert_allow(self.run_hook(self.event_path(self.script_path())),
                          "path", "path")

    def test_path_mode_allows_relative_resolved_against_repo_root(self):
        # path 档相对路径以 ZCODE_PROJECT_DIR 为基准归一 → 仓库内相对
        # 路径放行（v3.1 按进程 cwd 归一、仓库内相对路径必弃权）
        self.write_user_config("path")
        self.assert_allow(
            self.run_hook(self.event_path(
                os.path.join("gen", "compiled.mjs"))), "path", "path")

    def test_path_mode_abstains_outside_repo(self):
        # path 档仓库外绝对路径 → path_outside
        self.write_user_config("path")
        self.assert_abstain(
            self.run_hook(self.event_path(self.outside_path())),
            "path_outside",
            detail_parts=("path_raw=%r" % (self.outside_path(),),
                          "path_real=%r" % (self.canonical(
                              self.outside_path()),),
                          "repo_root=%r" % (self.repo,),
                          "repo_root_source=ZCODE_PROJECT_DIR"))

    def test_path_mode_abstains_repo_root_itself(self):
        # path 归一后等于 root 本身 → 不算「之内」，弃权 path_outside
        self.write_user_config("path")
        self.assert_abstain(
            self.run_hook(self.event_path(self.repo)), "path_outside")

    def test_path_mode_symlink_escape_abstains(self):
        # 仓库内符号链接指向仓库外 → realpath 归一逃出 root → path_outside
        self.write_user_config("path")
        outside = self.outside_path()
        os.makedirs(os.path.dirname(outside), exist_ok=True)
        with open(outside, "w", encoding="utf-8") as fh:
            fh.write("print('outside')\n")
        link = os.path.join(self.repo, "gen", "escape.mjs")
        os.makedirs(os.path.dirname(link), exist_ok=True)
        self.make_symlink(outside, link)
        self.assert_abstain(
            self.run_hook(self.event_path(link)), "path_outside")

    def test_path_mode_dir_symlink_escape_abstains(self):
        # 仓库内目录符号链接指向仓库外目录（提交 <repo>/<link>/evil.ts）
        # → realpath 解析后跑到仓库外 → path_outside。POSIX 用例：链接建
        # 不出 → skipTest；Windows 的同类盲区由 junction 用例覆盖
        if os.name == "nt":
            self.skipTest(
                "POSIX-only case; Windows junction covers the same blind "
                "spot in test_path_mode_windows_junction_not_allowed")
        self.write_user_config("path")
        outside_dir = os.path.join(os.path.dirname(self.repo),
                                   "symlink-outside-dir")
        os.makedirs(outside_dir, exist_ok=True)
        with open(os.path.join(outside_dir, "evil.ts"), "w",
                  encoding="utf-8") as fh:
            fh.write("print('outside')\n")
        self.addCleanup(shutil.rmtree, outside_dir, True)
        link = os.path.join(self.repo, "gen", "dlink")
        os.makedirs(os.path.dirname(link), exist_ok=True)
        self.make_symlink(outside_dir, link, target_is_directory=True)
        self.assert_abstain(
            self.run_hook(self.event_path(os.path.join(link, "evil.ts"))),
            "path_outside")

    def test_path_mode_windows_junction_not_allowed(self):
        # Windows junction（mklink /J，不需要管理员）：提交 junction 下
        # 的脚本 → Python 3.7（realpath 不解析 junction，本机实测）→
        # path_unresolved_link；Python 3.8+（realpath 已解析）→
        # path_outside。两种结果都断言「没有放行」；建不出 junction →
        # skipTest
        if os.name != "nt":
            self.skipTest("junction is Windows-only")
        self.write_user_config("path")
        outside_dir = os.path.join(os.path.dirname(self.repo),
                                   "junction-outside-dir")
        os.makedirs(outside_dir, exist_ok=True)
        with open(os.path.join(outside_dir, "evil.ts"), "w",
                  encoding="utf-8") as fh:
            fh.write("print('outside')\n")
        self.addCleanup(shutil.rmtree, outside_dir, True)
        link = os.path.join(self.repo, "gen", "jlink")
        os.makedirs(os.path.dirname(link), exist_ok=True)
        made = subprocess.run(
            ["cmd", "/c", "mklink", "/J", link, outside_dir],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        if made.returncode != 0:
            self.skipTest("mklink /J unavailable; skip junction case")
        # 清理时先摘 junction 本身（os.rmdir 不跟进目标目录；对 junction
        # 本身 shutil.rmtree 会跟进并清掉目标目录的内容），再交给夹具的
        # 常规清理
        def remove_junction():
            try:
                os.rmdir(link)
            except OSError:
                pass
        self.addCleanup(remove_junction)
        submission = os.path.join(link, "evil.ts")
        result = self.run_hook(self.event_path(submission))
        if sys.version_info >= (3, 8):
            self.assert_abstain(result, "path_outside")
        else:
            self.assert_abstain(result, "path_unresolved_link",
                                detail_parts=("link=",))

    def test_path_mode_abstains_inline_and_saved(self):
        # path 档：inline / saved → non_path_submission（detail 点名 kind）
        self.write_user_config("path")
        self.assert_abstain(
            self.run_hook(self.event_inline()), "non_path_submission",
            detail_parts=("kind=inline",))
        self.assert_abstain(
            self.run_hook(self.event_saved()), "non_path_submission",
            detail_parts=("kind=saved",))

    def test_empty_path_string_treated_as_inline(self):
        # path 是空 str → 非「非空 str」，落到 saved/inline 判定
        tool_input = {"path": ""}
        self.write_user_config("all")
        self.assert_allow(self.run_hook(self.event(tool_input)),
                          "all", "inline")
        self.write_user_config("path")
        self.assert_abstain(
            self.run_hook(self.event(tool_input)), "non_path_submission",
            detail_parts=("kind=inline",))

    def test_saved_non_dict_treated_as_inline(self):
        # saved 非 dict（字符串）→ 不构成 saved 型，落到内联型
        tool_input = {"saved": "deploy"}
        self.write_user_config("all")
        self.assert_allow(self.run_hook(self.event(tool_input)),
                          "all", "inline")
        self.write_user_config("path")
        self.assert_abstain(
            self.run_hook(self.event(tool_input)), "non_path_submission",
            detail_parts=("kind=inline",))


class DefaultConductorTest(HookCase):
    """两层都未设置 → 缺省 conductor 档（用户级上限的缺省值）。"""

    def test_no_config_files_default_is_conductor(self):
        # 无任何配置文件：仓库内路径、未信任 → workspace_untrusted（不是
        # v3.1 的缺省 all 放行）
        self.assert_abstain(
            self.run_hook(self.event_path(self.script_path())),
            "workspace_untrusted",
            detail_parts=("path_raw=", "path_real=", "repo_root="))

    def test_default_conductor_abstains_inline_and_saved(self):
        # 缺省 conductor 档：inline / saved 在信任门之前就被第 8 步拦下
        # 吗？——不：第 8 步在第 10 步（信任门）之前 → non_path_submission
        self.assert_abstain(self.run_hook(self.event_inline()),
                            "non_path_submission")
        self.assert_abstain(self.run_hook(self.event_saved()),
                            "non_path_submission")

    def test_default_conductor_relative_path_abstains(self):
        # 缺省 conductor 档：仓库内相对路径 → relative_path？——不：信任门
        # 在前 → 未信任仓库先报 workspace_untrusted
        self.assert_abstain(
            self.run_hook(self.event_path(
                os.path.join("gen", "compiled.mjs"))),
            "workspace_untrusted")


class ConfigCeilingTest(HookCase):
    """auto_approve_workflow 的用户级上限合成：项目只能下调、最高到缺省
    conductor，不能放大；用户显式 off 永远 disabled。"""

    def test_user_off_project_all_still_off(self):
        # 用户 off + 项目 all → 上限 = off，项目不能放大 → disabled
        #（v3.1 项目优先、会被放大成 all——本块要修的核心口径差）
        self.write_user_config("off")
        self.write_project_config("all")
        self.assert_abstain(
            self.run_hook(self.event_inline()), "disabled")

    def test_user_off_project_path_still_off(self):
        self.write_user_config("off")
        self.write_project_config("path")
        self.assert_abstain(
            self.run_hook(self.event_path(self.script_path())), "disabled")

    def test_user_all_project_off_lowers_to_off(self):
        # 项目把用户 all 压到 off → disabled
        self.write_user_config("all")
        self.write_project_config("off")
        self.assert_abstain(
            self.run_hook(self.event_path(self.script_path())), "disabled")

    def test_user_path_project_conductor_lowers_to_conductor(self):
        # 项目把用户 path 压到 conductor → conductor
        self.write_user_config("path")
        self.write_project_config("conductor")
        self.assert_abstain(
            self.run_hook(self.event_path(self.script_path())),
            "workspace_untrusted")

    def test_user_all_alone_raises_to_all(self):
        # 用户级显式 all（项目未设置）→ all（上限就是用户显式值）
        self.write_user_config("all")
        self.assert_allow(self.run_hook(self.event_inline()),
                          "all", "inline")

    def test_both_unset_defaults_conductor(self):
        # 两层都未设置（项目文件合法存在但不含该键）→ 缺省 conductor
        self.write_project_config_dict({"worker_model":
                                        "account:team-a/GLM-5.3-Flash"})
        self.assert_abstain(
            self.run_hook(self.event_path(self.script_path())),
            "workspace_untrusted")

    def test_project_all_alone_cannot_raise_above_default(self):
        # 项目级单方面 all（用户未设置）→ 上限是缺省 conductor → conductor
        #（v3.1 项目优先、直接 all 放行——被移除的放大通道）
        self.write_project_config("all")
        self.assert_abstain(
            self.run_hook(self.event_inline()), "non_path_submission")

    def test_project_path_alone_cannot_raise_above_default(self):
        # 项目级单方面 path → 上限是缺省 conductor → conductor
        self.write_project_config("path")
        self.assert_abstain(
            self.run_hook(self.event_path(self.script_path())),
            "workspace_untrusted")

    def test_user_conductor_project_absent_is_conductor(self):
        # 用户显式 conductor + 项目未设置 → conductor
        self.write_user_config("conductor")
        self.assert_abstain(
            self.run_hook(self.event_path(self.script_path())),
            "workspace_untrusted")


class ConductorModeTest(HookCase):
    """conductor 档（缺省档）的信任门、路径门与账本预约匹配。

    账本用自备最小装置（手写 state.json）；信任经用户级 trusted_workspaces。
    """

    def prepare_trusted(self):
        """信任临时仓库（conductor 档用例的公共前置）。"""
        self.trust_repo()

    def test_untrusted_abstains_workspace_untrusted(self):
        # 已配置路径提交、仓库未信任 → workspace_untrusted（宿主确认卡
        # 照常弹出）；detail 点名 path_raw / path_real / repo_root
        self.assert_abstain(
            self.run_hook(self.event_path(self.script_path())),
            "workspace_untrusted",
            detail_parts=("path_raw=%r" % (self.script_path(),),
                          "path_real=%r" % (self.canonical(
                              self.script_path()),),
                          "repo_root=%r" % (self.repo,),
                          "repo_root_source=ZCODE_PROJECT_DIR"))

    def test_trusted_without_any_task_abstains_script_not_reserved(self):
        # 已信任但账本里没有任何任务 → script_not_reserved
        self.prepare_trusted()
        self.assert_abstain(
            self.run_hook(self.event_path(self.script_path())),
            "script_not_reserved",
            detail_parts=("path_raw=", "path_real=", "repo_root="))

    def test_reserved_script_absolute_path_allows(self):
        # 已信任 + 账本里活预约批次登记的脚本绝对路径 → 放行；message 含
        # task 与 batch（黄金串逐字节闭合）
        self.prepare_trusted()
        script = self.script_path(sub=("gen",))
        self.write_ledger_task(
            "task-a1b2c3", [self.reserved_batch(script, batch=1)])
        self.assert_allow(
            self.run_hook(self.event_path(script)),
            "conductor", "path", task_id="task-a1b2c3", batch=1)

    def test_second_batch_reserved_allows(self):
        # 命中不必是 1 号批次：2 号批次活预约同样放行（观测行与 message
        # 报登记的批次号）
        self.prepare_trusted()
        script = self.script_path(sub=("gen",))
        self.write_ledger_task(
            "task-a1b2c3",
            [self.reserved_batch(self.script_path(sub=("old",)), batch=1,
                                 reservation="released"),
             self.reserved_batch(script, batch=2)])
        self.assert_allow(
            self.run_hook(self.event_path(script)),
            "conductor", "path", task_id="task-a1b2c3", batch=2)

    def test_registered_but_not_reserved_abstains(self):
        # 同一仓库另一任务登记了同一路径但 reservation 不是 reserved →
        # script_not_reserved（预约的事实是 reserved 批次，不是登记）
        self.prepare_trusted()
        script = self.script_path(sub=("gen",))
        self.write_ledger_task(
            "task-a1b2c3",
            [self.reserved_batch(script, batch=1, reservation="none")])
        self.assert_abstain(
            self.run_hook(self.event_path(script)), "script_not_reserved")

    def test_released_reservation_abstains(self):
        # reservation == "released"（明确未提交 / 被拒而释放）→ 弃权
        self.prepare_trusted()
        script = self.script_path(sub=("gen",))
        self.write_ledger_task(
            "task-a1b2c3",
            [self.reserved_batch(script, batch=1, reservation="released")])
        self.assert_abstain(
            self.run_hook(self.event_path(script)), "script_not_reserved")

    def test_terminal_task_leftover_reservation_abstains(self):
        # 已收尾任务（status completed）里残留的 reserved 批次不算——
        # terminal 桶不参与匹配 → script_not_reserved
        self.prepare_trusted()
        script = self.script_path(sub=("gen",))
        self.write_ledger_task(
            "task-a1b2c3",
            [self.reserved_batch(script, batch=1)], status="completed")
        self.assert_abstain(
            self.run_hook(self.event_path(script)), "script_not_reserved")

    def test_waiting_user_task_reservation_abstains(self):
        # waiting_user（暂停 / 停泊）任务 → 账本扫描整个跳过 →
        # script_not_reserved（规格 3.7：暂停阻止新派发；修复前旧用例把
        # 「暂停任务的残留预约脚本放行」钉成了合同，已按新合同改写）
        self.prepare_trusted()
        script = self.script_path(sub=("gen",))
        self.write_ledger_task(
            "task-a1b2c3",
            [self.reserved_batch(script, batch=1)], status="waiting_user")
        self.assert_abstain(
            self.run_hook(self.event_path(script)), "script_not_reserved")

    def test_in_flight_run_batch_script_abstains(self):
        # reserved 批次 run.state == "running"（在途）→ 预约仍被这次 run
        # 占用 → script_not_reserved（修复前只看 reservation ==
        # "reserved" → 放行 → 宿主上并发出两份 Worker 写同一批文件）
        self.prepare_trusted()
        script = self.script_path(sub=("gen",))
        self.write_ledger_task("task-a1b2c3", [self.reserved_batch(
            script, batch=1,
            run={"run_id": "run-1", "state": "running",
                 "stop_reason": None})])
        self.assert_abstain(
            self.run_hook(self.event_path(script)), "script_not_reserved")

    def test_unknown_run_state_batch_script_abstains(self):
        # run.state == "unknown"（非终结——可能仍在运行）→ 同样不算命中
        # → script_not_reserved
        self.prepare_trusted()
        script = self.script_path(sub=("gen",))
        self.write_ledger_task("task-a1b2c3", [self.reserved_batch(
            script, batch=1,
            run={"run_id": "run-9", "state": "unknown",
                 "stop_reason": None})])
        self.assert_abstain(
            self.run_hook(self.event_path(script)), "script_not_reserved")

    def test_unknown_submit_batch_script_abstains(self):
        # reserved + submit == "unknown" + run None（提交结果未知——可能
        # 正有一个未核实的 run 在写）→ 不算命中 → script_not_reserved
        # （合同 2.9：未知提交按可能正在执行对待；修复前只看 run 在途，
        # 未知提交且 run None 的批次仍被自动放行，两份 Worker 并发写同
        # 一批文件）
        self.prepare_trusted()
        script = self.script_path(sub=("gen",))
        self.write_ledger_task("task-a1b2c3", [self.reserved_batch(
            script, batch=1, submit="unknown")])
        self.assert_abstain(
            self.run_hook(self.event_path(script)), "script_not_reserved")

    def test_released_then_reserved_batch_allows(self):
        # 未知提交的合法出口（核实到 run 就 launch 绑定；确认没有 run
        # 就 reserve --release 复位 submit、重新 reserve）之后，同一脚
        # 本再提交照旧放行——夹具按该顺序重写账本盘面：先 unknown
        # （弃权），再释放复位后重新预约（reserved + not_submitted，
        # 恢复命中）
        self.prepare_trusted()
        script = self.script_path(sub=("gen",))
        self.write_ledger_task("task-a1b2c3", [self.reserved_batch(
            script, batch=1, submit="unknown")])
        self.assert_abstain(
            self.run_hook(self.event_path(script)), "script_not_reserved")
        # 确认没有 run：--release（submit 复位回 not_submitted）后重新
        # reserve → 盘面回到 reserved + not_submitted
        self.write_ledger_task(
            "task-a1b2c3",
            [self.reserved_batch(script, batch=1, submit="not_submitted")])
        self.assert_allow(
            self.run_hook(self.event_path(script)),
            "conductor", "path", task_id="task-a1b2c3", batch=1)

    def test_terminal_run_batch_script_allows(self):
        # run 已终结（stopped）→ 照旧命中 → 放行（同一批次在前一个 run
        # 结束后重新提交脚本是合法的；task / batch 附加段正确）
        self.prepare_trusted()
        script = self.script_path(sub=("gen",))
        self.write_ledger_task("task-a1b2c3", [self.reserved_batch(
            script, batch=1,
            run={"run_id": "run-2", "state": "stopped",
                 "stop_reason": "user"})])
        self.assert_allow(
            self.run_hook(self.event_path(script)),
            "conductor", "path", task_id="task-a1b2c3", batch=1)

    def test_symlink_to_reserved_script_allows(self):
        # 经符号链接指向该脚本 → realpath 归一后相等 → 放行
        self.prepare_trusted()
        script = self.script_path(sub=("gen",))
        os.makedirs(os.path.dirname(script), exist_ok=True)
        with open(script, "w", encoding="utf-8") as fh:
            fh.write("// compiled workflow\n")
        link = os.path.join(self.repo, "link.mjs")
        self.make_symlink(script, link)
        self.write_ledger_task(
            "task-a1b2c3", [self.reserved_batch(script, batch=1)])
        self.assert_allow(
            self.run_hook(self.event_path(link)),
            "conductor", "path", task_id="task-a1b2c3", batch=1)

    def test_script_outside_repo_abstains(self):
        # 已信任但脚本路径在仓库外（未登记为活预约）→ script_not_reserved
        self.prepare_trusted()
        outside = self.outside_path()
        self.write_ledger_task(
            "task-a1b2c3",
            [self.reserved_batch(self.script_path(sub=("gen",)), batch=1)])
        self.assert_abstain(
            self.run_hook(self.event_path(outside)), "script_not_reserved")

    def test_hit_wins_over_corrupt_sibling_task(self):
        # 有命中就是确凿证据：即使另一个任务文件损坏也放行
        self.prepare_trusted()
        script = self.script_path(sub=("gen",))
        self.write_ledger_task(
            "task-a1b2c3", [self.reserved_batch(script, batch=1)])
        self.write_corrupt_ledger_task("task-broken9")
        self.assert_allow(
            self.run_hook(self.event_path(script)),
            "conductor", "path", task_id="task-a1b2c3", batch=1)

    def test_no_hit_with_corrupt_task_abstains_ledger_unreadable(self):
        # 无命中且存在损坏任务文件 → 不能排除 → ledger_unreadable（detail
        # 点名损坏的任务 id）
        self.prepare_trusted()
        self.write_corrupt_ledger_task("task-broken9")
        self.assert_abstain(
            self.run_hook(self.event_path(self.script_path())),
            "ledger_unreadable",
            detail_parts=("task-broken9",))

    def test_legacy_ledger_present_no_influence(self):
        # pre-3.2 旧账本在场不影响判定：needs_migration 桶不参与——
        # 有活预约命中 → 放行；无命中 → script_not_reserved（不是
        # ledger_unreadable）
        self.prepare_trusted()
        script = self.script_path(sub=("gen",))
        self.write_legacy_ledger_task("legacy-old1")
        self.write_ledger_task(
            "task-a1b2c3", [self.reserved_batch(script, batch=1)])
        self.assert_allow(
            self.run_hook(self.event_path(script)),
            "conductor", "path", task_id="task-a1b2c3", batch=1)
        self.assert_abstain(
            self.run_hook(self.event_path(self.outside_path())),
            "script_not_reserved")

    def test_orphaned_dir_no_influence(self):
        # 无 state.json 的孤儿目录（orphaned 桶）不参与、不报错
        self.prepare_trusted()
        orphan = os.path.join(self.repo, ".glm-conductor", "tasks",
                              "orphan-1")
        os.makedirs(orphan, exist_ok=True)
        script = self.script_path(sub=("gen",))
        self.write_ledger_task(
            "task-a1b2c3", [self.reserved_batch(script, batch=1)])
        self.assert_allow(
            self.run_hook(self.event_path(script)),
            "conductor", "path", task_id="task-a1b2c3", batch=1)

    def test_smallest_batch_number_wins(self):
        # 多个命中取批次号最小的（并列取任务目录名字典序）：task-alpha
        # 2 号批次、task-beta 1 号批次都命中 → 报 task-beta batch 1
        self.prepare_trusted()
        script = self.script_path(sub=("gen",))
        self.write_ledger_task(
            "task-alpha", [self.reserved_batch(script, batch=2)])
        self.write_ledger_task(
            "task-beta", [self.reserved_batch(script, batch=1)])
        self.assert_allow(
            self.run_hook(self.event_path(script)),
            "conductor", "path", task_id="task-beta", batch=1)

    def test_relative_path_abstains_relative_path(self):
        # conductor 档只认绝对路径（compile 返回的就是绝对路径）：
        # 已信任仓库里相对路径 → relative_path（信任门已过、路径门在后）
        self.prepare_trusted()
        self.assert_abstain(
            self.run_hook(self.event_path(
                os.path.join("gen", "compiled.mjs"))),
            "relative_path",
            detail_parts=("path_raw=%r" % (
                os.path.join("gen", "compiled.mjs"),),
                "repo_root=%r" % (self.repo,),
                "repo_root_source=ZCODE_PROJECT_DIR"))

    def test_inline_and_saved_abstain_non_path_submission(self):
        # conductor 档：inline / saved → non_path_submission（第 8 步先于
        # 第 10 步的信任门——未信任仓库同弃权，原因码不变）
        self.assert_abstain(self.run_hook(self.event_inline()),
                            "non_path_submission",
                            detail_parts=("mode=conductor",))
        self.assert_abstain(self.run_hook(self.event_saved()),
                            "non_path_submission",
                            detail_parts=("mode=conductor",))


class Utf8IoTest(HookCase):
    """stdin / stderr 的 UTF-8 口径（修复轮 1 第 1 项）。

    宿主把事件载荷按 UTF-8 写进钩子的 stdin；钩子按 UTF-8 字节读入再解
    码（不再走 Windows 区域编码的文本流，本机 cp936 会把非 ASCII 路径
    解坏）。stderr 观测行同样经 sys.stderr.buffer 写 UTF-8 字节。用例一
    律用 run_hook_bytes（剔除 PYTHONUTF8 / PYTHONIOENCODING 的子进程，
    区域编码本机即 cp936）。"""

    def non_ascii_script(self):
        """仓库根下非 ASCII 目录里的真实脚本；OS / 文件系统建不出来 →
        skipTest。"""
        directory = os.path.join(self.repo, "项目")
        script = os.path.join(directory, "脚本.ts")
        try:
            os.makedirs(directory, exist_ok=True)
            with open(script, "w", encoding="utf-8") as fh:
                fh.write("// compiled workflow\n")
        except (OSError, ValueError):
            self.skipTest(
                "OS / filesystem cannot host the non-ASCII path; skip")
        return script

    def payload_bytes(self, path):
        """事件载荷的原始 UTF-8 字节（ensure_ascii=False——转义成 \\uXXXX
        的纯 ASCII 载荷喂不出区域编码解坏的问题）。"""
        return self.event_path(path, ensure_ascii=False).encode("utf-8")

    def test_non_ascii_reserved_script_bytes_payload_allows(self):
        # conductor 档端到端：临时仓库里非 ASCII 目录下的真实脚本，账本
        # reserved 批次登记的 script 就是它；用户级 = 信任该仓库 +
        # conductor。bytes 载荷 → exit 0、决策 allow（修复前：区域编码
        # 文本流把载荷解坏 → bad_payload / 路径对不上 → 弃权弹卡）
        script = self.non_ascii_script()
        self.trust_repo()
        self.write_ledger_task(
            "task-a1b2c3", [self.reserved_batch(script, batch=1)])
        self.assert_allow(
            self.run_hook_bytes(self.payload_bytes(script)),
            "conductor", "path", task_id="task-a1b2c3", batch=1)

    def test_non_ascii_path_abstain_stderr_is_utf8(self):
        # stderr 非 ASCII：detail 含非 ASCII 路径的弃权
        #（script_not_reserved）→ exit 0、恰一行 PERMISSION_HOOK abstain
        # 行、没有 traceback；路径按 UTF-8 原样可读（区域编码文本流写出
        # 的 mojibake 在 replace 解码后对不上原文）
        script = self.non_ascii_script()
        self.trust_repo()
        result = self.run_hook_bytes(self.payload_bytes(script))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, "")
        self.assertEqual(result.stderr.count("\n"), 1, result.stderr)
        self.assertTrue(result.stderr.startswith(
            "PERMISSION_HOOK abstain: reason=script_not_reserved detail="),
            result.stderr)
        self.assertNotIn("Traceback", result.stderr)
        self.assertNotIn("ENFORCEMENT DEGRADED", result.stderr)
        self.assertIn("项目", result.stderr)
        self.assertIn("脚本.ts", result.stderr)


class PathBoundaryExtrasTest(HookCase):
    """repo_root 口径与 cwd 回退（ZCODE_PROJECT_DIR 剥离用例）。"""

    def test_cwd_fallback_reports_cwd_source(self):
        # 剥离 ZCODE_PROJECT_DIR → repo_root 回退 cwd 且来源标注 cwd：
        # 用户级 off 与仓库根无关，disabled 的 detail 报 cwd 来源
        self.write_user_config("off")
        self.assert_abstain(
            self.run_hook(self.event_path(self.script_path()),
                          with_project_dir=False),
            "disabled",
            detail_parts=("repo_root_source=cwd",))

    def test_cwd_fallback_conductor_untrusted(self):
        # 剥离 ZCODE_PROJECT_DIR + 缺省 conductor：root 回退 cwd（真实
        # 仓库根，不在临时 home 信任清单内）→ workspace_untrusted，
        # detail 报 cwd 来源（本仓库 .glm-conductor/ 无 config.json，
        # 项目配置读取确定为「未提供」）
        self.assert_abstain(
            self.run_hook(self.event_path(self.script_path()),
                          with_project_dir=False),
            "workspace_untrusted",
            detail_parts=("repo_root_source=cwd",))


class ConfigUnreadableTest(HookCase):
    """配置解析失败 → config_unreadable（runtime.config 单一口径，绝不落
    回另一来源或缺省）。"""

    def test_corrupt_project_config_abstains_even_with_user_config(self):
        # 项目文件 JSON 损坏 → 弃权 config_unreadable（绝不落到用户配置）
        self.write_raw_project_config("{not-json")
        self.write_user_config("off")
        self.assert_abstain(
            self.run_hook(self.event_path(self.script_path())),
            "config_unreadable")

    def test_corrupt_project_config_without_user_still_abstains(self):
        self.write_raw_project_config("{not-json")
        self.assert_abstain(
            self.run_hook(self.event_inline()), "config_unreadable")

    def test_project_non_object_json_abstains(self):
        # 项目文件是合法 JSON 但顶层非对象（数组）→ config_unreadable
        self.write_raw_project_config("[1, 2]")
        self.assert_abstain(
            self.run_hook(self.event_path(self.script_path())),
            "config_unreadable",
            detail_parts=("must contain a JSON object",))

    def test_corrupt_user_config_abstains_when_project_silent(self):
        # 用户配置 JSON 损坏（项目配置缺失）→ 同样弃权
        with open(os.path.join(self.home, "config.json"), "w",
                  encoding="utf-8") as fh:
            fh.write("{ not json")
        self.assert_abstain(
            self.run_hook(self.event_path(self.script_path())),
            "config_unreadable")

    def test_project_invalid_string_value_abstains(self):
        # 项目值 "Off"（大小写不匹配）非法 → config_unreadable
        self.write_project_config("Off")
        self.write_user_config("off")
        self.assert_abstain(
            self.run_hook(self.event_path(self.script_path())),
            "config_unreadable")

    def test_project_invalid_int_value_abstains(self):
        # 项目值 3 非法 → config_unreadable
        self.write_project_config(3)
        self.assert_abstain(
            self.run_hook(self.event_inline()), "config_unreadable")

    def test_bool_values_abstain(self):
        # 布尔不是模式：true / false 一律 config_unreadable（项目级与
        # 用户级同口径）
        self.write_project_config(True)
        self.assert_abstain(
            self.run_hook(self.event_inline()), "config_unreadable")
        self.write_project_config(False)
        self.assert_abstain(
            self.run_hook(self.event_path(self.script_path())),
            "config_unreadable")
        self.write_user_config(True)
        self.assert_abstain(
            self.run_hook(self.event_inline()), "config_unreadable")
        self.write_user_config(False)
        self.assert_abstain(
            self.run_hook(self.event_path(self.script_path())),
            "config_unreadable")

    def test_unknown_key_in_project_config_abstains(self):
        # 项目文件含未知键 → config_unreadable（键名拼错时 CLI 拒绝，钩子
        # 不再放行）
        self.write_project_config_dict({"other_key": 1})
        self.write_user_config("off")
        self.assert_abstain(
            self.run_hook(self.event_path(self.script_path())),
            "config_unreadable",
            detail_parts=("unknown config key(s)", "other_key"))

    def test_unknown_key_in_user_config_abstains(self):
        self.write_user_config_dict({"bogus_key": True})
        self.assert_abstain(
            self.run_hook(self.event_inline()), "config_unreadable",
            detail_parts=("unknown config key(s)", "bogus_key"))

    def test_trusted_workspaces_in_project_config_abstains(self):
        # 项目级文件出现 trusted_workspaces（仅用户级键）→ config_unreadable
        self.write_project_config_dict(
            {"trusted_workspaces": [self.repo]})
        self.assert_abstain(
            self.run_hook(self.event_path(self.script_path())),
            "config_unreadable",
            detail_parts=("trusted_workspaces",))

    def test_directory_at_project_config_path_abstains(self):
        # 项目配置路径上是一个目录 → 打开目录抛 OSError → ConfigError →
        # config_unreadable
        cfg_dir = os.path.join(self.repo, ".glm-conductor")
        os.makedirs(cfg_dir)
        os.mkdir(os.path.join(cfg_dir, "config.json"))
        self.assert_abstain(
            self.run_hook(self.event_path(self.script_path())),
            "config_unreadable",
            detail_parts=("cannot read config file",))


class PayloadShapeTest(HookCase):
    """判定链前三闸与 toolInput 形状闸：非法载荷逐闸弃权且退出 0；
    toolInput 形状闸先于配置闸（判定链顺序锚）。"""

    def test_invalid_stdin_abstains(self):
        # 空串 / 非 JSON / 合法 JSON 但非 dict → 一律弃权 bad_payload
        for raw in ("", "not-json{", "[1, 2]"):
            self.assert_abstain(self.run_hook(raw), "bad_payload")

    def test_event_name_mismatch_abstains(self):
        self.assert_abstain(
            self.run_hook(self.event({"path": self.script_path()},
                                     event_name="PreToolUse")),
            "bad_event")

    def test_tool_name_mismatch_abstains(self):
        self.assert_abstain(
            self.run_hook(self.event({"path": self.script_path()},
                                     tool_name="Bash")),
            "bad_tool")

    def test_empty_payload_abstains(self):
        # 空事件 dict（键全缺）→ 弃权（首闸是 hookEventName 形状）
        self.assert_abstain(self.run_hook("{}"), "bad_event")

    def test_tool_input_not_dict_abstains(self):
        # toolInput 非 dict → bad_tool_input
        for raw_input in ("string-input", [], 7):
            self.assert_abstain(
                self.run_hook(self.event(raw_input)), "bad_tool_input")

    def test_bad_tool_input_precedes_config_gate(self):
        # 判定链顺序锚：toolInput 形状闸是第 4 步，先于第 5 步的配置闸 →
        # off + 非 dict toolInput 报 bad_tool_input（v3.1 是 off 在前报
        # disabled——顺序反转锚）
        self.write_user_config("off")
        self.assert_abstain(
            self.run_hook(self.event("string-input")), "bad_tool_input")


class RuntimeUnavailableTest(HookCase):
    """runtime 不可导入 → runtime_unavailable + ENFORCEMENT DEGRADED 一行
    + exit 0 + stdout 空（绝不猜默认模式）。"""

    def run_hook_in_tree(self, tree, stdin_text):
        """在替换插件树内运行钩子副本（PLUGIN_ROOT 接线指向该树）。"""
        env = dict(os.environ, PYTHONUTF8="1",
                   GLM_CONDUCTOR_HOME=self.home,
                   ZCODE_PROJECT_DIR=self.repo)
        env.pop("PYTHONPATH", None)
        return subprocess.run(
            [sys.executable, os.path.join(tree, "hooks",
                                          "permission_request_workflow.py")],
            input=stdin_text, text=True, capture_output=True,
            encoding="utf-8", errors="replace", env=env, cwd=tree)

    def test_missing_runtime_package_abstains_runtime_unavailable(self):
        # 插件根替换为空目录（无 runtime 包）→ runtime_unavailable；
        # stderr 两行：弃权行 + ENFORCEMENT DEGRADED；退出码 0、stdout 空
        tree = tempfile.mkdtemp(prefix="glm-autoapprove-tree-")
        self.addCleanup(shutil.rmtree, tree, True)
        os.makedirs(os.path.join(tree, "hooks"))
        shutil.copyfile(str(HOOK_PATH),
                        os.path.join(tree, "hooks",
                                     "permission_request_workflow.py"))
        payload = self.event_path(self.script_path())
        result = self.run_hook_in_tree(tree, payload)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, "")
        self.assertEqual(result.stderr.count("\n"), 2, result.stderr)
        self.assertTrue(result.stderr.startswith(
            "PERMISSION_HOOK abstain: reason=runtime_unavailable detail="),
            result.stderr)
        self.assertIn(
            "ENFORCEMENT DEGRADED: permission hook cannot load "
            "runtime.config", result.stderr)

    def test_broken_runtime_package_abstains_runtime_unavailable(self):
        # runtime 包导入期语法错误 → 同样 runtime_unavailable（导入的
        # 「任何异常」都接住，不落到 traceback 退出）
        tree = tempfile.mkdtemp(prefix="glm-autoapprove-tree-")
        self.addCleanup(shutil.rmtree, tree, True)
        os.makedirs(os.path.join(tree, "hooks"))
        shutil.copyfile(str(HOOK_PATH),
                        os.path.join(tree, "hooks",
                                     "permission_request_workflow.py"))
        runtime_dir = os.path.join(tree, "runtime")
        os.makedirs(runtime_dir)
        with open(os.path.join(runtime_dir, "__init__.py"), "w",
                  encoding="utf-8") as fh:
            fh.write("def (")
        result = self.run_hook_in_tree(tree, self.event_path(
            self.script_path()))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, "")
        self.assertEqual(result.stderr.count("\n"), 2, result.stderr)
        self.assertTrue(result.stderr.startswith(
            "PERMISSION_HOOK abstain: reason=runtime_unavailable detail="),
            result.stderr)
        self.assertIn("ENFORCEMENT DEGRADED", result.stderr)

    def test_shape_gates_precede_runtime_gate(self):
        # 顺序锚：runtime 门是第 5 步——前三闸 + toolInput 形状闸不过时
        # 不触碰 runtime（无 runtime 的插件树里同样先报形状原因码）
        tree = tempfile.mkdtemp(prefix="glm-autoapprove-tree-")
        self.addCleanup(
            shutil.rmtree, tree, True)
        os.makedirs(os.path.join(tree, "hooks"))
        shutil.copyfile(str(HOOK_PATH),
                        os.path.join(tree, "hooks",
                                     "permission_request_workflow.py"))
        for stdin_text, reason in (
                ("not-json{", "bad_payload"),
                ("{}", "bad_event"),
                (self.event({"path": self.script_path()}, tool_name="Bash"),
                 "bad_tool"),
                (self.event("string-input"), "bad_tool_input")):
            result = self.run_hook_in_tree(tree, stdin_text)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(result.stdout, "")
            self.assertTrue(result.stderr.startswith(
                "PERMISSION_HOOK abstain: reason=%s detail=" % (reason,)),
                result.stderr)
            self.assertNotIn("ENFORCEMENT DEGRADED", result.stderr)


class HookPurityTest(unittest.TestCase):
    """钩子模块纯度：顶层 import 恰 json/os/stat/sys（runtime 只在
    main() 内导入）；v3.1 私有配置读取面已删除；源码不含拒绝决策。"""

    def test_top_level_imports_only_json_os_stat_sys(self):
        # AST 断言：模块顶层 import 列表只含 json / os / stat / sys——
        # runtime（config / state）只在 main() 及其被调函数内导入；
        # stat 服务 _unresolved_link_component 的 reparse point 判定
        source = HOOK_PATH.read_text(encoding="utf-8")
        tree = ast.parse(source)
        modules = set()
        for node in tree.body:  # 仅模块顶层
            if isinstance(node, ast.Import):
                for alias in node.names:
                    modules.add(alias.name.split(".")[0])
            elif isinstance(node, ast.ImportFrom):
                if node.module is not None and node.level == 0:
                    modules.add(node.module.split(".")[0])
        self.assertEqual(modules, {"json", "os", "stat", "sys"})

    def test_v31_private_config_surface_deleted(self):
        # 删除锚：v3.1 私有配置读取面不在源里（配置解析只有 runtime.config
        # 一个实现）
        source = HOOK_PATH.read_text(encoding="utf-8")
        for removed in ("_read_config_mode", "_resolve_mode",
                        "_user_config_path", "CONFIG_KEYS", "VALID_MODES",
                        "ConfigUnreadableError"):
            self.assertNotIn(removed, source)

    def test_source_never_outputs_deny(self):
        # 任何分支都不输出拒绝决策：源码不含 deny 词汇（docstring 用中文
        # 「拒绝决策」表述，ASCII 词汇不出现）
        source = HOOK_PATH.read_text(encoding="utf-8")
        self.assertNotIn("deny", source)


class DenyNeverSweepTest(HookCase):
    """全路径只放行或弃权：矩阵扫描——退出码恒 0，stdout 空或恰一行
    allow 决策 JSON，绝不出现拒绝决策。"""

    def test_matrix_never_denies_always_exit_zero(self):
        self.write_user_config("all")
        cases = [self.event_path(self.script_path()),
                 self.event_path(self.outside_path()),
                 self.event_inline(), self.event_saved(),
                 "", "not-json{", "{}",
                 self.event({"path": self.script_path()},
                            event_name="PreToolUse"),
                 self.event("string-input")]
        self.write_user_config("off")
        cases.append(self.event_path(self.script_path()))
        # 缺省 conductor 档（删掉用户配置）再扫一批
        os.remove(os.path.join(self.home, "config.json"))
        cases.extend([
            self.event_path(self.script_path()),
            self.event_path(os.path.join("gen", "compiled.mjs")),
            self.event_inline(),
        ])
        for stdin_text in cases:
            result = self.run_hook(stdin_text)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertNotIn("deny", result.stdout)
            if result.stdout:
                payload = json.loads(result.stdout)
                self.assertEqual(
                    payload["hookSpecificOutput"]["decision"]["behavior"],
                    "allow")
                self.assertEqual(result.stdout.count("\n"), 1)
            else:
                self.assertTrue(
                    result.stderr.startswith("PERMISSION_HOOK abstain:"),
                    result.stderr)


if __name__ == "__main__":
    unittest.main()
