#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""发布面契约测试（v3 P1-E：取代已删除的 scripts/validate_plugin.py
静态校验——发布面静态一致性由单元测试锁定）。

纯文件断言，零网络。以仓库根（tests/ 的上一级）为基准定位。

覆盖（v3 P1-E 规格 §3 / §5.2；v3.2 起含版本锚与决策记录面）：
  1. 双清单一致：marketplace.json 可解析，plugins 里恰有一个
     glm-conductor，其 version 与 .zcode-plugin/plugin.json 的
     version 相同，且双清单、CHANGELOG 首标题、README 徽章四处
     版本同为 EXPECTED_VERSION（现锚 3.2.0）；plugin.json 的
     name 为 glm-conductor；发布面 description（市场顶层自述 +
     marketplace 条目 + plugin.json，共三处）不含退役词汇；
  2. hooks.json 结构契约：恰三个事件（SessionStart / Stop /
     PermissionRequest）；每条 process 钩子 command=python3、脚本
     路径（${ZCODE_PLUGIN_ROOT}/hooks/ 开头）在磁盘上存在、有
     timeoutMs 与 statusMessage；PermissionRequest 的 matcher 为
     CreateWorkflow；
  3. agents/ 每个 .md 的 frontmatter 含 name 与 description，且
     name 与文件名（去扩展名）一致；glm-reviewer 不得含 model 键
     （跟随主模型），conductor-scout 的 tools 恰为只读工具集且
     model 钉为 GLM-5.3-Flash；
  4. skills/ 每个子目录都有 SKILL.md，frontmatter 含 name 与
     description，且 name 与目录名一致；
  5. skills/ 与 agents/ 全部文本中，每处非斜杠形态的
     glm-conductor:<name> 引用都能找到 agents/<name>.md（斜杠形态
     /glm-conductor:<name> 是 slash 命令引用，指向 commands/<name>
     .md——v2.7.0 W6 以来即排除，v3 起 quota 命令已并入 doctor）；
  6. runtime/ 与 hooks/ 下每个 .py 都能 py_compile 通过；
  7. cli.COMMANDS 恰为按字母序排列的 13 个动词命令；对不存在命令
     调用 cli.main([...]) 退出码为 2；journal.TASK_EVENTS 恰为 v3.2
     十二事件闭词汇表。
  8. docs/decisions/ 恰有 ADR-001 / ADR-002 / ADR-003 三个 Markdown
     决策记录。

运行：
    cd <repo_root> && PYTHONUTF8=1 python3 -m unittest tests.test_contracts -v
