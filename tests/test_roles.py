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
    处理（不猜测）。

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
