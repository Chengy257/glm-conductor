#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""提示面契约测试(v3.2 B12a):一个技能、两个参考文件、一个命令
(glm-conductor.md)、两个角色(glm-reviewer、conductor-scout)。

纯文件断言,零网络。以仓库根(tests/ 的上一级)为基准定位;
`import cli` 引导与 tests/test_contracts.py 同款。逐字一致性由主会话
对照规格验收,本测试不依赖 `.local-dev/`。

运行:
    cd <repo_root> && PYTHONUTF8=1 python3 -m unittest tests.test_prompt_surface -v
"""

import io
import json
import pathlib
import re
import sys
import unittest

REPO_ROOT = pathlib.Path(__file__).resolve().parents[1]
PLUGIN_ROOT = REPO_ROOT / "plugins" / "glm-conductor"

# cli 契约:插件根与 runtime 目录都接入 sys.path 后 import cli
# (与 tests/test_contracts.py 同款引导,双保险)
for _path in (str(PLUGIN_ROOT), str(PLUGIN_ROOT / "runtime")):
    if _path not in sys.path:
        sys.path.insert(0, _path)
import cli  # noqa: E402

# —— 路径锚 ——

SKILL_DIR = PLUGIN_ROOT / "skills" / "conductor"
COMMANDS_DIR = PLUGIN_ROOT / "commands"
AGENTS_DIR = PLUGIN_ROOT / "agents"

# 行数上限(v3.2 B12a:技能 200、两个参考文件各 150、两个角色各 80)
LINE_LIMITS = (
    ("skills/conductor/SKILL.md", 200),
    ("skills/conductor/references/contracts.md", 150),
    ("skills/conductor/references/runbook.md", 150),
    ("agents/glm-reviewer.md", 80),
    ("agents/conductor-scout.md", 80),
)

# CLI 调用写法扫描面:技能、两个参考文件 + commands/glm-conductor.md
# (v3.2 的唯一入口;run.md / status.md 已在 B12a 删除)
CLI_SCAN_FILES = (
    "skills/conductor/SKILL.md",
    "skills/conductor/references/contracts.md",
    "skills/conductor/references/runbook.md",
    "commands/glm-conductor.md",
)

# 3.1.0 旧词汇黑名单(统一小写后做子串匹配):启动访谈与路由体系的
# 词汇、已退役且未恢复的 conductor-runner / conductor-impl、已退役的
# 视觉角色,以及 v3.2 退役的命名空间入口与已并入批次的账本/导出名。
FORBIDDEN_PHRASES = (
    "launch interview",
    "workflow-model-select",
    "worker-model-pin",
    "/glm-conductor:run",
    "/glm-conductor:status",
    "workflow_runs",
    "record_launch",
    "conductor-runner",
    "conductor-impl",
    "visual-implementer",
    "visual-reviewer",
    "selective route",
    "route reassessment",
    "croncreate",
    "delegability",
)

# CLI 调用写法:`<cli> <command>`(只取第一个词,子命令形态由此自然覆盖)
CLI_CALL_RE = re.compile(r"<cli> ([a-z]+)")

# 不成体系的 `conductor xxx` 说法;`glm-conductor wake` 因连字符被排除
CONDUCTOR_PHRASE_RE = re.compile(r"(?<![A-Za-z:/-])conductor ([a-z]+)")


def _read(relpath):
    """读插件内相对路径文件 → 文本(UTF-8)。"""
    with io.open(str(PLUGIN_ROOT / relpath), encoding="utf-8") as fh:
        return fh.read()


def _parse_frontmatter(text):
    """读 .md 文件的 `--- ... ---` frontmatter → dict(无 frontmatter
    → None)。仅认 `key: value` 行(单行标量),与 tests/test_contracts.py
    同款解析假设。"""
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


class PromptSurfaceLineLimitTest(unittest.TestCase):
    """行数上限(按 splitlines() 计)。"""

    def test_line_limits(self):
        for rel, limit in LINE_LIMITS:
            text = _read(rel)
            with self.subTest(file=rel):
                self.assertLessEqual(
                    len(text.splitlines()), limit,
                    "%s 行数 %d 超上限 %d" % (rel, len(text.splitlines()),
                                             limit))


class PromptSurfaceLayoutTest(unittest.TestCase):
    """目录面:skills/、references/、agents/、commands/ 的恰有集合。"""

    def test_skills_has_exactly_one_conductor_dir(self):
        dirs = sorted(p.name for p in (PLUGIN_ROOT / "skills").iterdir()
                      if p.is_dir())
        self.assertEqual(dirs, ["conductor"])

    def test_conductor_skill_md_name_matches_dir(self):
        meta = _parse_frontmatter(_read("skills/conductor/SKILL.md"))
        self.assertIsNotNone(meta)
        self.assertEqual(meta.get("name"), "conductor")

    def test_references_are_exactly_contracts_and_runbook(self):
        entries = sorted(p.name for p in (SKILL_DIR / "references").iterdir())
        self.assertEqual(entries, ["contracts.md", "runbook.md"])

    def test_agents_are_exactly_reviewer_and_scout(self):
        entries = sorted(p.name for p in AGENTS_DIR.iterdir())
        self.assertEqual(entries, ["conductor-scout.md", "glm-reviewer.md"])

    def test_commands_exact_set(self):
        entries = sorted(p.name for p in COMMANDS_DIR.iterdir())
        self.assertEqual(entries, ["glm-conductor.md"])


class PromptSurfaceCliCallTest(unittest.TestCase):
    """CLI 调用写法:`<cli> <command>`,命令名全部落在 cli.COMMANDS 内;
    正文不得出现不成体系的 `conductor xxx` 说法。"""

    def test_cli_invocations_use_valid_commands(self):
        for rel in CLI_SCAN_FILES:
            text = _read(rel)
            with self.subTest(file=rel):
                for name in CLI_CALL_RE.findall(text):
                    self.assertIn(
                        name, cli.COMMANDS,
                        "%s 里 <%s> 不是 cli.COMMANDS 中的命令" % (rel, name))

    def test_skill_md_covers_all_thirteen_commands(self):
        text = _read("skills/conductor/SKILL.md")
        names = set(CLI_CALL_RE.findall(text))
        self.assertEqual(names, set(cli.COMMANDS))

    def test_no_unanchored_conductor_phrases(self):
        for rel in CLI_SCAN_FILES:
            text = _read(rel)
            with self.subTest(file=rel):
                for match in CONDUCTOR_PHRASE_RE.finditer(text):
                    prefix = text[max(0, match.start() - 6):match.start()]
                    if prefix == "<cli> ":
                        self.assertIn(
                            match.group(1), cli.COMMANDS,
                            "%s 里 <cli> conductor %s 不是有效命令"
                            % (rel, match.group(1)))
                    else:
                        self.fail(
                            "%s 出现不成体系的 conductor 说法:%r"
                            % (rel, match.group(0)))


class PromptSurfaceForbiddenVocabTest(unittest.TestCase):
    """旧词汇零出现(skills/conductor/、commands/、agents/glm-reviewer.md、
    agents/conductor-scout.md,大小写不敏感)。"""

    def _scan_paths(self):
        paths = [p for p in sorted(SKILL_DIR.rglob("*")) if p.is_file()]
        paths.extend(sorted(COMMANDS_DIR.iterdir()))
        paths.append(AGENTS_DIR / "glm-reviewer.md")
        paths.append(AGENTS_DIR / "conductor-scout.md")
        return paths

    def test_old_vocab_zero_occurrence(self):
        paths = self._scan_paths()
        self.assertTrue(paths, "扫描面为空(解析锚失效)")
        for path in paths:
            text = _read(str(path.relative_to(PLUGIN_ROOT))).lower()
            for phrase in FORBIDDEN_PHRASES:
                with self.subTest(file=path.name, phrase=phrase):
                    self.assertNotIn(
                        phrase, text,
                        "%s 出现旧词汇 %r" % (path, phrase))


class IntentRoutingSurfaceTest(unittest.TestCase):
    """SKILL.md 含意图路由十一个语义的英文行(关键字锚定);
    入口命令文件正文含空输入的固定锚句。"""

    INTENT_ANCHORS = (
        # (语义, SKILL.md 里必须出现的关键字锚)
        ("empty input", "Never turn an earlier chat message into a task"),
        ("natural-language goal", "Enter [1] directly"),
        ("spec path", "--spec <path>"),
        ("progress question", "never start, resume, stop or finish"),
        ("continue", "never re-create the task"),
        ("pause", "--wait"),
        ("cancel real stop", "TaskStop"),
        ("interrupted review", "--interrupted"),
        ("extra round", "--extra-round"),
        ("trust after first card", "config trust on"),
        ("handoff", "handoff"),
        ("carrier wake", "--carrier"),
        ("unknown submission", "--unknown"),
        ("read-only question", "No write task, no workflow"),
        ("config change", "config get|set"),
        ("help", "List the real usage"),
    )

    ENTRY_EMPTY_ANCHOR = "Do not turn an earlier chat message into a task on your own"

    def test_skill_md_has_intent_routing_lines(self):
        text = _read("skills/conductor/SKILL.md")
        for semantic, anchor in self.INTENT_ANCHORS:
            with self.subTest(semantic=semantic):
                self.assertIn(
                    anchor, text,
                    "SKILL.md 缺意图路由锚 %r(语义 %s)" % (anchor, semantic))

    def test_entry_body_empty_input_anchor(self):
        body = _read("commands/glm-conductor.md").split("---", 2)[2]
        self.assertIn(
            self.ENTRY_EMPTY_ANCHOR, body,
            "入口命令正文缺空输入锚句")


class PromptSurfaceFrontmatterTest(unittest.TestCase):
    """角色文件的 frontmatter / 正文锚。"""

    def test_glm_reviewer_no_model_key_and_verdict_line(self):
        text = _read("agents/glm-reviewer.md")
        meta = _parse_frontmatter(text)
        self.assertIsNotNone(meta)
        self.assertTrue(meta.get("name"))
        self.assertTrue(meta.get("description"))
        self.assertNotIn(
            "model", meta,
            "glm-reviewer 不得含 model 键(跟随会话模型)")
        body = text.split("---", 2)[2]
        self.assertIn("VERDICT: ship | fix-first | rethink", body)


class PromptSurfaceManifestTest(unittest.TestCase):
    """plugin.json:可解析,description 不含退役说法。"""

    @classmethod
    def setUpClass(cls):
        with io.open(str(PLUGIN_ROOT / ".zcode-plugin" / "plugin.json"),
                     encoding="utf-8") as fh:
            cls.plugin = json.load(fh)

    def test_plugin_json_parses(self):
        self.assertEqual(self.plugin.get("name"), "glm-conductor")

    def test_plugin_description_free_of_retired_terms(self):
        description = self.plugin.get("description", "").lower()
        self.assertNotIn(
            "solo/delegate", description,
            "plugin.json description 不得再提 solo/delegate 路由")


class EntryCommandTests(unittest.TestCase):
    """统一入口命令文件 commands/glm-conductor.md:frontmatter、裸名
    命令名与插件同名、清单显式声明 commands 目录、正文恰一处
    $ARGUMENTS。"""

    @classmethod
    def setUpClass(cls):
        cls.entry_text = _read("commands/glm-conductor.md")
        cls.entry_meta = _parse_frontmatter(cls.entry_text)
        cls.entry_body = cls.entry_text.split("---", 2)[2]
        with io.open(str(PLUGIN_ROOT / ".zcode-plugin" / "plugin.json"),
                     encoding="utf-8") as fh:
            cls.plugin = json.load(fh)

    def test_entry_file_frontmatter(self):
        self.assertIsNotNone(self.entry_meta)
        self.assertEqual(
            sorted(self.entry_meta.keys()),
            ["argument-hint", "description", "skills"])
        self.assertEqual(self.entry_meta.get("skills"),
                         "glm-conductor:conductor")
        hint = self.entry_meta.get("argument-hint", "")
        self.assertIn("goal", hint)
        self.assertIn("help", hint)

    def test_entry_file_name_is_plugin_name(self):
        # 宿主以「去扩展名文件名 == 插件名」注册裸名斜杠命令
        self.assertEqual((COMMANDS_DIR / "glm-conductor.md").stem,
                         self.plugin.get("name"))

    def test_manifest_declares_commands(self):
        self.assertEqual(self.plugin.get("commands"), "commands")
        self.assertTrue(COMMANDS_DIR.is_dir())

    def test_entry_body_substitutes_arguments_once(self):
        self.assertEqual(self.entry_body.count("$ARGUMENTS"), 1)
        self.assertIn("glm-conductor:conductor", self.entry_body)


class WorkflowToolSurfaceTest(unittest.TestCase):
    """工作流工具面(按需宿主):技能在 [1] / [3] 开头检查 CreateWorkflow,
    缺失时停泊任务并交一行 /workflow 入口;经宿主 /workflow 命令到达的请求
    按同一入口路由(机械锚 = 宿主命令提示首行);运行手册有对应的停泊说明
    与排障行。"""

    SKILL_ANCHORS = (
        # (语义, SKILL.md 里必须出现的关键字锚)
        ("entry after /workflow in the description",
         "a request sent after the host's /workflow is the same entry"),
        ("check section", "## Workflow tools first"),
        ("checked before analyze and before dispatch",
         "At the top of [1] and again at the top of [3]"),
        ("deferred tools count as present",
         "among the tools a tool search can load"),
        ("host note recognized",
         "appear after a message that starts with `/workflow`"),
        ("park the task", "`<cli> wake <task_id> --wait`"),
        ("one line to paste", "`/workflow /glm-conductor <request>`"),
        ("disabled host named", "`dynamicWorkflowMode` is `disabled`"),
        ("routing rule count", "Four routing rules:"),
        ("host command prompt anchor", "Run custom command /workflow."),
        ("host command body anchor",
         "design and launch a dynamic workflow for this request:"),
        ("no analysis before the tools are there",
         "Do not analyze, `start`, write specs or reserve"),
        ("never hand-write the host's workflow", "never hand-write one"),
        ("[3] backstop", "as under *Workflow tools first*"),
        ("disabled host parks too", "Park an `active` task the same way first"),
        ("no Agent stand-in", "`Agent` is no stand-in"),
        ("never change a host setting",
         "never change a host setting yourself"),
        ("[3] backstop prohibition",
         "do not submit and do not stand in with `Agent`"),
        ("what the reply may promise",
         "makes the host register the tools and carries the request"),
    )
    RUNBOOK_ANCHORS = (
        ("parked explanation", "Parked for want of the workflow tools"),
        ("trouble row", "No `CreateWorkflow` in the session at all"),
    )

    def test_skill_md_has_workflow_tool_surface_anchors(self):
        text = _read("skills/conductor/SKILL.md")
        for semantic, anchor in self.SKILL_ANCHORS:
            with self.subTest(semantic=semantic):
                self.assertIn(
                    anchor, text,
                    "SKILL.md 缺工作流工具面锚 %r(语义 %s)" % (anchor, semantic))

    def test_runbook_has_workflow_tool_surface_anchors(self):
        text = _read("skills/conductor/references/runbook.md")
        for semantic, anchor in self.RUNBOOK_ANCHORS:
            with self.subTest(semantic=semantic):
                self.assertIn(
                    anchor, text,
                    "runbook.md 缺工作流工具面锚 %r(语义 %s)" % (anchor, semantic))

    def test_runbook_on_demand_row_has_two_cells(self):
        # 排障表是两列表(Symptom | Action):按需工作流这一行必须恰为两格
        # (三个竖线),多出的格会被 Markdown 渲染器丢弃
        text = _read("skills/conductor/references/runbook.md")
        rows = [line for line in text.splitlines()
                if line.startswith("| No `CreateWorkflow` in the session at all")]
        self.assertEqual(len(rows), 1, rows)
        self.assertEqual(rows[0].count("|"), 3,
                         "该行应恰为两格(三个竖线): %r" % rows[0])


if __name__ == "__main__":
    unittest.main()
