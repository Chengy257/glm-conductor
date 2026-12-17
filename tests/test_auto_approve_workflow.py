#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""hooks/permission_request_workflow.py v3 配置驱动免确认——全判定链回归。

v3 裁定测试面（P1-H，S2 收紧口径）：免确认由仓库配置键
auto_approve_workflow 驱动（合法取值恰为字符串 "all"/"path"/"off"
，区分大小写，缺省 all；任一配置文件存在但无法解析 / 顶层非 JSON 对
象 / 含未知键 / 取值不合法——含布尔——弃权 config_unreadable，绝不落
回另一来源或缺省，与 CLI 对同一文件报 ConfigError 同口径），不再依
赖任何任务账本状态——账本里不存在任何任务时放行用例依然成立（本块
要修的核心问题）。

harness 照旧例：子进程直调 permission_request_workflow.py + tempfile
仓库 + tempfile home，通过 ZCODE_PROJECT_DIR 与 GLM_CONDUCTOR_HOME 注入
隔离，绝不触碰真实用户目录与真实仓库 .glm-conductor/。仅 Python 3 标准库
（json / os / shutil / subprocess / sys / tempfile / unittest / ast /
pathlib），不 import runtime——钩子零 runtime import 是被测契约，测试
自身也不依赖 runtime 的中间状态。

