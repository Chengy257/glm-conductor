#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""hooks/permission_request_workflow.py v3.2 判定链回归（全分支）。

v3.2 合同（判定链十步，顺序固定；任一不过即弃权 = stdout 空 + exit 0）：
配置只经 runtime.config 的单一实现解析，用户级是上限（取值序
off < conductor < path < all，项目文件只能下调、最高到缺省 conductor）；
conductor 档（缺省档）要求仓库根 ∈ trusted_workspaces（仅用户级清单）
且提交路径是绝对路径、且 realpath 归一后等于「账本里一条活预约批次登记
的脚本」且脚本内容一致（登记 script_sha256 == 盘上字节 SHA-256，H5：
compile 与提交之间被改写的脚本不再自动放行；登记摘要不可用或文件读不
到 → script_digest_missing，字节对不上 → script_digest_mismatch，都弹
宿主确认卡；digest 弃权只在无命中且干净账本时出现，ledger_unreadable
优先）——活预约 = reservation == "reserved"、批次 run 不在途（没有
run 或 run.state 已终结——在途批次的脚本再放行会并发出两份 Worker）且
所属任务 status 是 active（waiting_user 的暂停 / 停泊任务整个跳过；
重读得到 None 或非对象的任务同样整个跳过）；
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
依赖、不 import runtime。M11 / M9 / L6 的预算与进程内装置用例
（InProcessHookTest / StdinCapTest）经 importlib 直装钩子模块、打桩
time.monotonic / state.load_state / state.discover_tasks 后进程内驱动
main()。仅 Python 3 标准库，3.7 兼容语法。源码级形状闸：AST 钉住
main() 的 script_not_reserved 弃权块恰一份、任何 return 之后无后继
语句（batch 2 的重复弃权块回归锚）。

运行：
    cd <repo_root> && PYTHONUTF8=1 python3 -m unittest tests.test_auto_approve_workflow -v
