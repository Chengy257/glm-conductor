#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""runtime.handoff 测试：任务级 handoff 的构建与渲染（Spec / Git /
Decisions and authorizations / Models 小节）。

覆盖：
  - Markdown 含全部小节（含四个新小节）；
  - --out / 默认 / --json 三种输出形态一致（同一 data，信息相同）；
  - 放进用户目录的假凭证内容绝不出现在任何形态的输出里；
  - commits 与 spec 的呈现（基线 → HEAD 的提交清单、规格路径与对象号、
    没有规格时 none）。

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
from runtime import cli, config, handoff, state  # noqa: E402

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
        # Decisions and authorizations：十四键逐键带来源后缀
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


if __name__ == "__main__":
    unittest.main()