运行：
    cd <repo_root> && python3 -X utf8 -m unittest tests.test_auto_approve_workflow -v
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
# 逐字节比对，绝不 import 实现常量——实现漂移即测试红）
ALLOW_GOLDEN_TEMPLATE = (
    '{"hookSpecificOutput":{"hookEventName":"PermissionRequest",'
    '"decision":{"behavior":"allow","message":"glm-conductor '
    'auto-approve (config auto_approve_workflow=%s, %s submission)"}},'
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

    def write_project_config(self, value):
        """写 <repo>/.glm-conductor/config.json，值原样落盘（可写布尔
        、非法字符串等——取值合法性判别是钩子的被测行为）。"""
        cfg_dir = os.path.join(self.repo, ".glm-conductor")
        if not os.path.isdir(cfg_dir):
            os.makedirs(cfg_dir)
        with open(os.path.join(cfg_dir, "config.json"), "w",
                  encoding="utf-8") as fh:
            json.dump({"auto_approve_workflow": value}, fh)

    def write_project_config_without_key(self):
        """写不含目标键的项目配置（合法 JSON 对象、键均为已知键 →
        视为未提供；未知键是 config_unreadable 用例的夹具，不放这里）。"""
        cfg_dir = os.path.join(self.repo, ".glm-conductor")
        if not os.path.isdir(cfg_dir):
            os.makedirs(cfg_dir)
        with open(os.path.join(cfg_dir, "config.json"), "w",
                  encoding="utf-8") as fh:
            json.dump({"worker_model": "account:team-a/GLM-5.3-Flash"}, fh)

    def write_project_config_dict(self, payload):
        """以原样 dict 写项目配置（构造含未知键的合法 JSON 对象）。"""
        cfg_dir = os.path.join(self.repo, ".glm-conductor")
        if not os.path.isdir(cfg_dir):
            os.makedirs(cfg_dir)
        with open(os.path.join(cfg_dir, "config.json"), "w",
                  encoding="utf-8") as fh:
            json.dump(payload, fh)

    def write_user_config_dict(self, payload):
        """以原样 dict 写用户级 config.json（构造含未知键的合法对象）。"""
        with open(os.path.join(self.home, "config.json"), "w",
                  encoding="utf-8") as fh:
            json.dump(payload, fh)

    def write_raw_project_config(self, text):
        """直写项目配置文件原文（构造损坏 / 非对象 JSON）。"""
        cfg_dir = os.path.join(self.repo, ".glm-conductor")
        if not os.path.isdir(cfg_dir):
            os.makedirs(cfg_dir)
        with open(os.path.join(cfg_dir, "config.json"), "w",
                  encoding="utf-8") as fh:
            fh.write(text)

    def write_user_config(self, value):
        """写用户级 config.json（GLM_CONDUCTOR_HOME 指向的临时 home）。"""
        with open(os.path.join(self.home, "config.json"), "w",
                  encoding="utf-8") as fh:
            json.dump({"auto_approve_workflow": value}, fh)

    # —— 执行装置 ——

    def run_hook(self, stdin_text, with_project_dir=True):
        """子进程直调钩子（test_session_start_advisory.run_hook 同款
        UTF-8 解码；ZCODE_PROJECT_DIR 指向临时仓库；with_project_dir=
        False 剥离 ZCODE_PROJECT_DIR——repo_root 回退 cwd 口径用例）。"""
        env = dict(os.environ,
                   GLM_CONDUCTOR_HOME=self.home)
        if with_project_dir:
            env["ZCODE_PROJECT_DIR"] = str(self.repo)
        else:
            env.pop("ZCODE_PROJECT_DIR", None)
        return subprocess.run(
            [sys.executable, str(HOOK_PATH)],
            input=stdin_text, text=True, capture_output=True,
            encoding="utf-8", errors="replace", env=env)

    # —— 事件构造 ——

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

    # —— 路径 fixture ——

    def in_path(self, name="compiled.mjs", sub=("gen",)):
        """仓库根之内的脚本路径（默认 gen/，可传任意子目录）。"""
        return os.path.join(self.repo, *sub, name)

    def outside_path(self, name="compiled.mjs"):
        """仓库根之外的脚本路径（临时仓库父目录下的兄弟目录）。"""
        return os.path.join(os.path.dirname(self.repo),
                            "elsewhere", name)

    # —— 契约断言 ——

    def assert_abstain(self, result, reason, detail_parts=()):
        """弃权契约：exit 0 + stdout 空 + stderr 恰一行
        `PERMISSION_HOOK abstain: reason=<code> detail=…`；detail_parts
        为 detail 必含的子串（观测面判别锚）。"""
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, "")
        self.assertEqual(
            result.stderr.count("\n"), 1,
            "弃权 stderr 应恰一行: %r" % (result.stderr,))
        self.assertTrue(
            result.stderr.startswith(
                "PERMISSION_HOOK abstain: reason=%s detail=" % (reason,)),
            "reason 码不符: %r" % (result.stderr,))
        for part in detail_parts:
            self.assertIn(part, result.stderr)

    def assert_allow(self, result, mode, kind, raw_path=None):
        """放行契约：exit 0 + stdout 恰为接口定义的单行 JSON——先逐字节
        比对黄金串（含尾随换行），再 json.loads 断言 decision-only 三层
        键形状闭合（无 permissionUpdates / updatedPermissions /
        updatedInput 等持久化面词汇）；stderr 恰一行
        `PERMISSION_HOOK allow: mode=<mode> kind=<kind> repo_root=<root>
        repo_root_source=<源>`。"""
        self.assertEqual(result.returncode, 0, result.stderr)
        # 逐字节：单行紧凑 JSON + 尾随换行（实现漂移即红）
        golden = ALLOW_GOLDEN_TEMPLATE % (mode, kind)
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
        # message 精确闭合（含 auto_approve_workflow=<mode> 与 kind）
        self.assertEqual(
            decision["message"],
            "glm-conductor auto-approve "
            "(config auto_approve_workflow=%s, %s submission)"
            % (mode, kind))
        # 观测行（恰一行 allow：mode / kind / repo_root / 来源四元组齐备）
        self.assertEqual(result.stderr.count("\n"), 1,
                         "放行 stderr 应恰一行: %r" % (result.stderr,))
        expected_parts = ["PERMISSION_HOOK allow: ",
                          "mode=%s" % (mode,),
                          "kind=%s" % (kind,),
                          "repo_root=%s" % (self.repo,),
                          "repo_root_source=ZCODE_PROJECT_DIR"]
        for part in expected_parts:
            self.assertIn(part, result.stderr)
        return payload


