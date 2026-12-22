#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""runtime.handoff 测试：任务级 handoff 的构建与渲染（Spec / Git /
Decisions and authorizations / Models 小节）。

覆盖：
  - Markdown 含全部小节（含四个新小节）；
  - --out / 默认 / --json 三种输出形态一致（同一 data，信息相同）；
  - 放进用户目录的假凭证内容绝不出现在任何形态的输出里；
  - commits 与 spec 的呈现（基线 → HEAD 的提交清单、规格路径与对象号、
    没有规格时 none）；
  - Decisions and authorizations 逐键只写判定层（user / project /
    task / default，缺失写 unknown），不重复策略值；
  - build_handoff 的 role_paths keyword：缺省与 role_paths={} 同一
    调用（agents_dir 钉 PLUGIN_AGENTS_DIR，其余路径走 role_conflicts
    的缺省解析），workspace_agents_dir / agents_dir 任一传入（含三键
    整 dict）后 role_conflicts 按传入路径重观察，缺理由档说明只在
    传入对应路径时出现，含 agents_dir 的 dict 不再 TypeError；
  - CLI_USAGE 常量点名三种既有形态（reserve --rejected、
    wake --pre-task、config trust）；messages.py 的重复小节注释与
    handoff.py 的错字（兝）不存在。

夹具用 tests/support_v32.py 的共享装置；GLM_CONDUCTOR_HOME 注入临时
目录，宿主状态文件路径注入不存在的临时路径（角色观察不读真实宿主）；
仅 Python 3.7 标准库。

运行：
    cd <repo_root> && PYTHONUTF8=1 python3 -m unittest tests.test_handoff -v
