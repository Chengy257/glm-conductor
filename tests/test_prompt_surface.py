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


class ContinuitySurfaceTest(unittest.TestCase):
    """续跑计时器默认且机械强制：技能在分析前先武装任务前计时器，reserve
    与 Stop 守卫在未武装时拒绝 / 拦停，唤醒只有给主会话派了活才计数；
    运行手册写明预算口径与排障行，且每张表的每一行竖线数与表头一致
    （未转义的竖线会让渲染器丢掉整格）。"""

    SKILL_ANCHORS = (
        ("timer before analysis", "## Resume timer first"),
        ("pre-task plan command", "`<cli> wake --pre-task`"),
        ("before reading anything", "before you read anything"),
        ("pre-task registration",
         "`<cli> wake --pre-task --armed <carrier_id> --wake-at <wake_at>`"),
        ("registration verifies the process",
         "refuses a carrier whose process is not running"),
        ("start adopts the pre-task timer", "`wake.action` `adopted`"),
        ("reserve gated on the timer",
         "it is refused while the task's resume timer is not armed"),
        ("refusal carries the timer", "the refusal carries the timer as `wake`"),
        ("stop guard holds the turn", "the guard holds the turn"),
        ("patrol wakes cost nothing", "`action` `patrol`"),
        ("only work counts", "only that counts against the budget"),
        ("pre-task wake line",
         "pre-task timer: run python3 <cli> wake --pre-task --carrier <id>"),
        ("stop the carrier's background task",
         "stop the background task you started for the carrier its output names"),
        ("[3] release and park before the /workflow line",
         "Release the reservation (`<cli> reserve <task_id> --batch <k> --release`), park the task"),
        ("adopted carrier is the pre-task background task",
         "the background task you started under *Resume timer first* is the carrier"),
        ("interrupted review goes back in flight",
         "Once the reviewer runs again, record"),
        ("pre-task line names the task after take-over",
         "Its output names a `task_id` when `start` had taken that timer over"),
        ("patrol during the review checks the reviewer",
         "when the reviewer's completion or failure notice has arrived"),
        ("task timer after a pre-task listing",
         "a task without a timer gets its own"),
        ("resume once per wake on an active task",
         "`wake <task_id> --resume` on an active task counts like a wake: run it once per wake, not twice."),
        ("budget exhausted is told, not re-parked after a continue",
         "A continue they ask for then brings it back with no timer - the work goes on without one; do not park it again."),
    )
    RUNBOOK_ANCHORS = (
        ("armed verifies the process", "`verify_carrier`"),
        ("enforced bullet", "- **Enforced**:"),
        ("pre-task timer bullet", "- **Pre-task timer**:"),
        ("only work counts", "hands the main session work counts"),
        ("patrol vocabulary", "`action: patrol`"),
        ("reserve refused row",
         "`reserve` refused: the task has no resume timer armed"),
        ("carrier not running row", "`reason` `carrier_not_running`"),
        ("stop guard hold row",
         "The turn is held: work outstanding and no resume timer armed"),
        ("stop guard check", "**Timer**:"),
        ("stop guard summary carries no count",
         "All checks pass: the task is completed for you"),
        ("waiting_user row names the continue",
         "A continue the user asks for is `<cli> wake <task_id> --resume`"),
        ("trouble row parks an active task only",
         "when a task is already `active`, park it"),
        ("pre-task line answered as the task's wake",
         "it is answered as that task's wake"),
        ("wake rows say when to run the line",
         "Woken without a wake line: reply one line"),
        ("review_verify row records the dispatch again",
         "Once the reviewer runs again, record"),
        ("waiting_user row has no timer", "No timer is armed here"),
        ("wake-turn intro runs the line verbatim",
         "run it verbatim - it books the wake, answers `resume` or `patrol`"),
        ("review_pending row checks the reviewer",
         "A reviewer whose completion or failure notice has arrived is no longer in flight"),
        ("enforced bullet states the probe budget",
         "on a repository where the git observation is slow it judges by the ledger alone"),
        ("restart hold states the condition",
         "while a timer can still be planned; when the plan answers `none` the turn ends instead"),
        ("await_accept row names both cases",
         "Not yet resumed - woken without a wake line, or after a restart: `<cli> wake <task> --resume` once, then continue at [4]. The task timer's wake line: run it verbatim - it already counted; arm its `rearm` - and continue at [4]"),
        ("await_review row names both cases",
         "Not yet resumed - woken without a wake line, or after a restart: `<cli> wake <task> --resume` once, then continue at [5]. The task timer's wake line: run it verbatim - it already counted; arm its `rearm` - and continue at [5]"),
        ("review_verify row names both cases",
         "Not yet resumed - woken without a wake line, or after a restart: `<cli> wake <task> --resume` once. The task timer's wake line: run it verbatim - it already counted; arm its `rearm`. Either way:"),
        ("a finished task's timer line is refused",
         "its line is refused - the task is finished - so reply with one line"),
        ("pre-task listing gives a task its own timer",
         "a task without a timer gets its own (`<cli> wake <task>` gives it as `rearm`)"),
        ("a resumed task does not resume again",
         "a task that was already resumed - by a wake line, or by a continue - does not run `--resume` again: on an automatic-resume task a repeat counts a resume when the next action hands the main session work, or parks the task once the budget is spent."),
        ("restart paragraph resumes once",
         "run `wake <task_id> --resume` once (it is the continue the wake-turn row for its `next_action` names - do not run it again)"),
        ("budget bullet says what a continue counts",
         "A continue that brings a task back from `waiting_user` never counts; `<cli> wake <task_id> --resume` on an active task counts like a wake, so run it once per wake."),
    )

    def test_skill_md_has_continuity_anchors(self):
        text = _read("skills/conductor/SKILL.md")
        for semantic, anchor in self.SKILL_ANCHORS:
            with self.subTest(semantic=semantic):
                self.assertIn(
                    anchor, text,
                    "SKILL.md 缺续跑计时器锚 %r(语义 %s)" % (anchor, semantic))

    def test_runbook_has_continuity_anchors(self):
        text = _read("skills/conductor/references/runbook.md")
        for semantic, anchor in self.RUNBOOK_ANCHORS:
            with self.subTest(semantic=semantic):
                self.assertIn(
                    anchor, text,
                    "runbook.md 缺续跑计时器锚 %r(语义 %s)" % (anchor, semantic))

    def test_runbook_tables_are_well_formed(self):
        # 每张表:首行是表头,其余每行的未转义竖线数(行内的 `\|` 是转义的
        # 交替竖线,不计)必须与表头一致,多出的格会被渲染器丢弃
        text = _read("skills/conductor/references/runbook.md")
        lines = text.splitlines()
        pipe_re = re.compile(r"(?<!\\)\|")
        in_table = False
        header_pipes = 0
        tables = 0
        for lineno, line in enumerate(lines, 1):
            if not line.startswith("|"):
                in_table = False
                continue
            pipes = len(pipe_re.findall(line))
            if not in_table:
                in_table = True
                header_pipes = pipes
                tables += 1
            elif pipes != header_pipes:
                self.fail(
                    "runbook.md 第 %d 行未转义竖线数 %d 与表头 %d 不一致: %r"
                    % (lineno, pipes, header_pipes, line))
        self.assertGreaterEqual(
            tables, 1, "runbook.md 未找到任何表格")


if __name__ == "__main__":
    unittest.main()
