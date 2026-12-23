#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""发布面契约测试（取代已删除的 scripts/validate_plugin.py
静态校验——发布面静态一致性由单元测试锁定）。

纯文件断言，零网络。以仓库根（tests/ 的上一级）为基准定位。

覆盖（含版本锚与决策记录面）：
  1. 双清单一致：marketplace.json 可解析，plugins 里恰有一个
     glm-conductor，其 version 与 .zcode-plugin/plugin.json 的
     version 相同，且双清单、CHANGELOG 首标题、README 徽章四处
     版本同为 EXPECTED_VERSION（现锚 3.3.0）；plugin.json 的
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
     .md——agents/ 目录排除，quota 命令已并入 doctor）；
  6. runtime/ 与 hooks/ 下每个 .py 都能 py_compile 通过；
  7. cli.COMMANDS 恰为按字母序排列的 13 个动词命令；对不存在命令
     调用 cli.main([...]) 退出码为 2；journal.TASK_EVENTS 恰为 v3.2
     十三事件闭词汇表。
  8. docs/decisions/ 恰有 ADR-001 / ADR-002 / ADR-003 三个 Markdown
     决策记录。
  9. 文档对齐（v3.2.0 复审 M16 / L15 的文档半）：runtime.messages.CLI_USAGE
     列出全部十三命令词与三个新形态（--rejected、
     config <get|set|list|trust>、wake --pre-task）；README.zh-CN.md
     首个版本徽章与 plugin.json 的 version 同值；三份文档的终审派发
     顺序一致（先派发 glm-reviewer 一次并记下 agent id，再登记
     pending --dispatch <agent id>），且 troubleshooting 的 review 行
     动作列（第三列）以「No verdict yet: dispatch `glm-reviewer`
     once」开头；六份发布面文档不得再出现「宿主覆盖在读序中先于
     仓库副本」的旧口径（复审 M16 的六条旧措辞逐文档锁定）；六份
     发布面文档里的 result 命令示例（读到收尾反引号）要么省略
     （含 ...）要么带 --batch；runbook 恰有一段写明「已请求未确认的
     取消不改 next_action 值、status 对 running / unknown /
     verify_submit / await_submit 改报取消提示」，runtime.recovery
     备有四个 ACTION_HINT_CANCEL_* 模板。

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
# （cli.py 自己还会引导插件根——双保险）
for _path in (str(PLUGIN_ROOT), str(PLUGIN_ROOT / "runtime")):
    if _path not in sys.path:
        sys.path.insert(0, _path)
import cli  # noqa: E402
from runtime import journal  # noqa: E402
from runtime import messages  # noqa: E402
from runtime import recovery  # noqa: E402

# —— 契约锚 ——

# cli.COMMANDS 的恰十三名（按字母序，合同 2.5）
EXPECTED_COMMANDS = ("compile", "config", "doctor", "finish", "handoff",
                     "launch", "reserve", "result", "review", "start",
                     "status", "validate", "wake")

# journal.TASK_EVENTS 的恰十三名（v3.2 任务状态机闭词汇表）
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
    "wake_patrol",          # 定时唤醒到点但主会话无事可做（不计数）
    "waiting_user",         # 迁入 waiting_user（task.set_status）
    "cancel_requested",     # 取消请求登记（task.request_cancel）
    "task_finished",        # 终态收尾（task.complete / fail / cancel）
)

# 非 agent 引用排除：`/glm-conductor:<name>` 是 slash 命令引用，指向
# commands/<name>.md 而非 agents/<name>.md（agents/ 目录排除；
# commands/ 落有 run/status 等命令文件，斜杠引用合法存在）
AGENT_REF_RE = re.compile(r"(?<!/)glm-conductor:([A-Za-z0-9_][A-Za-z0-9_-]*)")

# glm-reviewer 不得含 model 键（跟随会话模型）
REVIEWER_NO_MODEL = "glm-reviewer"

# 版本号口径：X.Y.Z（CHANGELOG 标题与 README 徽章同款）
VERSION_NUMBER_RE = re.compile(r"\d+\.\d+\.\d+")

# v3.3.0 发布面版本锚：双清单、CHANGELOG 首标题、README 徽章四处同值
EXPECTED_VERSION = "3.3.0"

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


def _read_repo(relpath):
    """读仓库根相对路径文件 → 文本（UTF-8）。"""
    with io.open(str(REPO_ROOT / relpath), encoding="utf-8") as fh:
        return fh.read()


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

    def test_version_surfaces_are_330(self):
        """双清单、CHANGELOG 首标题、README 徽章四处版本同为 3.3.0。"""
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
    侦察员的只读工具面与 Flash 模型、glm-reviewer 的不绑定面。"""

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

    提示面重写后这类引用可能合法地缺席——新文本以斜杠形态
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
    恰十三名。"""

    def test_commands_exactly_thirteen_sorted(self):
        self.assertEqual(cli.COMMANDS, EXPECTED_COMMANDS)
        self.assertEqual(list(cli.COMMANDS), sorted(cli.COMMANDS))

    def test_unknown_command_exit_code_2(self):
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = cli.main(["no-such-command"])
        self.assertEqual(code, 2)
        self.assertIn("Unknown command", out.getvalue())

    def test_task_events_exactly_thirteen_v32_names(self):
        self.assertEqual(tuple(journal.TASK_EVENTS), EXPECTED_TASK_EVENTS)