"""

import ast
import hashlib
import importlib.util
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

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
                       submit="not_submitted", script_sha256=None):
        """构造一条批次记录（九必填键 + 可选 script_sha256，形状与
        v3.2 合同一致）；run 可选附 run 事实 dict（在途批次口径用例）、
        submit 可选覆写（未知提交口径用例），缺省 not_submitted；
        script_sha256 传 64 位小写 hex 即得十键批次（H5 内容对账），缺
        省值与旧版九键批次在钩子判定里同口径（同弃权
        script_digest_missing）。"""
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
            "script_sha256": script_sha256,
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

    def write_script(self, script, content=b"// compiled workflow\n"):
        """落盘脚本文件（二进制写，无换行翻译；缺省内容恒定），返回
        字节内容的 SHA-256 小写 hex（H5：账本登记摘要用同一算法）。"""
        os.makedirs(os.path.dirname(script), exist_ok=True)
        with open(script, "wb") as fh:
            fh.write(content)
        return hashlib.sha256(content).hexdigest()

    def append_to_script(self, script, extra=b"x"):
        """给脚本文件追加字节（H5：compile 之后被改写的脚本场景）。"""
        with open(script, "ab") as fh:
            fh.write(extra)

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
        # 缺省 conductor 档：仓库内相对路径 → relative_path（L6：绝对
        # 路径门在前、canonical 归一不为相对路径计算；信任门移后——
        # 未信任仓库同样先报 relative_path）
        self.assert_abstain(
            self.run_hook(self.event_path(
                os.path.join("gen", "compiled.mjs"))),
            "relative_path")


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
        # 已信任 + 账本里活预约批次登记的脚本（同真实路径且同内容：盘
        # 上字节哈希等于登记的 script_sha256）→ 放行；message 含 task
        # 与 batch（黄金串逐字节闭合）
        self.prepare_trusted()
        script = self.script_path(sub=("gen",))
        digest = self.write_script(script)
        self.write_ledger_task(
            "task-a1b2c3",
            [self.reserved_batch(script, batch=1, script_sha256=digest)])
        self.assert_allow(
            self.run_hook(self.event_path(script)),
            "conductor", "path", task_id="task-a1b2c3", batch=1)

    def test_second_batch_reserved_allows(self):
        # 命中不必是 1 号批次：2 号批次活预约同样放行（观测行与 message
        # 报登记的批次号）；1 号批次 released（摘要检查前就被过滤，不
        # 需要文件与摘要）
        self.prepare_trusted()
        script = self.script_path(sub=("gen",))
        digest = self.write_script(script)
        self.write_ledger_task(
            "task-a1b2c3",
            [self.reserved_batch(self.script_path(sub=("old",)), batch=1,
                                 reservation="released"),
             self.reserved_batch(script, batch=2, script_sha256=digest)])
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
        # reserve → 盘面回到 reserved + not_submitted（同路径同内容：
        # 落盘脚本并登记摘要）
        digest = self.write_script(script)
        self.write_ledger_task(
            "task-a1b2c3",
            [self.reserved_batch(script, batch=1, submit="not_submitted",
                                 script_sha256=digest)])
        self.assert_allow(
            self.run_hook(self.event_path(script)),
            "conductor", "path", task_id="task-a1b2c3", batch=1)

    def test_terminal_run_batch_script_allows(self):
        # run 已终结（stopped）→ 照旧命中 → 放行（同一批次在前一个 run
        # 结束后重新提交脚本是合法的；task / batch 附加段正确；同内容
        # 由登记摘要与盘上字节对账保证）
        self.prepare_trusted()
        script = self.script_path(sub=("gen",))
        digest = self.write_script(script)
        self.write_ledger_task("task-a1b2c3", [self.reserved_batch(
            script, batch=1, script_sha256=digest,
            run={"run_id": "run-2", "state": "stopped",
                 "stop_reason": "user"})])
        self.assert_allow(
            self.run_hook(self.event_path(script)),
            "conductor", "path", task_id="task-a1b2c3", batch=1)

    def test_symlink_to_reserved_script_allows(self):
        # 经符号链接指向该脚本 → realpath 归一后路径相等且盘上字节哈希
        # 等于登记摘要 → 放行
        self.prepare_trusted()
        script = self.script_path(sub=("gen",))
        digest = self.write_script(script)
        link = os.path.join(self.repo, "link.mjs")
        self.make_symlink(script, link)
        self.assertTrue(os.path.islink(link))
        self.write_ledger_task(
            "task-a1b2c3",
            [self.reserved_batch(script, batch=1, script_sha256=digest)])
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
        digest = self.write_script(script)
        self.write_ledger_task(
            "task-a1b2c3",
            [self.reserved_batch(script, batch=1, script_sha256=digest)])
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
        # 有活预约命中（同路径同内容）→ 放行；无命中 →
        # script_not_reserved（不是 ledger_unreadable）
        self.prepare_trusted()
        script = self.script_path(sub=("gen",))
        digest = self.write_script(script)
        self.write_legacy_ledger_task("legacy-old1")
        self.write_ledger_task(
            "task-a1b2c3",
            [self.reserved_batch(script, batch=1, script_sha256=digest)])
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
        digest = self.write_script(script)
        self.write_ledger_task(
            "task-a1b2c3",
            [self.reserved_batch(script, batch=1, script_sha256=digest)])
        self.assert_allow(
            self.run_hook(self.event_path(script)),
            "conductor", "path", task_id="task-a1b2c3", batch=1)

    def test_smallest_batch_number_wins(self):
        # 多个命中取批次号最小的（并列取任务目录名字典序）：task-alpha
        # 2 号批次、task-beta 1 号批次都命中（两任务登记同一摘要，盘上
        # 字节同源）→ 报 task-beta batch 1
        self.prepare_trusted()
        script = self.script_path(sub=("gen",))
        digest = self.write_script(script)
        self.write_ledger_task(
            "task-alpha",
            [self.reserved_batch(script, batch=2, script_sha256=digest)])
        self.write_ledger_task(
            "task-beta",
            [self.reserved_batch(script, batch=1, script_sha256=digest)])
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


class ScriptDigestTest(HookCase):
    """conductor 档的账本匹配检查脚本内容（H5）。

    命中 = 同真实路径 + 同内容（批次登记 script_sha256 vs 盘上字节
    SHA-256）；登记摘要不可用 / 文件读不到 → script_digest_missing；
    字节对不上 → script_digest_mismatch——都弹宿主确认卡。ledger_unreadable
    优先于摘要码（digest 弃权只在干净账本上出现）。"""

    def prepare_trusted(self):
        """信任临时仓库（conductor 档用例的公共前置）。"""
        self.trust_repo()

    def test_digest_match_allows_and_mismatch_abstains(self):
        # 登记摘要 = 盘上字节哈希 → 放行；文件被追加一个字节（compile
        # 与提交之间被改写）→ 不命中 → script_digest_mismatch（detail
        # 与 script_not_reserved 同形：path_raw / path_real / repo_root
        # / repo_root_source）
        self.prepare_trusted()
        script = self.script_path(sub=("gen",))
        digest = self.write_script(script)
        self.write_ledger_task(
            "task-a1b2c3",
            [self.reserved_batch(script, batch=1, script_sha256=digest)])
        self.assert_allow(
            self.run_hook(self.event_path(script)),
            "conductor", "path", task_id="task-a1b2c3", batch=1)
        self.append_to_script(script)
        self.assert_abstain(
            self.run_hook(self.event_path(script)),
            "script_digest_mismatch",
            detail_parts=("path_raw=%r" % (script,),
                          "path_real=%r" % (self.canonical(script),),
                          "repo_root=%r" % (self.repo,),
                          "repo_root_source=ZCODE_PROJECT_DIR"))

    def test_nine_key_batch_abstains_script_digest_missing(self):
        # 九键批次（旧版账本，无 script_sha256）→ 不命中且不放行 →
        # script_digest_missing（宿主确认卡照常弹出；旧账本仍可载入，
        # 只是再拿不到自动放行）
        self.prepare_trusted()
        script = self.script_path(sub=("gen",))
        self.write_script(script)
        batch = self.reserved_batch(script, batch=1)
        batch.pop("script_sha256")
        self.write_ledger_task("task-a1b2c3", [batch])
        self.assert_abstain(
            self.run_hook(self.event_path(script)),
            "script_digest_missing")

    def test_null_digest_abstains_script_digest_missing(self):
        # 十键但 script_sha256 为 null → 同样 script_digest_missing
        self.prepare_trusted()
        script = self.script_path(sub=("gen",))
        self.write_script(script)
        self.write_ledger_task(
            "task-a1b2c3",
            [self.reserved_batch(script, batch=1, script_sha256=None)])
        self.assert_abstain(
            self.run_hook(self.event_path(script)),
            "script_digest_missing")

    def test_malformed_digest_abstains_script_digest_missing(self):
        # 登记摘要不是 64 位小写 hex（大写 / 39 位 / 非字符串）→ 按
        # script_digest_missing 弃权（绝不比对、绝不放行）
        self.prepare_trusted()
        script = self.script_path(sub=("gen",))
        self.write_script(script)
        for bad in ("A" * 64, "a" * 39, 7):
            self.write_ledger_task(
                "task-a1b2c3",
                [self.reserved_batch(script, batch=1, script_sha256=bad)])
            self.assert_abstain(
                self.run_hook(self.event_path(script)),
                "script_digest_missing")

    def test_unreadable_script_abstains_script_digest_missing(self):
        # 批次登记了合法形态的摘要但脚本文件读不到 → script_digest_missing
        self.prepare_trusted()
        script = self.script_path(sub=("gen",))
        self.write_ledger_task(
            "task-a1b2c3",
            [self.reserved_batch(script, batch=1, script_sha256="a" * 64)])
        self.assert_abstain(
            self.run_hook(self.event_path(script)),
            "script_digest_missing")

    def test_hit_ignores_digest_problem_in_other_task(self):
        # 命中优先：另一任务的路径匹配批次有摘要问题也不影响真命中
        # （命中即确凿证据，与 corrupt 兄弟任务同口径）
        self.prepare_trusted()
        script = self.script_path(sub=("gen",))
        digest = self.write_script(script)
        self.write_ledger_task(
            "task-b-digestbad", [self.reserved_batch(
                script, batch=1, script_sha256="b" * 64)])
        self.write_ledger_task(
            "task-a-good", [self.reserved_batch(
                script, batch=2, script_sha256=digest)])
        self.assert_allow(
            self.run_hook(self.event_path(script)),
            "conductor", "path", task_id="task-a-good", batch=2)

    def test_digest_problem_yields_to_ledger_unreadable(self):
        # 优先级锚：digest 弃权只在「无命中且无读取异常且无 corrupt」时
        # 出现——损坏任务在场 → ledger_unreadable（不能排除，不猜）
        self.prepare_trusted()
        script = self.script_path(sub=("gen",))
        digest = self.write_script(script)
        self.write_ledger_task(
            "task-a1b2c3",
            [self.reserved_batch(script, batch=1, script_sha256=digest)])
        self.append_to_script(script)
        self.write_corrupt_ledger_task("task-broken9")
        self.assert_abstain(
            self.run_hook(self.event_path(script)), "ledger_unreadable")

    def test_last_path_matching_problem_wins(self):
        # digest_problem = 最后一个因摘要问题被跳过的路径匹配批次——
        # 同一任务两条路径匹配批次（钩子只读不校验，容得下这种盘面）：
        # batch 1 mismatch、batch 2 missing → 报 script_digest_missing
        self.prepare_trusted()
        script = self.script_path(sub=("gen",))
        digest = self.write_script(script)
        self.append_to_script(script)  # 令 batch 1 的 digest 失配
        self.write_ledger_task("task-a1b2c3", [
            self.reserved_batch(script, batch=1, script_sha256=digest),
            self.reserved_batch(script, batch=2, script_sha256="C" * 64),
        ])
        self.assert_abstain(
            self.run_hook(self.event_path(script)),
            "script_digest_missing")

    def test_empty_stdout_on_digest_abstain(self):
        # digest 弃权的决策契约：stdout 恒空、exit 0、stderr 恰一行
        # abstain 行（无 ENFORCEMENT DEGRADED、无 deny 决策）
        self.prepare_trusted()
        script = self.script_path(sub=("gen",))
        digest = self.write_script(script)
        self.write_ledger_task(
            "task-a1b2c3",
            [self.reserved_batch(script, batch=1, script_sha256=digest)])
        self.append_to_script(script)
        result = self.run_hook(self.event_path(script))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, "")
        self.assertEqual(result.stderr.count("\n"), 1, result.stderr)
        self.assertTrue(result.stderr.startswith(
            "PERMISSION_HOOK abstain: reason=script_digest_mismatch detail="),
            result.stderr)
        self.assertNotIn("ENFORCEMENT DEGRADED", result.stderr)
        self.assertNotIn("deny", result.stdout)


class Utf8IoTest(HookCase):
    """stdin / stderr 的 UTF-8 口径（修复轮 1 第 1 项）。

    宿主把事件载荷按 UTF-8 写进钩子的 stdin；钩子按 UTF-8 字节读入再解
    码（不再走 Windows 区域编码的文本流，本机 cp936 会把非 ASCII 路径
    解坏）。stderr 观测行同样经 sys.stderr.buffer 写 UTF-8 字节。用例一
    律用 run_hook_bytes（剔除 PYTHONUTF8 / PYTHONIOENCODING 的子进程，
    区域编码本机即 cp936）。"""

    def non_ascii_script(self):
        """仓库根下非 ASCII 目录里的真实脚本（二进制写，内容恒定）+
        其字节内容的 SHA-256；OS / 文件系统建不出来 → skipTest。"""
        directory = os.path.join(self.repo, "项目")
        script = os.path.join(directory, "脚本.ts")
        try:
            return script, self.write_script(script)
        except (OSError, ValueError):
            self.skipTest(
                "OS / filesystem cannot host the non-ASCII path; skip")

    def payload_bytes(self, path):
        """事件载荷的原始 UTF-8 字节（ensure_ascii=False——转义成 \\uXXXX
        的纯 ASCII 载荷喂不出区域编码解坏的问题）。"""
        return self.event_path(path, ensure_ascii=False).encode("utf-8")

    def test_non_ascii_reserved_script_bytes_payload_allows(self):
        # conductor 档端到端：临时仓库里非 ASCII 目录下的真实脚本，账本
        # reserved 批次登记的 script 就是它（同内容：登记摘要 = 盘上字
        # 节哈希）；用户级 = 信任该仓库 + conductor。bytes 载荷 → exit
        # 0、决策 allow（修复前：区域编码文本流把载荷解坏 → bad_payload
        # / 路径对不上 → 弃权弹卡）
        script, digest = self.non_ascii_script()
        self.trust_repo()
        self.write_ledger_task(
            "task-a1b2c3",
            [self.reserved_batch(script, batch=1, script_sha256=digest)])
        self.assert_allow(
            self.run_hook_bytes(self.payload_bytes(script)),
            "conductor", "path", task_id="task-a1b2c3", batch=1)

    def test_non_ascii_path_abstain_stderr_is_utf8(self):
        # stderr 非 ASCII：detail 含非 ASCII 路径的弃权
        #（script_not_reserved）→ exit 0、恰一行 PERMISSION_HOOK abstain
        # 行、没有 traceback；路径按 UTF-8 原样可读（区域编码文本流写出
        # 的 mojibake 在 replace 解码后对不上原文）
        script, _digest = self.non_ascii_script()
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
    """钩子模块纯度：顶层 import 恰 json/os/stat/sys/time（runtime 只在
    main() 内导入）；v3.1 私有配置读取面已删除；源码不含拒绝决策。"""

    def test_top_level_imports_only_json_os_stat_sys_time(self):
        # AST 断言：模块顶层 import 列表只含 json / os / stat / sys /
        # time——runtime（config / state）只在 main() 及其被调函数内导
        # 入；stat 服务 _unresolved_link_component 的 reparse point 判
        # 定；time 服务 M11 的单调截止期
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
        self.assertEqual(modules,
                         {"json", "os", "stat", "sys", "time"})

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


class MainFinalAbstainShapeTest(unittest.TestCase):
    """main() 末尾形状（AST 源码级）：script_not_reserved 弃权块恰一份
    ——源码计数恰 1，且任何 return 之后无后继语句（batch 2 交付曾把末
    尾弃权块连续复制两份，第二份在 return 之后不可达——回归锚）。"""

    def test_final_abstain_block_once_no_statement_after_return(self):
        # 源码计数：末尾弃权行恰出现一次
        source = HOOK_PATH.read_text(encoding="utf-8")
        self.assertEqual(
            source.count('return _abstain("script_not_reserved", detail)'),
            1)
        # AST：main 的每个语句列表里，Return 必是其所在体列表的最后一条
        # ——return 之后无死代码
        tree = ast.parse(source)
        mains = [node for node in tree.body
                 if isinstance(node, ast.FunctionDef)
                 and node.name == "main"]
        self.assertEqual(len(mains), 1)
        problems = []

        def check_body(body):
            for index, stmt in enumerate(body):
                if isinstance(stmt, ast.Return) and index != len(body) - 1:
                    problems.append(
                        "statement after return at line %s" % stmt.lineno)
                for attr in ("body", "orelse", "finalbody", "handlers"):
                    nested = getattr(stmt, attr, None)
                    if isinstance(nested, list):
                        check_body(nested)

        check_body(mains[0].body)
        self.assertEqual(problems, [])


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


class StdinCapTest(HookCase):
    """M11 stdin 字节上限（子进程装置——真实管道读行为）。

    上限读 MAX_STDIN_BYTES（1 MiB）+ 1 字节：多出的 1 字节只用于判
    超——超出即弃权 payload_too_large；恰 1 MiB 的载荷照常解析。
    """

    def test_one_byte_over_limit_abstains_payload_too_large(self):
        # 1 MiB + 1 字节 → 弃权 payload_too_large（多读的 1 字节判超）
        self.write_user_config("off")
        payload = "{}" + " " * (1024 * 1024 + 1 - 2)
        self.assert_abstain(
            self.run_hook(payload), "payload_too_large",
            detail_parts=("1048576 bytes",))

    def test_exactly_one_mib_parses_as_before(self):
        # 恰 1 MiB（事件载荷 + 尾部空格为合法 JSON 空白）→ 照常解析 →
        # disabled（上限不改变边界之内载荷的判定）
        self.write_user_config("off")
        base = self.event_path(self.script_path())
        payload = base + " " * (1024 * 1024 - len(base))
        self.assertEqual(len(payload), 1024 * 1024)
        self.assert_abstain(self.run_hook(payload), "disabled")


class InProcessHookTest(HookCase):
    """M11 / M9 / L6 的进程内装置用例（importlib 直装钩子模块）。

    子进程装置看不清桩点（load_state / discover_tasks 计数、时钟注入、
    stderr 捕获），这组用例经 importlib 把钩子模块装进测试进程后驱动
    main()：时钟打桩（首值算截止期、其后超界）→ budget_exhausted 且
    load_state 零调用（M11）；load_state 打桩把重读 status 改写 → 重
    读后不是 active 的任务整个跳过（M9）；_canonical 计数包装 → 相对
    路径零调用（L6）；discover_tasks 打桩 → corrupt 桶点名含换行的任
    务目录名，stderr 单行且名字按 repr() 转义（L6）；_strictly_under
    根目录口径直接断言（L6）。
    """

    def setUp(self):
        HookCase.setUp(self)
        spec = importlib.util.spec_from_file_location(
            "permission_request_workflow_under_test", str(HOOK_PATH))
        self.hook = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(self.hook)

    def run_in_process(self, payload_text):
        """进程内驱动钩子 main()（stdin / env / stderr 注入与捕获）。

        钩子 stderr 经 warn_stderr：StringIO 无 .buffer → 文本写回退，
        redirect 即可捕获。
        """
        captured = io.StringIO()
        with mock.patch.dict(
                os.environ,
                {"ZCODE_PROJECT_DIR": self.repo,
                 "GLM_CONDUCTOR_HOME": self.home}), \
                mock.patch.object(sys, "stdin",
                                  new=io.StringIO(payload_text)), \
                mock.patch.object(sys, "stderr", new=captured):
            code = self.hook.main()
        return code, captured.getvalue()

    def test_budget_exhausted_abstains_without_load_state(self):
        # M11：时钟打桩（首调算截止期 0.0 + 4.4s，扫描内查到的是 10.0）
        # → budget_exhausted 弃权、load_state 零调用（预算在第一个任
        # 务读取前就没了）
        self.write_user_config("conductor")
        self.trust_repo()
        script = self.script_path()
        digest = self.write_script(script)
        self.write_ledger_task(
            "task-a1b2c3",
            [self.reserved_batch(script, batch=1, script_sha256=digest)])
        from runtime import state
        calls = {"load_state": 0}
        real_load_state = state.load_state

        def counting_load_state(root, task_id):
            calls["load_state"] += 1
            return real_load_state(root, task_id)

        clock = iter([0.0] + [10.0] * 64)
        with mock.patch("time.monotonic",
                        side_effect=lambda: next(clock)), \
                mock.patch.object(state, "load_state",
                                  side_effect=counting_load_state):
            code, stderr = self.run_in_process(self.event_path(script))
        self.assertEqual(code, 0)
        self.assertEqual(stderr.count("\n"), 1)
        self.assertIn("PERMISSION_HOOK abstain: reason=budget_exhausted",
                      stderr)
        self.assertEqual(calls["load_state"], 0)

    def test_waiting_user_on_rescan_read_is_skipped(self):
        # M9：load_state 重读后 status 已不是 active → 整个跳过——
        # discovery 快照 active、扫描读 waiting_user（暂停竞态）→ 无命
        # 中且干净账本 → script_not_reserved；重读确实发生（计数 1）
        self.write_user_config("conductor")
        self.trust_repo()
        script = self.script_path()
        digest = self.write_script(script)
        self.write_ledger_task(
            "task-a1b2c3",
            [self.reserved_batch(script, batch=1, script_sha256=digest)])
        from runtime import state
        calls = {"load_state": 0}
        real_load_state = state.load_state

        def paused_on_rescan(root, task_id):
            calls["load_state"] += 1
            loaded = real_load_state(root, task_id)
            paused = dict(loaded)
            paused["status"] = "waiting_user"
            return paused

        with mock.patch.object(state, "load_state",
                               side_effect=paused_on_rescan):
            code, stderr = self.run_in_process(self.event_path(script))
        self.assertEqual(code, 0)
        self.assertEqual(stderr.count("\n"), 1)
        self.assertIn("reason=script_not_reserved", stderr)
        self.assertEqual(calls["load_state"], 1)

    def test_load_state_none_on_rescan_read_is_skipped(self):
        # 任务目录在发现与重读之间消失（load_state → None）：整个跳过，
        # 不让 AttributeError 逃到 fail-open 外壳——无命中且干净账本 →
        # script_not_reserved（不是 ledger_unreadable），stderr 无
        # ENFORCEMENT DEGRADED；两任务形态：第一个任务读到 None 整个
        # 跳过，第二个任务持有匹配的活预约批次 → 放行落到第二个任务
        self.write_user_config("conductor")
        self.trust_repo()
        script = self.script_path()
        digest = self.write_script(script)
        self.write_ledger_task(
            "task-a1b2c3",
            [self.reserved_batch(script, batch=1, script_sha256=digest)])
        from runtime import state
        with mock.patch.object(state, "load_state", return_value=None):
            code, stderr = self.run_in_process(self.event_path(script))
        self.assertEqual(code, 0)
        self.assertEqual(stderr.count("\n"), 1)
        self.assertIn("reason=script_not_reserved", stderr)
        self.assertNotIn("ledger_unreadable", stderr)
        self.assertNotIn("ENFORCEMENT DEGRADED", stderr)
        # 两任务形态：同一脚本登记在两个任务下，第一个（目录名字典序
        # 在前）重读得 None，第二个正常 → 命中落在第二个任务
        self.write_ledger_task(
            "task-b4d5e6",
            [self.reserved_batch(script, batch=1, script_sha256=digest)])
        real_load_state = state.load_state

        def vanished_first_task(root, task_id):
            if task_id == "task-a1b2c3":
                return None
            return real_load_state(root, task_id)

        decision = io.StringIO()
        with mock.patch.object(sys, "stdout", new=decision), \
                mock.patch.object(state, "load_state",
                                  side_effect=vanished_first_task):
            code, stderr = self.run_in_process(self.event_path(script))
        self.assertEqual(code, 0)
        decision_payload = json.loads(decision.getvalue())
        self.assertEqual(
            decision_payload["hookSpecificOutput"]["decision"]["message"],
            "glm-conductor auto-approve (config "
            "auto_approve_workflow=conductor, path submission) "
            "task task-b4d5e6 batch 1")
        self.assertEqual(stderr.count("\n"), 1)
        self.assertTrue(stderr.startswith(
            "PERMISSION_HOOK allow: mode=conductor kind=path"),
            "两任务形态应放行第二个任务: %r" % (stderr,))
        self.assertIn(" task=task-b4d5e6 batch=1", stderr)
        self.assertNotIn(" task=task-a1b2c3", stderr)
        self.assertNotIn("ENFORCEMENT DEGRADED", stderr)

    def test_load_state_non_object_on_rescan_read_is_skipped(self):
        # 重读得到的不是对象（如 list）：同 None 一样整个跳过，不抛
        # AttributeError——无命中且干净账本 → script_not_reserved
        self.write_user_config("conductor")
        self.trust_repo()
        script = self.script_path()
        digest = self.write_script(script)
        self.write_ledger_task(
            "task-a1b2c3",
            [self.reserved_batch(script, batch=1, script_sha256=digest)])
        from runtime import state
        with mock.patch.object(state, "load_state",
                               return_value=[{"status": "active"}]):
            code, stderr = self.run_in_process(self.event_path(script))
        self.assertEqual(code, 0)
        self.assertEqual(stderr.count("\n"), 1)
        self.assertIn("reason=script_not_reserved", stderr)
        self.assertNotIn("ledger_unreadable", stderr)
        self.assertNotIn("ENFORCEMENT DEGRADED", stderr)

    def test_relative_path_skips_canonicalization(self):
        # L6：conductor 档相对路径 → relative_path 弃权，_canonical
        # 零调用（先过门、后归一）
        self.write_user_config("conductor")
        self.trust_repo()
        calls = {"canonical": 0}
        real_canonical = self.hook._canonical

        def counting_canonical(path):
            calls["canonical"] += 1
            return real_canonical(path)

        with mock.patch.object(self.hook, "_canonical",
                               side_effect=counting_canonical):
            code, stderr = self.run_in_process(
                self.event_path(os.path.join("gen", "compiled.mjs")))
        self.assertEqual(code, 0)
        self.assertIn("reason=relative_path", stderr)
        self.assertEqual(calls["canonical"], 0)

    def test_corrupt_names_escaped_in_stderr(self):
        # L6：corrupt 桶任务目录名以 repr() 进 ledger_unreadable 的
        # detail——含换行的名字不破坏单行观测面
        self.write_user_config("conductor")
        self.trust_repo()
        from runtime import state
        nasty = "bad\nname-9"
        fake_discovery = {
            "active": [], "terminal": [],
            "corrupt": [(nasty, "unreadable")],
            "orphaned": [], "needs_migration": [],
        }
        with mock.patch.object(state, "discover_tasks",
                               return_value=fake_discovery):
            code, stderr = self.run_in_process(
                self.event_path(self.script_path()))
        self.assertEqual(code, 0)
        self.assertIn("reason=ledger_unreadable", stderr)
        self.assertEqual(stderr.count("\n"), 1)
        self.assertIn(repr(nasty), stderr)

    def test_strictly_under_root_directory_cases(self):
        # L6：root 是文件系统根（POSIX "/" / Windows 盘符根）时前缀取
        # 归一结果原样；path 等于 root 不算之内。POSIX 断言仅在 POSIX
        # 上跑，Windows 盘符根仅在 Windows 上跑
        strictly_under = self.hook._strictly_under
        self.assertFalse(strictly_under(self.repo, self.repo))
        self.assertTrue(strictly_under(
            os.path.join(self.repo, "gen", "compiled.mjs"), self.repo))
        self.assertFalse(strictly_under(
            os.path.join(os.path.dirname(self.repo), "elsewhere"),
            self.repo))
        if os.name == "posix":
            self.assertTrue(strictly_under("/a/b", "/"))
            self.assertFalse(strictly_under("/", "/"))
        if os.name == "nt":
            self.assertTrue(strictly_under("C:\\a\\b", "C:\\"))
            self.assertFalse(strictly_under("C:\\", "C:\\"))


if __name__ == "__main__":
    unittest.main()