class DefaultModeTest(HookCase):
    """无任何配置文件 → 缺省 "all"：三种提交均放行（核心修复锚：
    账本里不存在任何任务时放行依然成立）。"""

    def test_no_config_files_default_allows_all_three_kinds(self):
        # path / inline / saved 三种提交均放行，stdout 可解析、
        # behavior == "allow"、message 含 mode=all（黄金串逐字节闭合）
        self.assert_allow(self.run_hook(self.event_path(self.in_path())),
                          "all", "path")
        self.assert_allow(self.run_hook(self.event_inline()),
                          "all", "inline")
        self.assert_allow(self.run_hook(self.event_saved()),
                          "all", "saved")

    def test_no_ledger_tasks_present_allow_still_holds(self):
        # 账本里不存在任何任务（.glm-conductor/tasks/ 不存在）→
        # 三种提交依然放行——本块要修的核心问题（旧钩子此形态必弃权）
        self.assertFalse(
            os.path.exists(os.path.join(self.repo, ".glm-conductor",
                                        "tasks")),
            "fixture 泄漏：临时仓库不应存在任务账本目录")
        self.assert_allow(self.run_hook(self.event_path(self.in_path())),
                          "all", "path")
        self.assert_allow(self.run_hook(self.event_inline()),
                          "all", "inline")
        self.assert_allow(self.run_hook(self.event_saved()),
                          "all", "saved")


class ProjectOffModeTest(HookCase):
    """项目配置 "off" → 一律弃权（交还宿主确认卡，stdout 空 + exit 0）。"""

    def test_project_off_abstains_all_three_kinds(self):
        self.write_project_config("off")
        for run in (self.run_hook(self.event_path(self.in_path())),
                    self.run_hook(self.event_inline()),
                    self.run_hook(self.event_saved())):
            self.assert_abstain(
                run, "disabled",
                detail_parts=("auto_approve_workflow=off",))


class ProjectPathModeTest(HookCase):
    """项目配置 "path" → 只放行仓库内 path 型；内联与 saved 弃权。"""

    def test_project_path_allows_path_submission(self):
        self.write_project_config("path")
        self.assert_allow(self.run_hook(self.event_path(self.in_path())),
                          "path", "path")

    def test_project_path_abstains_inline_submission(self):
        self.write_project_config("path")
        self.assert_abstain(
            self.run_hook(self.event_inline()), "inline_under_path_mode",
            detail_parts=("kind=inline", "repo_root_source=ZCODE_PROJECT_DIR"))

    def test_project_path_abstains_saved_submission(self):
        self.write_project_config("path")
        self.assert_abstain(
            self.run_hook(self.event_saved()), "inline_under_path_mode",
            detail_parts=("kind=saved",))