"""

import io
import json
import pathlib
import py_compile
import re
import sys
import unittest
from contextlib import redirect_stderr, redirect_stdout

REPO_ROOT = pathlib.Path(__file__).resolve().parents[1]
PLUGIN_ROOT = REPO_ROOT / "plugins" / "glm-conductor"

# cli 契约：插件根与 runtime 目录都接入 sys.path 后 import cli
# （v3 P1-E 规格 §3 逐字口径；cli.py 自己还会引导插件根——双保险）
for _path in (str(PLUGIN_ROOT), str(PLUGIN_ROOT / "runtime")):
    if _path not in sys.path:
        sys.path.insert(0, _path)
import cli  # noqa: E402
from runtime import journal  # noqa: E402

# —— 契约锚 ——

# cli.COMMANDS 的恰十三名（按字母序，合同 2.5）
EXPECTED_COMMANDS = ("compile", "config", "doctor", "finish", "handoff",
                     "launch", "reserve", "result", "review", "start",
                     "status", "validate", "wake")

# journal.TASK_EVENTS 的恰十二名（v3.2 任务状态机闭词汇表）
EXPECTED_TASK_EVENTS = (
    "task_started",         # 任务创建落盘（runtime.task.start_task）
    "batch_compiled",       # 批次编译产物落盘（task.record_batch）
    "batch_reserved",       # 批次取得 / 释放预约（task.reserve 等）
    "run_bound",            # run 绑定到批次（task.bind_run）
    "run_recorded",         # run 事实登记（task.record_result）
    "validation_recorded",  # 任务级验证记录（task.record_validation）
    "review_recorded",      # 任务级审查记录（task.record_review）
    "wake_armed",           # auto 模式唤醒武装（task.arm_wake）
    "wake_resumed",         # 定时唤醒恢复记账（task.record_wake_resumed）
    "waiting_user",         # 迁入 waiting_user（task.set_status）
    "cancel_requested",     # 取消请求登记（task.request_cancel）
    "task_finished",        # 终态收尾（task.complete / fail / cancel）
)

# 非 agent 引用排除：`/glm-conductor:<name>` 是 slash 命令引用，指向
# commands/<name>.md 而非 agents/<name>.md（v2.7.0 W6 以来即排除；
# v3 P2 起 commands/ 落有 run/status 等命令文件，斜杠引用合法存在）
AGENT_REF_RE = re.compile(r"(?<!/)glm-conductor:([A-Za-z0-9_][A-Za-z0-9_-]*)")

# glm-reviewer 不得含 model 键（跟随会话模型——v3 P1-E §5.2）
REVIEWER_NO_MODEL = "glm-reviewer"

# 版本号口径：X.Y.Z（CHANGELOG 标题与 README 徽章同款）
VERSION_NUMBER_RE = re.compile(r"\d+\.\d+\.\d+")

# v3.2.0 发布面版本锚：双清单、CHANGELOG 首标题、README 徽章四处同值
EXPECTED_VERSION = "3.2.0"

# 退役词汇黑名单（口径同 tests/test_prompt_surface.py 的
# FORBIDDEN_PHRASES，另含 solo/delegate 路由词汇；发布面 description
# 不得出现其中任何一个）
RETIRED_VOCAB = (
    "launch interview",
    "workflow-model-select",
    "worker-model-pin",
    "conductor-runner",
    "conductor-impl",
    "visual-implementer",
    "visual-reviewer",
    "selective route",
    "route reassessment",
    "croncreate",
    "delegability",
    "solo/delegate",
)


def _parse_frontmatter(text):
    """读 .md 文件的 `--- ... ---` frontmatter → dict（无 frontmatter
    → None）。仅认 `key: value` 行（单行标量），与被删除的
    scripts/validate_plugin.py 同款解析假设。"""
    if not text.startswith("---"):
        return None
    parts = text.split("---", 2)
    if len(parts) < 3:
        return None
    meta = {}
    for line in parts[1].splitlines():
        line = line.strip()
        if not line or ":" not in line:
            continue
        key, _, value = line.partition(":")
        meta[key.strip()] = value.strip()
    return meta


class ManifestContractTest(unittest.TestCase):
    """双清单一致：marketplace.json ↔ .zcode-plugin/plugin.json。"""

    @classmethod
    def setUpClass(cls):
        with io.open(str(REPO_ROOT / "marketplace.json"),
                     encoding="utf-8") as fh:
            cls.marketplace = json.load(fh)
        with io.open(str(PLUGIN_ROOT / ".zcode-plugin" / "plugin.json"),
                     encoding="utf-8") as fh:
            cls.plugin = json.load(fh)

    def test_marketplace_has_exactly_one_glm_conductor(self):
        plugins = self.marketplace.get("plugins")
        self.assertIsInstance(plugins, list)
        names = [entry.get("name") for entry in plugins
                 if isinstance(entry, dict)]
        self.assertEqual(names, ["glm-conductor"])

    def test_versions_match_and_plugin_name_fixed(self):
        entry = self.marketplace["plugins"][0]
        self.assertEqual(entry["version"], self.plugin["version"])
        self.assertEqual(self.plugin["name"], "glm-conductor")
        # 双清单版本必须同时等于 CHANGELOG.md 第一个 `## ` 标题中的
        # 版本号和 README.md 第一个版本徽章 version-<X.Y.Z> 的版本号
        # （终审修复第二轮·块 D）
        self.assertEqual(
            entry["version"], self._changelog_first_heading_version(),
            "清单版本应与 CHANGELOG.md 第一个 `## ` 标题的版本一致")
        self.assertEqual(
            entry["version"], self._readme_version_badge(),
            "清单版本应与 README.md 第一个版本徽章 version-<X.Y.Z> 一致")

    def test_version_surfaces_are_320(self):
        """双清单、CHANGELOG 首标题、README 徽章四处版本同为 3.2.0。"""
        self.assertEqual(self.marketplace["plugins"][0]["version"],
                         EXPECTED_VERSION)
        self.assertEqual(self.plugin["version"], EXPECTED_VERSION)
        self.assertEqual(self._changelog_first_heading_version(),
                         EXPECTED_VERSION)
        self.assertEqual(self._readme_version_badge(), EXPECTED_VERSION)

    def test_descriptions_free_of_retired_terms(self):
        """发布面 description（市场顶层自述、marketplace 条目、
        plugin.json）不含退役词汇。"""
        descriptions = (
            self.marketplace.get("description", ""),
            self.marketplace["plugins"][0].get("description", ""),
            self.plugin.get("description", ""),
        )
        for index, text in enumerate(descriptions):
            self.assertTrue(text, "description #%d 不应为空" % index)
            lowered = text.lower()
            for phrase in RETIRED_VOCAB:
                with self.subTest(description=index, phrase=phrase):
                    self.assertNotIn(
                        phrase, lowered,
                        "description #%d 出现退役词汇 %r" % (index, phrase))

    def _changelog_first_heading_version(self):
        """CHANGELOG.md 第一个 `## ` 标题中的版本号。"""
        with io.open(str(REPO_ROOT / "CHANGELOG.md"),
                     encoding="utf-8") as fh:
            for line in fh:
                if not line.startswith("## "):
                    continue
                match = VERSION_NUMBER_RE.search(line)
                if match is None:
                    self.fail("CHANGELOG.md 第一个 `## ` 标题缺少版本号：%r"
                              % line)
                return match.group(0)
        self.fail("CHANGELOG.md 没有 `## ` 标题")

    def _readme_version_badge(self):
        """README.md 第一个版本徽章 version-<X.Y.Z> 的版本号。"""
        with io.open(str(REPO_ROOT / "README.md"), encoding="utf-8") as fh:
            match = re.search(r"version-(\d+\.\d+\.\d+)", fh.read())
        if match is None:
            self.fail("README.md 没有 version-<X.Y.Z> 版本徽章")
        return match.group(1)


class HooksJsonContractTest(unittest.TestCase):
    """hooks.json 结构契约（恰三事件 + 每条 process 钩子形状）。"""

    @classmethod
    def setUpClass(cls):
        with io.open(str(PLUGIN_ROOT / "hooks" / "hooks.json"),
                     encoding="utf-8") as fh:
            cls.config = json.load(fh)

    def test_exactly_three_events(self):
        hooks = self.config.get("hooks")
        self.assertIsInstance(hooks, dict)
        self.assertEqual(
            set(hooks),
            {"SessionStart", "Stop", "PermissionRequest"})

    def test_permission_request_matcher_is_createworkflow(self):
        entries = self.config["hooks"]["PermissionRequest"]
        self.assertTrue(entries)
        self.assertEqual(entries[0].get("matcher"), "CreateWorkflow")

    def test_process_hooks_shape_and_scripts_exist(self):
        for event in ("SessionStart", "Stop", "PermissionRequest"):
            entries = self.config["hooks"][event]
            self.assertIsInstance(entries, list)
            self.assertTrue(entries, "%s 为空数组" % event)
            for entry in entries:
                for hook in entry.get("hooks", []):
                    self.assertEqual(hook.get("type"), "process",
                                     "%s 钩子 type 应为 process" % event)
                    self.assertEqual(hook.get("command"), "python3")
                    args = hook.get("args")
                    self.assertIsInstance(args, list)
                    self.assertTrue(args, "%s 钩子 args 为空" % event)
                    script = args[0]
                    self.assertTrue(
                        script.startswith("${ZCODE_PLUGIN_ROOT}/hooks/"),
                        "%s 钩子脚本路径形态非法：%r" % (event, script))
                    on_disk = PLUGIN_ROOT / "hooks" / (
                        script.split("/")[-1])
                    self.assertTrue(
                        on_disk.is_file(),
                        "钩子脚本缺失：%s" % script)
                    self.assertIn("timeoutMs", hook)
                    self.assertIn("statusMessage", hook)


class AgentFrontmatterContractTest(unittest.TestCase):
    """agents/ frontmatter：name 与文件名一致 + description 在场；
    侦察员的只读工具面与 Flash 模型、glm-reviewer 的不绑定面（v3 P1-E §5.2）。"""

    @classmethod
    def setUpClass(cls):
        cls.agents_dir = PLUGIN_ROOT / "agents"

    def test_every_agent_md_has_name_description_matching_filename(self):
        files = sorted(self.agents_dir.glob("*.md"))
        self.assertTrue(files, "agents/ 下无 .md 文件（解析锚失效）")
        for path in files:
            with self.subTest(agent=path.name):
                with io.open(str(path), encoding="utf-8") as fh:
                    meta = _parse_frontmatter(fh.read())
                self.assertIsNotNone(meta)
                self.assertTrue(meta.get("name"),
                                "%s frontmatter 缺 name" % path.name)
                self.assertTrue(meta.get("description"),
                                "%s frontmatter 缺 description" % path.name)
                self.assertEqual(
                    meta["name"], path.stem,
                    "%s 的 name 应与文件名一致" % path.name)

    def test_scout_is_read_only_and_pinned_to_flash(self):
        path = self.agents_dir / "conductor-scout.md"
        self.assertTrue(path.is_file(),
                        "agents/conductor-scout.md 缺失")
        with io.open(str(path), encoding="utf-8") as fh:
            meta = _parse_frontmatter(fh.read())
        self.assertTrue(meta.get("name"))
        self.assertTrue(meta.get("description"))
        self.assertEqual(
            meta.get("tools"), "Read, Glob, Grep, LS, NotebookRead",
            "conductor-scout 的 tools 应恰为五个只读工具")
        self.assertEqual(
            (meta.get("model") or "").strip('"'),
            "account:bigmodel-individual-coding-plan/GLM-5.3-Flash",
            "conductor-scout 的 model 应等于 GLM-5.3-Flash（去引号后比较）")

    def test_glm_reviewer_has_no_model_key(self):
        path = self.agents_dir / (REVIEWER_NO_MODEL + ".md")
        with io.open(str(path), encoding="utf-8") as fh:
            meta = _parse_frontmatter(fh.read())
        self.assertTrue(meta.get("name"))
        self.assertTrue(meta.get("description"))
        self.assertTrue(meta.get("tools"))
        self.assertNotIn("model", meta,
                         "glm-reviewer 不得含 model 键（跟随会话模型）")


class SkillFrontmatterContractTest(unittest.TestCase):
    """skills/ 结构：每个子目录都有 SKILL.md，frontmatter name 与
    目录名一致 + description 在场。"""

    def test_every_skill_dir_has_skill_md_with_matching_name(self):
        skills_dir = PLUGIN_ROOT / "skills"
        dirs = sorted(p for p in skills_dir.iterdir() if p.is_dir())
        self.assertTrue(dirs, "skills/ 下无子目录（解析锚失效）")
        for skill_dir in dirs:
            with self.subTest(skill=skill_dir.name):
                skill_md = skill_dir / "SKILL.md"
                self.assertTrue(skill_md.is_file(),
                                "skills/%s/SKILL.md 缺失" % skill_dir.name)
                with io.open(str(skill_md), encoding="utf-8") as fh:
                    meta = _parse_frontmatter(fh.read())
                self.assertIsNotNone(meta)
                self.assertTrue(meta.get("name"))
                self.assertTrue(meta.get("description"))
                self.assertEqual(
                    meta["name"], skill_dir.name,
                    "skills/%s 的 name 应与目录名一致" % skill_dir.name)


class AgentReferenceContractTest(unittest.TestCase):
    """skills/ 与 agents/ 全部文本：凡出现的非斜杠形态 glm-conductor:<name>
    引用都能找到 agents/<name>.md。

    v3 P2 重写提示面后这类引用可能合法地缺席——新文本以斜杠形态
    /glm-conductor:<name> 指向 commands/ 下的命令、以裸名指向 agent
    ——因此不再要求至少一条，只校验“存在者必可解析”。"""

    def test_every_agent_reference_resolves_to_agents_file(self):
        refs = set()
        for base in (PLUGIN_ROOT / "skills", PLUGIN_ROOT / "agents"):
            for path in sorted(base.rglob("*.md")):
                with io.open(str(path), encoding="utf-8") as fh:
                    text = fh.read()
                for match in AGENT_REF_RE.finditer(text):
                    refs.add(match.group(1))
        for name in sorted(refs):
            self.assertTrue(
                (PLUGIN_ROOT / "agents" / (name + ".md")).is_file(),
                "glm-conductor:%s 引用无对应 agents/%s.md" % (name, name))


class RuntimeCompilesContractTest(unittest.TestCase):
    """runtime/ 与 hooks/ 下每个 .py 都能 py_compile 通过。"""

    def test_every_py_file_compiles(self):
        checked = 0
        for base in (PLUGIN_ROOT / "runtime", PLUGIN_ROOT / "hooks"):
            for path in sorted(base.rglob("*.py")):
                if "__pycache__" in path.parts:
                    continue
                with self.subTest(module=str(path.relative_to(REPO_ROOT))):
                    py_compile.compile(str(path), doraise=True)
                checked += 1
        self.assertGreaterEqual(checked, 20,
                                "py 文件数异常（解析锚失效）")


class DecisionRecordsContractTest(unittest.TestCase):
    """docs/decisions/ 恰有 ADR-001 / ADR-002 / ADR-003 三个 Markdown
    决策记录（v3.2 新增发布面契约）。"""

    def test_exactly_three_adr_markdown_files(self):
        decisions_dir = REPO_ROOT / "docs" / "decisions"
        files = sorted(p.name for p in decisions_dir.glob("*.md")
                       if p.is_file())
        self.assertEqual(
            files,
            ["ADR-001-v3-scope.md",
             "ADR-002-v3.1-roles-and-peak.md",
             "ADR-003-v3.2-single-entry-and-trust.md"])


class CliJournalContractTest(unittest.TestCase):
    """cli.COMMANDS 恰十三名 + 未知命令退出码 2；journal.TASK_EVENTS
    恰十二名。"""

    def test_commands_exactly_thirteen_sorted(self):
        self.assertEqual(cli.COMMANDS, EXPECTED_COMMANDS)
        self.assertEqual(list(cli.COMMANDS), sorted(cli.COMMANDS))

    def test_unknown_command_exit_code_2(self):
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = cli.main(["no-such-command"])
        self.assertEqual(code, 2)
        self.assertIn("Unknown command", out.getvalue())

    def test_task_events_exactly_twelve_v32_names(self):
        self.assertEqual(tuple(journal.TASK_EVENTS), EXPECTED_TASK_EVENTS)


if __name__ == "__main__":
    unittest.main()