"""

import io
import json
import os
import shutil
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]
                       / "plugins" / "glm-conductor"))
from tests import support_v32 as support  # noqa: E402
from runtime import cli, config, handoff, messages, state  # noqa: E402

# 固定时钟（唤醒规划与真实时钟解耦；同 tests/test_cli 的形态）
FIXED_NOW = datetime(2026, 9, 1, 10, 0, 0, tzinfo=timezone.utc)


class HandoffCase(support.GitRepoCase):
    """GitRepoCase + env 驱动的用户配置隔离 + cwd 钉扎 + 固定窗口。"""

    def setUp(self):
        support.GitRepoCase.setUp(self)
        home = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, home, True)
        self.home = home
        env_patch = mock.patch.dict(os.environ, {
            config.ENV_HOME: home,
            cli.AGENTS_STATE_ENV: os.path.join(home, "agents-state.json"),
        })
        env_patch.start()
        self.addCleanup(env_patch.stop)
        original_cwd = os.getcwd()
        self.addCleanup(os.chdir, original_cwd)
        os.chdir(self.repo)
        window = mock.patch("runtime.quota.resolver.resolve_window",
                            return_value={"status": "AVAILABLE",
                                          "remaining_percent": 90.0,
                                          "reset_at": "2026-09-01T11:00:00Z",
                                          "source": "provider"})
        window.start()
        self.addCleanup(window.stop)
        clock = mock.patch.object(cli, "_utc_now", return_value=FIXED_NOW)
        clock.start()
        self.addCleanup(clock.stop)

    def run_cli(self, *args):
        """进程内调用 cli.main 并捕获 stdout → (code, payload dict)。"""
        buf = io.StringIO()
        with redirect_stdout(buf):
            code = cli.main(list(args))
        return code, json.loads(buf.getvalue())

    def write_text(self, rel, content):
        path = Path(self.repo) / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
        return rel


class TestHandoffTask(HandoffCase):

    EXPECTED_SECTIONS = [
        "# Conductor handoff: t-1",
        "## Goal",
        "## Repository",
        "## Spec",
        "## Git",
        "## Policy",
        "## Decisions and authorizations",
        "## Roles",
        "## Models",
        "## Blocks",
        "## Batches",
        "## Validation",
        "## Review",
        "## Cancel",
        "## Resume",
        "## Next action",
        "## Uncommitted evidence",
    ]

    def start_task(self, task_id="t-1", extra=()):
        blocks = self.write_text(
            "src/a/blocks.json",
            json.dumps({"nodes": [
                {"id": "impl-a", "objective": "Implement A",
                 "depends_on": [], "ownership": ["src/a/**"]},
            ]}))
        code, p = self.run_cli(
            "start", task_id, "handoff goal", "--blocks", blocks,
            "--no-resume", *extra, "--repo", self.repo)
        self.assertEqual(code, 0, p)
        return blocks

    def test_markdown_contains_all_sections(self):
        self.start_task()
        code, p = self.run_cli("handoff", "t-1", "--repo", self.repo)
        self.assertEqual(code, 0, p)
        md = p["markdown"]
        headings = [line for line in md.split("\n")
                    if line.startswith("#")]
        self.assertEqual(headings, self.EXPECTED_SECTIONS)
        # Decisions and authorizations：十四键逐键一行 `- <key>: <判定层>`
        # （判定层详细断言归专用测试）；(default) 的来源括号仍在——来自
        # Models 小节的来源后缀（reviewer 请求与来源缺省均为 default）
        for key in state.POLICY_KEYS:
            self.assertIn("- %s: " % key, md)
        self.assertIn("(default)", md)
        # Models：逐角色 requested -> effective (来源)；未钉模型呈现为
        # 「继承会话模型」（handoff 对象形态 / JSON 仍是 "unknown"）
        self.assertIn("- worker: requested ", md)
        self.assertIn("- scout: requested default -> effective", md)
        self.assertIn(
            "- reviewer: requested default -> effective inherits"
            " the session model (not pinned)", md)
        # Git 小节：基线 -> HEAD 计数行（新任务无提交）
        self.assertIn("- baseline -> current HEAD: 0 commit(s)", md)
        # Spec 小节：没给规格 → path / blob 均为 none，且带迁移说明
        self.assertIn("- path: none", md)
        self.assertIn("- blob: none", md)
        self.assertIn("must be migrated separately", md)
        # 免责句仍在
        self.assertIn("does not back up any files", md)

    def test_roles_effective_lines_use_session_model_text(self):
        # Roles 小节与 Models 小节同一口径：未钉模型的角色（reviewer
        # 缺省无 frontmatter 模型）effective 行写「继承会话模型、未
        # 钉」；全文没有把 unknown 当模型值的行（source 行的 unknown
        # 是来源缺失，不算；worker / scout 的生效定义已被钉）
        self.start_task("t-roles")
        code, p = self.run_cli("handoff", "t-roles", "--repo", self.repo)
        self.assertEqual(code, 0, p)
        md = p["markdown"]
        roles_section = md.split("## Roles", 1)[1].split(
            "## Models", 1)[0]
        self.assertIn("- effective reviewer: inherits the session model"
                      " (not pinned)", roles_section)
        # 已钉模型的角色 effective 行仍是模型原文（worker 缺省已钉、
        # scout 由插件 agent frontmatter 钉住）
        self.assertIn("- effective worker: ", roles_section)
        self.assertIn("- effective scout: ", roles_section)
        self.assertNotIn("- effective worker: unknown", roles_section)
        self.assertNotIn("- effective scout: unknown", roles_section)
        self.assertNotIn("- effective reviewer: unknown", md)

    def test_spec_and_commits_rendered(self):
        self.start_task("t-2", extra=(
            "--spec", self.write_text("docs/spec.md", "goal spec\n")))
        # 提交一个后续 commit（基线 = start 时的 HEAD）→ Git 小节列出
        (Path(self.repo) / "src" / "a" / "later.txt").write_text(
            "later", encoding="utf-8")
        support.run_git(self.repo, "add", ".")
        support.run_git(self.repo, "commit", "-m", "follow-up commit")
        code, p = self.run_cli("handoff", "t-2", "--repo", self.repo)
        self.assertEqual(code, 0, p)
        md = p["markdown"]
        self.assertIn("- path: docs/spec.md", md)
        expected_blob = support.run_git(
            self.repo, "hash-object", "docs/spec.md").strip()
        self.assertIn("- blob: %s" % expected_blob, md)
        self.assertIn("- baseline -> current HEAD: 1 commit(s)", md)
        self.assertIn(" follow-up commit", md)
        # JSON 形态同信息
        code, p = self.run_cli("handoff", "t-2", "--json",
                               "--repo", self.repo)
        self.assertEqual(code, 0)
        obj = p["handoff"]
        self.assertEqual(obj["spec"],
                         {"path": "docs/spec.md", "blob": expected_blob})
        self.assertEqual(len(obj["commits"]), 1)
        self.assertEqual(obj["commits"][0]["subject"], "follow-up commit")

    def test_out_and_default_and_json_forms_agree(self):
        self.start_task("t-3")
        code, p = self.run_cli("handoff", "t-3", "--repo", self.repo)
        self.assertEqual(code, 0, p)
        default_md = p["markdown"]
        # --out 写到仓库外（进仓库会成为未跟踪文件，改变两次观测的计数）
        out_path = Path(self.home) / "handoff-file.md"
        code, p2 = self.run_cli("handoff", "t-3", "--out", str(out_path),
                                "--repo", self.repo)
        self.assertEqual(code, 0, p2)
        written = out_path.read_text(encoding="utf-8")
        self.assertEqual(written, default_md + "\n")
        code, p3 = self.run_cli("handoff", "t-3", "--json",
                                "--repo", self.repo)
        self.assertEqual(code, 0, p3)
        # Markdown 从 JSON 对象渲染而来 → 同一 data；抽查关键字段一致
        obj = p3["handoff"]
        self.assertEqual(obj["task_id"], "t-3")
        self.assertEqual(obj["goal"], "handoff goal")
        rendered = handoff.render_handoff_markdown(obj)
        self.assertEqual(rendered, default_md)

    def test_no_credentials_in_any_form(self):
        self.start_task("t-4")
        secret = "super-secret-token-never-leak-xyz"
        with open(os.path.join(self.home, "credentials.json"), "w",
                  encoding="utf-8") as handle:
            json.dump({"api_key": secret}, handle)
        code, p = self.run_cli("handoff", "t-4", "--repo", self.repo)
        self.assertEqual(code, 0)
        self.assertNotIn(secret, p["markdown"])
        code, p = self.run_cli("handoff", "t-4", "--json",
                               "--repo", self.repo)
        self.assertEqual(code, 0)
        self.assertNotIn(secret, json.dumps(p["handoff"]))
        out_path = Path(self.repo) / "leak-check.md"
        code, p = self.run_cli("handoff", "t-4", "--out", str(out_path),
                               "--repo", self.repo)
        self.assertEqual(code, 0)
        self.assertNotIn(secret, out_path.read_text(encoding="utf-8"))

    def test_build_handoff_object_shape(self):
        # 领域面：build_handoff 返回的对象恰含全部小节信息键
        self.start_task("t-5")
        from runtime import delivery
        st = state.load_state(self.repo, "t-5")
        repository = st["repository"]
        observed = delivery.observe(repository["root"],
                                    base_head=repository["start_head"])
        data = handoff.build_handoff(st, observed, None, [])
        for key in ("task_id", "goal", "repository", "policy", "roles",
                    "blocks", "batches", "validation", "review", "cancel",
                    "resume", "next_action", "uncommitted_evidence",
                    "spec", "commits", "conflicts"):
            self.assertIn(key, data)
        self.assertIsNone(data["spec"])
        self.assertEqual(data["commits"], [])
        self.assertIsInstance(data["conflicts"], list)

    def test_decisions_section_lists_deciding_layer_only(self):
        # Decisions and authorizations 小节：恰一个 ## Policy 与恰一个
        # ## Decisions and authorizations；第二标题之后逐键一行
        # `- <key>: <判定层>`——只写策略的判定层（default / user /
        # project / task，缺失写 unknown），不再重复策略值
        self.start_task("t-decisions")
        code, p = self.run_cli("handoff", "t-decisions", "--repo", self.repo)
        self.assertEqual(code, 0, p)
        md = p["markdown"]
        self.assertEqual(md.count("## Policy"), 1)
        self.assertEqual(md.count("## Decisions and authorizations"), 1)
        section = md.split("## Decisions and authorizations\n", 1)[1]
        section = section.split("\n## ", 1)[0]
        body = [line for line in section.split("\n") if line]
        policy = state.load_state(self.repo, "t-decisions")["policy"]
        self.assertEqual(len(body), len(state.POLICY_KEYS))
        for key, line in zip(state.POLICY_KEYS, body):
            self.assertEqual(line, "- %s: %s" % (
                key, policy["sources"].get(key) or "unknown"))
            self.assertIn(line.split(": ", 1)[1],
                          ("default", "user", "project", "task", "unknown"))
        # 没有一行重复策略值（值只在 ## Policy 小节出现一次）
        for key in state.POLICY_KEYS:
            self.assertNotIn(str(policy.get(key)), section)

    def test_build_handoff_conflicts_follow_role_paths(self):
        # role_paths 缺省（None 与 {}）：conflicts 与今天完全同一调用
        # （agents_dir=PLUGIN_AGENTS_DIR，其余路径走 role_conflicts 的
        # 缺省解析）；给出 workspace_agents_dir 后按传入路径重观察：
        # 工作区级 agent 文件钉了模型却无理由档 → 缺理由档说明只进入
        # 传入路径时的 conflicts
        ws_dir = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, ws_dir, True)
        (Path(ws_dir) / "glm-reviewer.md").write_text(
            "---\nmodel: acme/reviewer-x\n---\nreviewer body\n",
            encoding="utf-8")
        # 先把环境变量钉成空串（role_conflicts 的缺省解析读 env，
        # 空串即「无」——start 侧仍回落 <repo>/.zcode/agents，与未设
        # 等价），测试期间不受机器环境里可能存在的同名变量影响
        env_off = mock.patch.dict(os.environ,
                                  {cli.WORKSPACE_AGENTS_ENV: ""})
        env_off.start()
        self.addCleanup(env_off.stop)
        with mock.patch.dict(os.environ,
                             {cli.WORKSPACE_AGENTS_ENV: ws_dir}):
            self.start_task("t-rolepaths")
        st = state.load_state(self.repo, "t-rolepaths")
        self.assertEqual(st["roles"]["sources"]["reviewer"],
                         "workspace_agent")
        from runtime import delivery, roles
        repository = st["repository"]
        observed = delivery.observe(repository["root"],
                                    base_head=repository["start_head"])
        base = handoff.build_handoff(st, observed, None, [])
        empty = handoff.build_handoff(st, observed, None, [], role_paths={})
        direct = roles.role_conflicts(st["roles"],
                                      agents_dir=handoff.PLUGIN_AGENTS_DIR)
        self.assertEqual(base["conflicts"], direct)
        self.assertEqual(empty["conflicts"], direct)
        self.assertFalse(any("without a reasoning level" in note
                             for note in base["conflicts"]))
        with_paths = handoff.build_handoff(
            st, observed, None, [],
            role_paths={"workspace_agents_dir": ws_dir})
        notes = [note for note in with_paths["conflicts"]
                 if "without a reasoning level" in note]
        self.assertEqual(len(notes), 1)
        self.assertTrue(notes[0].startswith("role reviewer:"), notes)

    def test_build_handoff_role_paths_may_carry_agents_dir(self):
        # 修复面：role_paths 携带 agents_dir 不再 TypeError。前提手工
        # 植入（reviewer 来源 frontmatter、生效 acme/reviewer-x）；
        # 临时 agents 目录放一份钉了无理由档模型的 glm-reviewer.md
        tmp_agents = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, tmp_agents, True)
        (Path(tmp_agents) / "glm-reviewer.md").write_text(
            "---\nmodel: acme/reviewer-x\n---\nreviewer body\n",
            encoding="utf-8")
        # ZCODE_WORKSPACE_AGENTS 钉空串（＝缺省目录解析，测试不依赖
        # 机器环境；与 test_build_handoff_conflicts_follow_role_paths
        # 同一套隔离）；宿主状态文件已由夹具钉进不存在的临时路径
        env_off = mock.patch.dict(os.environ,
                                  {cli.WORKSPACE_AGENTS_ENV: ""})
        env_off.start()
        self.addCleanup(env_off.stop)
        self.start_task("t-agentsdir")
        st = state.load_state(self.repo, "t-agentsdir")
        st["roles"]["sources"]["reviewer"] = "frontmatter"
        st["roles"]["effective"]["reviewer"] = "acme/reviewer-x"
        from runtime import roles
        base = handoff.build_handoff(st, {}, None, [])
        empty = handoff.build_handoff(st, {}, None, [], role_paths={})
        direct = roles.role_conflicts(st["roles"],
                                      agents_dir=handoff.PLUGIN_AGENTS_DIR)
        self.assertEqual(base["conflicts"], direct)
        self.assertEqual(empty["conflicts"], direct)
        self.assertFalse(any("without a reasoning level" in note
                             for note in base["conflicts"]))
        # 单独传 agents_dir：按传入目录重观察，恰一条缺理由档说明
        with_agents = handoff.build_handoff(
            st, {}, None, [], role_paths={"agents_dir": tmp_agents})
        notes = [note for note in with_agents["conflicts"]
                 if "without a reasoning level" in note]
        self.assertEqual(len(notes), 1)
        self.assertTrue(notes[0].startswith("role reviewer:"), notes)
        # cli._role_conflict_paths 的三键整 dict（agents_dir 在内）不再
        # TypeError：整 dict 交给 build_handoff，同样得到这条说明。
        # _plugin_agents_dir 钉到同一临时目录——插件真实的 agents 目录
        # 里的 glm-reviewer.md 不钉模型，说明只能来自临时目录的文件
        with mock.patch.object(cli, "_plugin_agents_dir",
                               return_value=tmp_agents):
            all_paths = cli._role_conflict_paths(self.repo)
        self.assertEqual(set(all_paths), {"agents_dir", "host_state_path",
                                          "workspace_agents_dir"})
        self.assertEqual(all_paths["agents_dir"], tmp_agents)
        with_all = handoff.build_handoff(st, {}, None, [],
                                         role_paths=all_paths)
        notes_all = [note for note in with_all["conflicts"]
                     if "without a reasoning level" in note]
        self.assertEqual(len(notes_all), 1)
        self.assertTrue(notes_all[0].startswith("role reviewer:"),
                        notes_all)
        # conflicts 之外，返回对象与不带 role_paths 时逐键相同
        self.assertEqual(
            {key: value for key, value in base.items()
             if key != "conflicts"},
            {key: value for key, value in with_agents.items()
             if key != "conflicts"})


class TestUsageAndSourceText(unittest.TestCase):
    """L13 的静态面：CLI_USAGE 常量点名三种既有形态；runtime 源文件
    的重复小节注释已删、错字已修（不涉及盘面，无需仓库夹具）。"""

    def test_cli_usage_lists_the_three_forms(self):
        # CLI_USAGE 点名三种已存在但没写的形态：reserve 的 --rejected、
        # wake --pre-task 三形态、config 的 trust 子命令
        self.assertIn(
            "reserve <task_id> --batch <k>"
            " [--release | --unknown | --rejected] [--repo <path>]",
            messages.CLI_USAGE)
        self.assertIn(
            "  wake --pre-task [--carrier <id> | --armed <carrier_id>"
            " --wake-at <iso>] [--repo <path>]",
            messages.CLI_USAGE)
        self.assertIn(
            "config <get|set|list|trust> [args] [--user] [--repo <path>]",
            messages.CLI_USAGE)

    def test_runtime_source_comments_are_clean(self):
        runtime_dir = (Path(__file__).resolve().parents[1]
                       / "plugins" / "glm-conductor" / "runtime")
        messages_text = (runtime_dir / "messages.py").read_text(
            encoding="utf-8")
        handoff_text = (runtime_dir / "handoff.py").read_text(
            encoding="utf-8")
        # messages.py 的小节注释「状态迁移门」恰出现一次（重复行已删）
        self.assertEqual(messages_text.count("# —— 状态迁移门 ——"), 1)
        # handoff.py 无错字「兝」
        self.assertNotIn("兝", handoff_text)


if __name__ == "__main__":
    unittest.main()