class ConfigPrecedenceTest(HookCase):
    """配置来源解析：两个文件都读取（先项目后用户），任何一个存在但
    有问题（无法解析 / 顶层非对象 / 取值不合法，含布尔）→ 弃权
    config_unreadable，绝不落回；都合法时项目提供键优先于用户。"""

    def test_project_all_wins_over_user_path(self):
        # 项目 "all" + 用户 "path" → 项目优先：内联放行（mode=all）
        self.write_user_config("path")
        self.write_project_config("all")
        self.assert_allow(self.run_hook(self.event_inline()),
                          "all", "inline")

    def test_project_path_wins_over_user_all(self):
        # 项目 "path" + 用户 "all" → 项目优先：内联弃权
        self.write_user_config("all")
        self.write_project_config("path")
        self.assert_abstain(
            self.run_hook(self.event_inline()), "inline_under_path_mode",
            detail_parts=("kind=inline",))

    def test_corrupt_project_config_abstains_even_with_user_config(self):
        # 项目文件 JSON 损坏 → 弃权 config_unreadable（绝不落到用户配置，
        # 与 CLI 对同一文件报 ConfigError 同口径）
        self.write_raw_project_config("{not-json")
        self.write_user_config("off")
        self.assert_abstain(
            self.run_hook(self.event_path(self.in_path())),
            "config_unreadable")

    def test_corrupt_project_config_without_user_still_abstains(self):
        # 项目文件 JSON 损坏 + 用户配置缺失 → 同样弃权（绝不落缺省 "all"）
        self.write_raw_project_config("{not-json")
        self.assert_abstain(
            self.run_hook(self.event_inline()), "config_unreadable")

    def test_project_non_object_json_abstains(self):
        # 项目文件是合法 JSON 但顶层非对象（数组）→ CLI 口径同样报错，
        # 钩子弃权 config_unreadable
        self.write_raw_project_config("[1, 2]")
        self.write_user_config("off")
        self.assert_abstain(
            self.run_hook(self.event_path(self.in_path())),
            "config_unreadable",
            detail_parts=("config file", "cannot be read"))

    def test_corrupt_user_config_abstains_when_project_silent(self):
        # 用户配置 JSON 损坏（项目配置缺失）→ 同样弃权
        with open(os.path.join(self.home, "config.json"), "w",
                  encoding="utf-8") as fh:
            fh.write("{ not json")
        self.assert_abstain(
            self.run_hook(self.event_path(self.in_path())),
            "config_unreadable")

    def test_corrupt_user_config_abstains_even_when_project_valid(self):
        # 项目配置合法但缺键（视为未提供）+ 用户配置损坏 → 弃权
        self.write_project_config_without_key()
        with open(os.path.join(self.home, "config.json"), "w",
                  encoding="utf-8") as fh:
            fh.write("[1, 2]")
        self.assert_abstain(
            self.run_hook(self.event_inline()),
            "config_unreadable",
            detail_parts=(os.path.join(self.home, "config.json"),))

    def test_project_invalid_string_value_abstains(self):
        # 项目值 "maybe" 非法 → 弃权 config_unreadable（绝不落到用户
        # 配置的 "off"，也绝不落缺省）
        self.write_project_config("maybe")
        self.write_user_config("off")
        self.assert_abstain(
            self.run_hook(self.event_path(self.in_path())),
            "config_unreadable")

    def test_project_invalid_int_value_abstains(self):
        # 项目值 3 非法 → 弃权 config_unreadable（绝不落缺省 "all"）
        self.write_project_config(3)
        self.assert_abstain(
            self.run_hook(self.event_inline()), "config_unreadable")

    def test_project_key_set_user_corrupt_abstains(self):
        # 项目文件设了键、用户文件损坏 → 两个文件都读取，弃权
        # config_unreadable（绝不"项目值已足够就跳过用户文件"）
        self.write_project_config("all")
        with open(os.path.join(self.home, "config.json"), "w",
                  encoding="utf-8") as fh:
            fh.write("{ not json")
        self.assert_abstain(
            self.run_hook(self.event_path(self.in_path())),
            "config_unreadable")

    def test_project_key_set_user_valid_uses_project_value(self):
        # 项目文件设了键、用户文件合法 → 用项目值（"all" 胜过用户的
        # "off"——用户文件读取成功但不参与取值）
        self.write_project_config("all")
        self.write_user_config("off")
        self.assert_allow(self.run_hook(self.event_inline()),
                          "all", "inline")

    def test_project_config_without_key_falls_to_user_config(self):
        # 项目文件合法对象、键均为已知键但不含目标键 → 视为未提供，
        # 落到用户配置（键集校验只拒未知键，不拒"缺目标键"）
        self.write_project_config_without_key()
        self.write_user_config("off")
        self.assert_abstain(
            self.run_hook(self.event_path(self.in_path())), "disabled")

    def test_project_unknown_key_abstains_even_with_user_config(self):
        # 项目文件含未知键（other_key 不在 CONFIG_KEYS 键集内）→ 弃权
        # config_unreadable，绝不落到用户配置的 "off" 或缺省——键名
        # 拼错时 CLI 拒绝，钩子不再放行（本块要修的口径差）
        self.write_project_config_dict({"other_key": 1})
        self.write_user_config("off")
        self.assert_abstain(
            self.run_hook(self.event_path(self.in_path())),
            "config_unreadable",
            detail_parts=("unknown keys", "other_key"))

    def test_user_unknown_key_abstains_when_project_silent(self):
        # 用户文件含未知键（项目配置缺失）→ 同样弃权 config_unreadable
        # （绝不落缺省 "all"）
        self.write_user_config_dict({"bogus_key": True})
        self.assert_abstain(
            self.run_hook(self.event_path(self.in_path())),
            "config_unreadable",
            detail_parts=("unknown keys", "bogus_key"))

    def test_project_valid_user_unknown_key_abstains(self):
        # 项目文件设了合法的键、用户文件含未知键 → 两个文件都读取，
        # 弃权 config_unreadable（绝不"项目值已足够就跳过用户文件"）
        self.write_project_config("all")
        self.write_user_config_dict({"bogus_key": 1})
        self.assert_abstain(
            self.run_hook(self.event_inline()),
            "config_unreadable",
            detail_parts=("unknown keys",
                          os.path.join(self.home, "config.json")))

    def test_directory_at_project_config_path_abstains(self):
        # 项目配置路径上是一个目录（os.mkdir 建出 .glm-conductor/
        # config.json 目录）→ 打开目录抛 OSError（Windows 与 POSIX
        # 都成立）→ 弃权 config_unreadable（不再用 os.path.exists 把
        # 它当"不存在"）
        cfg_dir = os.path.join(self.repo, ".glm-conductor")
        os.makedirs(cfg_dir)
        os.mkdir(os.path.join(cfg_dir, "config.json"))
        self.assert_abstain(
            self.run_hook(self.event_path(self.in_path())),
            "config_unreadable",
            detail_parts=("cannot be read",))