class DocumentAlignmentContractTest(unittest.TestCase):
    """v3.2.0 复审 M16 / L15（文档半）的文档对齐契约：五处文档与代码、
    与三份参考文档之间保持一致，漂移即失败。"""

    @classmethod
    def setUpClass(cls):
        with io.open(str(PLUGIN_ROOT / ".zcode-plugin" / "plugin.json"),
                     encoding="utf-8") as fh:
            cls.plugin = json.load(fh)

    def test_cli_usage_lists_every_command_and_form(self):
        """CLI_USAGE 列出全部十三个命令词（行首或文档化备选形态），
        且含 --rejected、config <get|set|list|trust> 与 wake --pre-task
        三个新形态。"""
        usage = messages.CLI_USAGE
        lines = usage.splitlines()
        for name in cli.COMMANDS:
            with self.subTest(command=name):
                at_line_start = any(
                    line.startswith("  ")
                    and line[2:].split(" ", 1)[0] == name
                    for line in lines)
                as_alternative = re.search(
                    r"<[^<>\n]*\b%s\b[^<>\n]*>" % re.escape(name),
                    usage) is not None
                self.assertTrue(
                    at_line_start or as_alternative,
                    "CLI_USAGE 缺命令词 %r" % name)
        for form in ("--rejected", "config <get|set|list|trust>",
                     "wake --pre-task"):
            self.assertIn(form, usage, "CLI_USAGE 缺形态 %r" % form)

    def test_no_release_document_states_the_old_role_order(self):
        """六份发布面文档都不得再出现「宿主覆盖在读序中先于仓库副本」
        的旧口径（v3.2.0 复审 M16 的锁）：六条旧措辞逐文档对照，任一
        出现即失败。措辞取自复审记录，不取自历史文件。"""
        old_wordings = (
            ("README.md",
             "the model override in ZCode's agent settings, "
             "then `.zcode/agents/<agent>.md` in your repository"),
            ("README.zh-CN.md",
             "ZCode 的 agent 设置里的模型覆盖，然后是你仓库里的"),
            ("docs/architecture.md",
             "the model resolution order is the host agent-settings "
             "override, then a same-name agent file"),
            ("docs/troubleshooting.md",
             "a model override in ZCode's agent settings, "
             "then a same-name agent file"),
            ("plugins/glm-conductor/skills/conductor/references/runbook.md",
             "the override in the host's agent settings, "
             "the workspace-level"),
            ("docs/decisions/ADR-003-v3.2-single-entry-and-trust.md",
             "the host's agent-setting override, then a workspace"),
        )
        for relpath, wording in old_wordings:
            with self.subTest(document=relpath):
                self.assertNotIn(
                    wording, _read_repo(relpath),
                    "old role-order wording still present in %s: %r"
                    % (relpath, wording))

    def test_readme_zh_version_badge_matches_plugin_json(self):
        """README.zh-CN.md 首个 version-<X.Y.Z> 版本徽章与
        plugin.json 的 version 同值（镜像 README.md 的既有锚）。"""
        with io.open(str(REPO_ROOT / "README.zh-CN.md"),
                     encoding="utf-8") as fh:
            match = re.search(r"version-(\d+\.\d+\.\d+)", fh.read())
        self.assertIsNotNone(
            match, "README.zh-CN.md 没有 version-<X.Y.Z> 版本徽章")
        self.assertEqual(match.group(1), self.plugin["version"])

    def test_review_dispatch_order_is_the_same_in_every_document(self):
        """三份文档的终审派发顺序一致：先派发 glm-reviewer 一次并记下
        agent id，再登记 pending --dispatch <agent id>；troubleshooting
        的 review 行动作列（第三列）以「No verdict yet: dispatch
        `glm-reviewer` once」开头——这条与位置无关，旧行（动作以
        「No verdict yet: `conductor review <task> glm-reviewer
        pending`, dispatch」开头）过不了。"""
        # docs/troubleshooting.md 的 review 行（M16）：先派发、后登记
        trouble = _read_repo("docs/troubleshooting.md")
        rows = [line for line in trouble.splitlines()
                if line.startswith("| review missing")]
        self.assertEqual(len(rows), 1, "troubleshooting.md 的 review 行不唯一")
        row = rows[0]
        dispatch_at = row.find("dispatch `glm-reviewer` once")
        record_at = row.find("pending --dispatch <agent id>")
        self.assertNotEqual(
            dispatch_at, -1, "review 行缺「先派发一次」锚句")
        self.assertNotEqual(
            record_at, -1, "review 行缺「登记 --dispatch <agent id>」锚句")
        self.assertLess(
            dispatch_at, record_at,
            "review 行的派发指令应先于 pending --dispatch 登记")
        self.assertNotIn(
            "pending`, dispatch", row,
            "review 行仍是旧口径（先登记 pending 再派发）")
        # 动作列（第三列）前缀（M16 的齿）：与位置无关——旧行的动作以
        # 「No verdict yet: `conductor review <task> glm-reviewer
        # pending`, dispatch」开头，上面的位置比较在旧行上也成立
        cells = row.strip().strip("|").split(" | ")
        self.assertEqual(len(cells), 3,
                         "the review row must have exactly three cells: %r"
                         % row)
        self.assertTrue(
            cells[2].startswith(
                "No verdict yet: dispatch `glm-reviewer` once"),
            "the review row's action cell (third) must start with "
            "'No verdict yet: dispatch `glm-reviewer` once', got: %r"
            % cells[2])

        # SKILL.md 的 [5] review 步骤：先派发、后登记
        skill = _read_repo(
            "plugins/glm-conductor/skills/conductor/SKILL.md")
        skill_dispatch = skill.find("dispatch `glm-reviewer` once")
        skill_record = skill.find("<cli> review <task_id> glm-reviewer pending")
        self.assertNotEqual(
            skill_dispatch, -1, "SKILL.md 缺「dispatch glm-reviewer once」锚句")
        self.assertNotEqual(
            skill_record, -1, "SKILL.md 缺 review 登记形态锚句")
        self.assertLess(
            skill_dispatch, skill_record,
            "SKILL.md 的派发指令应先于 pending 登记")

        # contracts.md 的终审协议：先派发并记下 agent id，再写登记形态
        contracts = _read_repo(
            "plugins/glm-conductor/skills/conductor/references/contracts.md")
        contracts_dispatch = contracts.find("Dispatch first, note the agent id")
        contracts_record = contracts.find("`--dispatch <agent id>`")
        self.assertNotEqual(
            contracts_dispatch, -1, "contracts.md 缺「Dispatch first」锚句")
        self.assertNotEqual(
            contracts_record, -1, "contracts.md 缺 --dispatch <agent id> 锚句")
        self.assertLess(
            contracts_dispatch, contracts_record,
            "contracts.md 的派发指令应先于登记形态")

    def test_result_examples_carry_the_batch_flag(self):
        """六份发布面文档里每处 result 命令示例（读到收尾反引号）要么
        省略（含 ...）要么带 --batch；裸动词提及（如 `conductor result`）
        不是示例，不在契约内。"""
        docs = (
            "docs/troubleshooting.md",
            "plugins/glm-conductor/skills/conductor/SKILL.md",
            "plugins/glm-conductor/skills/conductor/references/runbook.md",
            "plugins/glm-conductor/skills/conductor/references/contracts.md",
            "README.md",
            "README.zh-CN.md",
        )
        # 示例 = 裸动词 / conductor <动词> / <cli> <动词> 形态后跟参数
        # （读到收尾反引号）；裸动词提及（如 `conductor result`）不算
        span_re = re.compile(r"`([^`\n]*)`")
        example_re = re.compile(r"^(?:conductor |<cli> )?result\s+\S")
        offenders = []
        for rel in docs:
            text = _read_repo(rel)
            for match in span_re.finditer(text):
                span = match.group(1)
                if not example_re.match(span):
                    continue
                if "..." in span or "--batch" in span:
                    continue
                offenders.append("%s: `%s`" % (rel, span))
        self.assertEqual(
            offenders, [],
            "result 命令示例缺 --batch / 省略号：%r" % offenders)

    def test_runbook_names_the_cancel_hint(self):
        """runbook 恰有一段点名：已请求未确认的取消不改任何 next_action
        值，status 对 running / unknown / verify_submit / await_submit
        改报取消提示；runtime.recovery 备有四个取消提示模板。"""
        text = _read_repo(
            "plugins/glm-conductor/skills/conductor/references/runbook.md")
        paragraphs = [p for p in re.split(r"\n\s*\n", text) if p.strip()]
        values = ("running", "unknown", "verify_submit", "await_submit")
        hits = [
            p for p in paragraphs
            if ("A cancel that is requested but not confirmed changes none "
                "of these values" in p
                and all(("`%s`" % v) in p for v in values))
        ]
        self.assertEqual(
            len(hits), 1,
            "runbook.md 应恰有一段同时点名取消提示与四个 next_action 值")
        for name in ("ACTION_HINT_CANCEL_IN_FLIGHT",
                     "ACTION_HINT_CANCEL_UNKNOWN",
                     "ACTION_HINT_CANCEL_SUBMIT_UNKNOWN",
                     "ACTION_HINT_CANCEL_AWAIT_SUBMIT"):
            self.assertTrue(
                hasattr(recovery, name),
                "runtime.recovery 缺取消提示模板 %s" % name)


if __name__ == "__main__":
    unittest.main()
