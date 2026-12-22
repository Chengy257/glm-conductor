#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""runtime.roles 测试：requested vs effective 的角色观察与冲突说明。

覆盖：
  - 四种来源：宿主覆盖 / 工作区级 agent 文件 / 插件 frontmatter /
    都没有；
  - 工作区级文件有 model、没有 model 两种；与宿主覆盖同时存在 →
    effective 按工作区级文件、来源 workspace_agent，说明清单注明并存；
  - 钉了模型没有理由档（frontmatter 或宿主覆盖）→ 说明；
  - 配置请求与生效不一致 → 冲突说明；effective 为 unknown → 无法观察
    说明；worker 永不冲突；
  - --model → 来源 task；
  - 宿主状态文件缺失 / 损坏、工作区级目录不存在 / 不可读 → 按「没有」
    处理（不猜测）；
  - frontmatter 形状容忍（L8）：UTF-8 BOM 与纯 utf-8 同解析、前导
    空行跳过、第一个非空行不是围栏 → {}、行内注释剥掉（引号内外）；
    插件自带 agents/*.md 的 model / thoughtLevel 与手写期望一致；
    模块 docstring 的观察链与代码同序（工作区级先于宿主，并存未证实）。

夹具全部落临时目录（宿主状态文件路径与工作区级目录显式传参，绝不读
真实宿主状态、绝不写 ~/.zcode）；仅 Python 3.7 标准库。

运行：
    cd <repo_root> && PYTHONUTF8=1 python3 -m unittest tests.test_roles -v
"""

import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]
                       / "plugins" / "glm-conductor"))
from runtime import roles, state  # noqa: E402

# 夹具模型 id（假账户段，绝不指向真实账户）
FLASH = "account:team-a/GLM-5.3-Flash"
EXTERNAL = "account:team-x/model-x"

AGENT_MD = "---\nname: %s\ndescription: fixture agent\n%s%s---\n\nbody\n"


def host_state(entries):
    """构造宿主状态文件内容（pluginAgentModelSelectionOverrides）。"""
    return json.dumps({
        "pluginAgentModelSelectionOverrides": entries,
    }, ensure_ascii=False)


class RolesCase(unittest.TestCase):
    """临时目录夹具：宿主状态文件、工作区级 agent 目录、插件 agents 目录。"""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.home = Path(self._tmp.name)
        self.host_state_path = self.home / "agents-state.json"
        self.workspace_dir = self.home / "ws-agents"
        self.agents_dir = self.home / "plugin-agents"

    # —— 夹具助手 ——

    def write_host_state(self, entries):
        self.host_state_path.write_text(host_state(entries),
                                        encoding="utf-8")

    def write_agent_file(self, directory, agent, model_line="",
                         thought_line=""):
        directory.mkdir(parents=True, exist_ok=True)
        path = directory / ("%s.md" % agent)
        path.write_text(AGENT_MD % (agent, model_line, thought_line),
                        encoding="utf-8")
        return path

    def config_result(self, scout=None, reviewer=None, scout_source="user"):
        """构造 load_config_with_sources 形状的假配置结果。"""
        config = {
            "worker_model": FLASH,
            "scout_model": scout,
            "reviewer_model": reviewer,
        }
        sources = {
            "worker_model": "default",
            "scout_model": scout_source if scout is not None else "default",
            "reviewer_model": ("project" if reviewer is not None
                               else "default"),
        }
        return {"config": config, "sources": sources}

    def resolve(self, config_result=None, worker_override=None,
                workspace=True):
        return roles.resolve_roles(
            config_result or self.config_result(), worker_override,
            agents_dir=str(self.agents_dir),
            host_state_path=str(self.host_state_path),
            workspace_agents_dir=str(self.workspace_dir)
            if workspace else None)

    def conflicts(self, block, workspace=True):
        return roles.role_conflicts(
            block, agents_dir=str(self.agents_dir),
            host_state_path=str(self.host_state_path),
            workspace_agents_dir=str(self.workspace_dir)
            if workspace else None)


class TestResolveRoles(RolesCase):

    def test_role_source_values_is_state_vocabulary_same_object(self):
        # 词汇表唯一出处是 runtime.state.ROLE_MODEL_SOURCES：同对象
        # 断言防止两处字面量再漂移
        self.assertIs(roles.ROLE_SOURCE_VALUES, state.ROLE_MODEL_SOURCES)

    def test_shape_exactly_five_keys_and_vocabularies(self):
        block = self.resolve()
        self.assertEqual(sorted(block.keys()),
                         ["effective", "reviewer_model", "scout_model",
                          "sources", "worker_model"])
        self.assertEqual(sorted(block["effective"].keys()),
                         ["reviewer", "scout", "worker"])
        self.assertEqual(sorted(block["sources"].keys()),
                         ["reviewer", "scout", "worker"])
        for slot in ("worker", "scout", "reviewer"):
            self.assertIn(block["sources"][slot], roles.ROLE_SOURCE_VALUES)

    def test_worker_override_gives_task_source(self):
        block = self.resolve(worker_override=EXTERNAL)
        self.assertEqual(block["worker_model"], EXTERNAL)
        self.assertEqual(block["effective"]["worker"], EXTERNAL)
        self.assertEqual(block["sources"]["worker"], "task")

    def test_worker_without_override_takes_config_source(self):
        block = self.resolve()
        self.assertEqual(block["worker_model"], FLASH)
        self.assertEqual(block["sources"]["worker"], "default")

    def test_host_override_wins_when_no_workspace_file(self):
        # 宿主覆盖：键 plugin:glm-conductor@glm-conductor:<agent>，
        # providerId/modelId 组成 "<provider>/<model>"
        self.write_host_state({
            "plugin:glm-conductor@glm-conductor:conductor-scout": {
                "providerId": "account:prov-1", "modelId": "model-1",
                "options": {"reasoningLevel": "max"},
            },
        })
        block = self.resolve()
        self.assertEqual(block["effective"]["scout"],
                         "account:prov-1/model-1")
        self.assertEqual(block["sources"]["scout"], "host")
        self.assertEqual(block["effective"]["reviewer"], "unknown")
        self.assertEqual(block["sources"]["reviewer"], "default")

    def test_workspace_file_with_model_beats_host_and_plugin(self):
        # 工作区级文件存在 → effective 按它（即使宿主也有覆盖），来源
        # workspace_agent；P6 实测：它取代裸名，宿主优先级未证实
        self.write_host_state({
            "plugin:glm-conductor@glm-conductor:conductor-scout": {
                "providerId": "account:prov-1", "modelId": "model-1",
                "options": {"reasoningLevel": "max"},
            },
        })
        self.write_agent_file(
            self.workspace_dir, "conductor-scout",
            'model: "account:team-w/model-w"\n', "thoughtLevel: high\n")
        self.write_agent_file(
            self.agents_dir, "conductor-scout",
            'model: "%s"\n' % FLASH, "thoughtLevel: high\n")
        block = self.resolve()
        self.assertEqual(block["effective"]["scout"],
                         "account:team-w/model-w")
        self.assertEqual(block["sources"]["scout"], "workspace_agent")
        notes = self.conflicts(block)
        joined = "\n".join(notes)
        self.assertIn("priority between them is unproven", joined)
        self.assertIn("only applies to sessions started after", joined)

    def test_workspace_file_without_model_is_unknown(self):
        # 工作区级文件存在但无 model → effective unknown（跟随会话模型
        # 观察不到），来源仍是 workspace_agent（在生效的定义是它）
        self.write_agent_file(self.workspace_dir, "glm-reviewer")
        block = self.resolve()
        self.assertEqual(block["effective"]["reviewer"], "unknown")
        self.assertEqual(block["sources"]["reviewer"], "workspace_agent")

    def test_plugin_frontmatter_model_used_when_no_host_no_workspace(self):
        self.write_agent_file(
            self.agents_dir, "glm-reviewer",
            'model: "%s"\n' % EXTERNAL, "thoughtLevel: max\n")
        block = self.resolve()
        self.assertEqual(block["effective"]["reviewer"], EXTERNAL)
        self.assertEqual(block["sources"]["reviewer"], "frontmatter")

    def test_no_source_at_all_is_unknown_default(self):
        block = self.resolve()
        self.assertEqual(block["effective"]["scout"], "unknown")
        self.assertEqual(block["effective"]["reviewer"], "unknown")
        self.assertEqual(block["sources"]["scout"], "default")
        self.assertEqual(block["sources"]["reviewer"], "default")

    def test_requested_but_unobserved_takes_config_source(self):
        # 配置键有请求而三处都没有 → 来源记配置键的来源
        block = self.resolve(self.config_result(scout=EXTERNAL))
        self.assertEqual(block["scout_model"], EXTERNAL)
        self.assertEqual(block["effective"]["scout"], "unknown")
        self.assertEqual(block["sources"]["scout"], "user")

    def test_missing_or_corrupt_host_state_treated_as_absent(self):
        # 文件缺失 / JSON 损坏 / 形状异常 → 按「没有」处理
        for content in (None, "not json {", json.dumps({"bad": 1}),
                        json.dumps({"pluginAgentModelSelectionOverrides":
                                    {"k": "not-a-dict"}})):
            if content is not None:
                self.host_state_path.write_text(content, encoding="utf-8")
            block = self.resolve()
            self.assertEqual(block["effective"]["scout"], "unknown")
            self.assertEqual(block["sources"]["scout"], "default")
        # 不存在的路径同样按「没有」
        block = roles.resolve_roles(
            self.config_result(), None,
            agents_dir=str(self.agents_dir),
            host_state_path=str(self.home / "no-such.json"),
            workspace_agents_dir=None)
        self.assertEqual(block["effective"]["scout"], "unknown")

    def test_missing_workspace_dir_treated_as_absent(self):
        # 目录不存在 / 路径参数 None → 按「没有」处理
        for ws_dir in (str(self.home / "no-such-dir"), None):
            block = roles.resolve_roles(
                self.config_result(), None,
                agents_dir=str(self.agents_dir),
                host_state_path=str(self.host_state_path),
                workspace_agents_dir=ws_dir)
            self.assertEqual(block["effective"]["scout"], "unknown")
            self.assertEqual(block["sources"]["scout"], "default")

    def test_unreadable_workspace_file_treated_as_absent(self):
        # 工作区级文件不可读（目录路径指向一个文件）→ 按「没有」处理
        blocker = self.home / "not-a-dir"
        blocker.write_text("x", encoding="utf-8")
        block = roles.resolve_roles(
            self.config_result(), None,
            agents_dir=str(self.agents_dir),
            host_state_path=str(self.host_state_path),
            workspace_agents_dir=str(blocker))
        self.assertEqual(block["effective"]["scout"], "unknown")


class TestFrontmatterParsing(RolesCase):
    """L8：人手写的 frontmatter 形状（BOM / 前导空行 / 行内注释）仍解析。"""

    def test_workspace_agent_file_with_utf8_bom_parses_like_plain_utf8(self):
        # utf-8-sig 写入（带 BOM）的文件与纯 utf-8 同解析；resolve_roles
        # 仍把它记为 workspace_agent 来源
        content = AGENT_MD % ("conductor-scout",
                              'model: "account:team-w/model-w"\n',
                              "thoughtLevel: high\n")
        self.workspace_dir.mkdir(parents=True, exist_ok=True)
        bom_path = self.workspace_dir / "conductor-scout.md"
        bom_path.write_text(content, encoding="utf-8-sig")
        plain_path = self.home / "conductor-scout-plain.md"
        plain_path.write_text(content, encoding="utf-8")
        self.assertEqual(roles._parse_frontmatter(bom_path),
                         roles._parse_frontmatter(plain_path))
        block = self.resolve()
        self.assertEqual(block["effective"]["scout"], "account:team-w/model-w")
        self.assertEqual(block["sources"]["scout"], "workspace_agent")

    def test_leading_blank_lines_before_fence_are_skipped(self):
        # 围栏取第一个非空行（不是第 0 行）：开头两个空行不再隐藏块
        path = self.home / "blank-lead.md"
        path.write_text("\n\n---\nname: x\nmodel: a/b\n---\n", encoding="utf-8")
        self.assertEqual(roles._parse_frontmatter(path),
                         {"name": "x", "model": "a/b"})
        # 不可读文件 → None（按「没有」处理）
        self.assertIsNone(roles._parse_frontmatter(self.home / "no-such.md"))

    def test_first_non_blank_line_not_a_fence_yields_empty_dict(self):
        # 第一个非空行是正文 → {}（第三行的 --- 不救场）
        path = self.home / "no-block.md"
        path.write_text("\ntext line\n---\nmodel: a/b\n---\n", encoding="utf-8")
        self.assertEqual(roles._parse_frontmatter(path), {})

    def test_value_drops_inline_comment_and_paired_quotes(self):
        # 行内注释剥掉（引号内外都截）；a#b 的 # 前无空白 → 整体保留
        cases = [
            ("model: a/b$max  # fast", "model", "a/b$max"),
            ('model: "a/b$max" # fast', "model", "a/b$max"),
            ("model: 'a/b$max'", "model", "a/b$max"),
            ("model: a/b$max", "model", "a/b$max"),
            ("thoughtLevel: low # note", "thoughtLevel", "low"),
            ("model: a#b", "model", "a#b"),
        ]
        for line, key, expected in cases:
            path = self.home / "value-shape.md"
            path.write_text("---\n%s\n---\n" % line, encoding="utf-8")
            self.assertEqual(roles._parse_frontmatter(path), {key: expected},
                             msg=line)

    def test_plugin_agent_files_parse_to_hand_written_expectation(self):
        # 插件自带 agents/*.md 的 model / thoughtLevel 与手写期望一致
        # （L8 的改动不得改变它们的解析结果）
        agents_dir = (Path(roles.__file__).resolve().parents[1] / "agents")
        scout = roles._parse_frontmatter(
            agents_dir / "conductor-scout.md")
        self.assertEqual(
            scout.get("model"),
            "account:bigmodel-individual-coding-plan/GLM-5.3-Flash")
        self.assertEqual(scout.get("thoughtLevel"), "high")
        reviewer = roles._parse_frontmatter(agents_dir / "glm-reviewer.md")
        self.assertIsNone(reviewer.get("model"))
        self.assertEqual(reviewer.get("thoughtLevel"), "max")

    def test_module_docstring_orders_workspace_before_host(self):
        # L8：模块 docstring 的观察链与代码同序——工作区级文件先于宿主
        # 覆盖，并存时谁生效标注未证实（对 roles.__doc__ 断言，防止
        # 注释漂移回去）
        doc = roles.__doc__.replace("\n", "").replace(" ", "")
        start = doc.index("依次看三处")
        self.assertLess(doc.index("工作区级", start),
                        doc.index("宿主", start))
        self.assertIn("并存时谁生效未证实", doc)


class TestRoleConflicts(RolesCase):

    def block_for(self, **overrides):
        base = {
            "worker_model": FLASH,
            "scout_model": None,
            "reviewer_model": None,
            "effective": {"worker": FLASH, "scout": "unknown",
                          "reviewer": "unknown"},
            "sources": {"worker": "task", "scout": "default",
                        "reviewer": "default"},
        }
        base.update(overrides)
        return base

    def test_worker_never_conflicts(self):
        # worker 生效与请求不一致永不产生说明（它由主会话显式传递）；
        # scout 请求与生效一致也不产生说明
        notes = self.conflicts(self.block_for(
            scout_model=EXTERNAL,
            effective={"worker": EXTERNAL, "scout": EXTERNAL,
                       "reviewer": "unknown"},
            sources={"worker": "task", "scout": "frontmatter",
                     "reviewer": "default"}))
        self.assertEqual(notes, [])

    def test_mismatch_conflict_names_requested_effective_source(self):
        notes = self.conflicts(self.block_for(
            scout_model=EXTERNAL,
            effective={"worker": FLASH, "scout": FLASH,
                       "reviewer": "unknown"},
            sources={"worker": "task", "scout": "frontmatter",
                     "reviewer": "default"}))
        self.assertEqual(len(notes), 1)
        self.assertIn("role scout: requested model %s" % EXTERNAL, notes[0])
        self.assertIn("effective model is %s" % FLASH, notes[0])
        self.assertIn("(source frontmatter)", notes[0])

    def test_level_suffix_ignored_in_comparison(self):
        # 比较 provider/model 基础 id，忽略 $<档> 后缀
        notes = self.conflicts(self.block_for(
            scout_model="%s$high" % EXTERNAL,
            effective={"worker": FLASH, "scout": EXTERNAL,
                       "reviewer": "unknown"}))
        self.assertEqual(notes, [])

    def test_unobservable_note_when_effective_unknown(self):
        notes = self.conflicts(self.block_for(
            reviewer_model=EXTERNAL))
        self.assertEqual(len(notes), 1)
        self.assertIn("role reviewer: requested model %s" % EXTERNAL,
                      notes[0])
        self.assertIn("cannot be observed", notes[0])

    def test_no_request_no_requested_notes(self):
        self.assertEqual(self.conflicts(self.block_for()), [])

    def test_frontmatter_model_without_thought_level_noted(self):
        # frontmatter 钉了 model 而无 thoughtLevel、模型 id 无 $ →
        # 缺理由档说明（会让派发直接失败）
        self.write_agent_file(
            self.agents_dir, "conductor-scout",
            'model: "%s"\n' % FLASH, "")
        notes = self.conflicts(self.block_for(
            effective={"worker": FLASH, "scout": FLASH,
                       "reviewer": "unknown"},
            sources={"worker": "task", "scout": "frontmatter",
                     "reviewer": "default"}))
        joined = "\n".join(notes)
        self.assertIn("role scout: the effective definition pins model",
                      joined)
        self.assertIn("No reasoning level selected", joined)

    def test_frontmatter_with_thought_level_not_noted(self):
        self.write_agent_file(
            self.agents_dir, "conductor-scout",
            'model: "%s"\n' % FLASH, "thoughtLevel: high\n")
        notes = self.conflicts(self.block_for(
            effective={"worker": FLASH, "scout": FLASH,
                       "reviewer": "unknown"},
            sources={"worker": "task", "scout": "frontmatter",
                     "reviewer": "default"}))
        self.assertEqual(notes, [])

    def test_model_id_dollar_level_not_noted(self):
        # 模型 id 自带 $<档> → 视为有理由档
        self.write_agent_file(
            self.agents_dir, "conductor-scout",
            'model: "%s$high"\n' % FLASH, "")
        notes = self.conflicts(self.block_for(
            effective={"worker": FLASH, "scout": "%s$high" % FLASH,
                       "reviewer": "unknown"},
            sources={"worker": "task", "scout": "frontmatter",
                     "reviewer": "default"}))
        self.assertEqual(notes, [])

    def test_host_override_without_reasoning_level_noted(self):
        # 宿主覆盖缺 options.reasoningLevel → 缺理由档说明
        self.write_host_state({
            "plugin:glm-conductor@glm-conductor:conductor-scout": {
                "providerId": "account:prov-1", "modelId": "model-1",
            },
        })
        notes = self.conflicts(self.block_for(
            effective={"worker": FLASH, "scout": "account:prov-1/model-1",
                       "reviewer": "unknown"},
            sources={"worker": "task", "scout": "host",
                     "reviewer": "default"}))
        joined = "\n".join(notes)
        self.assertIn("role scout: the effective definition pins model",
                      joined)
        self.assertIn("account:prov-1/model-1", joined)

    def test_host_override_with_reasoning_level_not_noted(self):
        self.write_host_state({
            "plugin:glm-conductor@glm-conductor:conductor-scout": {
                "providerId": "account:prov-1", "modelId": "model-1",
                "options": {"reasoningLevel": "max"},
            },
        })
        notes = self.conflicts(self.block_for(
            effective={"worker": FLASH, "scout": "account:prov-1/model-1",
                       "reviewer": "unknown"},
            sources={"worker": "task", "scout": "host",
                     "reviewer": "default"}))
        self.assertEqual(notes, [])

    def test_workspace_source_gets_session_note_and_overlap_note(self):
        # workspace_agent 来源：会话生效说明恒有；宿主同时有覆盖 →
        # 并存说明
        self.write_agent_file(
            self.workspace_dir, "conductor-scout",
            'model: "%s"\n' % FLASH, "thoughtLevel: high\n")
        block = self.block_for(
            effective={"worker": FLASH, "scout": FLASH,
                       "reviewer": "unknown"},
            sources={"worker": "task", "scout": "workspace_agent",
                     "reviewer": "default"})
        notes = self.conflicts(block)
        joined = "\n".join(notes)
        self.assertIn("only applies to sessions started after", joined)
        self.assertNotIn("priority between them is unproven", joined)
        self.write_host_state({
            "plugin:glm-conductor@glm-conductor:conductor-scout": {
                "providerId": "account:prov-1", "modelId": "model-1",
                "options": {"reasoningLevel": "max"},
            },
        })
        notes = self.conflicts(block)
        joined = "\n".join(notes)
        self.assertIn("priority between them is unproven", joined)

    def test_non_dict_roles_gives_empty_list(self):
        self.assertEqual(self.conflicts(None), [])
        self.assertEqual(self.conflicts("nope"), [])

    def test_role_conflicts_default_paths_env_resolution(self):
        # 缺省路径走环境变量（ZCODE_AGENTS_STATE / ZCODE_WORKSPACE_AGENTS）
        self.write_agent_file(
            self.workspace_dir, "glm-reviewer")
        block = self.block_for(
            sources={"worker": "task", "scout": "default",
                     "reviewer": "workspace_agent"})
        env_patch = mock.patch.dict(os.environ, {
            roles.HOST_STATE_ENV: str(self.host_state_path),
            roles.WORKSPACE_AGENTS_ENV: str(self.workspace_dir),
        })
        env_patch.start()
        self.addCleanup(env_patch.stop)
        notes = roles.role_conflicts(block)
        self.assertIn(
            "role reviewer: the workspace-level agent file only applies",
            "\n".join(notes))


if __name__ == "__main__":
    unittest.main()