class BoolValueInvalidTest(HookCase):
    """布尔不是模式：true / false 一律取值不合法 → 弃权 config_unreadable
    （项目级与用户级同口径，绝不映射成 all / off）。"""

    def test_project_true_abstains(self):
        self.write_project_config(True)
        self.assert_abstain(
            self.run_hook(self.event_inline()), "config_unreadable")

    def test_project_false_abstains(self):
        self.write_project_config(False)
        self.assert_abstain(
            self.run_hook(self.event_path(self.in_path())),
            "config_unreadable")

    def test_user_true_abstains_when_project_silent(self):
        self.write_user_config(True)
        self.assert_abstain(
            self.run_hook(self.event_inline()), "config_unreadable")

    def test_user_false_abstains_when_project_silent(self):
        self.write_user_config(False)
        self.assert_abstain(
            self.run_hook(self.event_path(self.in_path())),
            "config_unreadable")


class PathBoundaryTest(HookCase):
    """path 型提交的仓库根边界：根外一律弃权（all 与 path 两模式同口径）；
    根内任意子目录放行（不限于 gen/）；等于根本身不算在内。"""

    def test_outside_repo_abstains_under_all_mode(self):
        # 仓库根之外 + 缺省 all → 弃权 path_outside；detail 必含归一前
        # path / 归一后 path / repo_root 及来源（判别装备锚）
        outside = self.outside_path()
        self.assert_abstain(
            self.run_hook(self.event_path(outside)), "path_outside",
            detail_parts=("path_raw=%r" % (outside,),
                          "path_norm=%r" % (os.path.abspath(outside),),
                          "repo_root=%r" % (self.repo,),
                          "repo_root_source=ZCODE_PROJECT_DIR"))

    def test_outside_repo_abstains_under_path_mode(self):
        self.write_project_config("path")
        self.assert_abstain(
            self.run_hook(self.event_path(self.outside_path())),
            "path_outside")

    def test_arbitrary_inside_subdir_allowed_under_all_mode(self):
        # 根内任意子目录（不限于 gen/）→ 放行
        self.assert_allow(
            self.run_hook(self.event_path(
                self.in_path(sub=("src", "nested")))),
            "all", "path")

    def test_arbitrary_inside_subdir_allowed_under_path_mode(self):
        self.write_project_config("path")
        self.assert_allow(
            self.run_hook(self.event_path(self.in_path(sub=("tools",)))),
            "path", "path")

    def test_repo_root_itself_abstains(self):
        # path 归一后等于 root 本身 → 不算在内，弃权 path_outside
        self.assert_abstain(
            self.run_hook(self.event_path(self.repo)), "path_outside")

    def test_cwd_fallback_reports_cwd_source(self):
        # 剥离 ZCODE_PROJECT_DIR → repo_root 回退 cwd 且来源标注 cwd
        #（temp 仓库内的脚本对 cwd（真实仓库根）而言在根外 → path_outside）
        self.assert_abstain(
            self.run_hook(self.event_path(self.in_path()),
                          with_project_dir=False),
            "path_outside",
            detail_parts=("repo_root_source=cwd",))

    def test_relative_path_resolved_against_hook_cwd(self):
        # 相对 path 按 hook 进程 cwd 归一（ZCODE_PROJECT_DIR 之外的基）
        # → 与注入 repo_root 不一致即弃权；detail 报归一前相对形
        relative = os.path.join("gen", "compiled.mjs")
        self.assert_abstain(
            self.run_hook(self.event_path(relative)),
            "path_outside",
            detail_parts=("path_raw=%r" % (relative,),
                          "repo_root=%r" % (self.repo,),
                          "repo_root_source=ZCODE_PROJECT_DIR"))


class PayloadShapeTest(HookCase):
    """判定链前三闸与 toolInput 形状闸：非法载荷逐闸弃权且退出 0；
    off 模式先于 toolInput 形状闸（判定链顺序锚）。"""

    def test_invalid_stdin_abstains(self):
        # 空串 / 非 JSON / 合法 JSON 但非 dict → 一律弃权 bad_payload
        for raw in ("", "not-json{", "[1, 2]"):
            self.assert_abstain(self.run_hook(raw), "bad_payload")

    def test_event_name_mismatch_abstains(self):
        # hookEventName 非 PermissionRequest（matcher 外事件）→ bad_event
        self.assert_abstain(
            self.run_hook(self.event({"path": self.in_path()},
                                     event_name="PreToolUse")),
            "bad_event")

    def test_tool_name_mismatch_abstains(self):
        # toolName 非 CreateWorkflow → bad_tool
        self.assert_abstain(
            self.run_hook(self.event({"path": self.in_path()},
                                     tool_name="Bash")),
            "bad_tool")

    def test_empty_payload_abstains(self):
        # 空事件 dict（键全缺）→ 弃权（首闸是 hookEventName 形状）
        self.assert_abstain(self.run_hook("{}"), "bad_event")

    def test_tool_input_not_dict_abstains(self):
        # toolInput 非 dict → bad_tool_input（缺省 all 模式下依然弃权）
        for raw_input in ("string-input", [], 7):
            self.assert_abstain(
                self.run_hook(self.event(raw_input)), "bad_tool_input")

    def test_off_mode_precedes_bad_tool_input(self):
        # 判定链顺序锚：mode == "off" 是第 4 步，先于第 5 步的
        # toolInput 形状闸 → off + 非 dict toolInput 报 disabled
        self.write_project_config("off")
        self.assert_abstain(
            self.run_hook(self.event("string-input")), "disabled")

    def test_empty_path_string_treated_as_inline(self):
        # path 是空 str → 非「非空 str」，落到 saved/inline 判定
        tool_input = {"path": ""}
        self.assert_allow(self.run_hook(self.event(tool_input)),
                          "all", "inline")
        self.write_project_config("path")
        self.assert_abstain(
            self.run_hook(self.event(tool_input)), "inline_under_path_mode",
            detail_parts=("kind=inline",))

    def test_saved_non_dict_treated_as_inline(self):
        # saved 非 dict（字符串）→ 不构成 saved 型，落到内联型
        tool_input = {"saved": "deploy"}
        self.assert_allow(self.run_hook(self.event(tool_input)),
                          "all", "inline")
        self.write_project_config("path")
        self.assert_abstain(
            self.run_hook(self.event(tool_input)), "inline_under_path_mode",
            detail_parts=("kind=inline",))


class HookPurityTest(unittest.TestCase):
    """钩子模块纯度：顶层 import 恰 json/os/sys（零 runtime import）；
    任务账本扫描面（_has_authorized_task / TERMINAL_STATUSES / tasks
    目录）已删除。"""

    def test_top_level_imports_only_json_os_sys(self):
        # AST 断言：模块顶层 import 列表只含 json / os / sys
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
        self.assertEqual(modules, {"json", "os", "sys"})

    def test_hook_source_has_no_ledger_scan(self):
        # 删除锚：旧任务账本扫描面不在源里
        source = HOOK_PATH.read_text(encoding="utf-8")
        for removed in ("_has_authorized_task", "TERMINAL_STATUSES",
                        '"tasks"'):
            self.assertNotIn(removed, source)


if __name__ == "__main__":
    unittest.main()
