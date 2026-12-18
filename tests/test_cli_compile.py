#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""runtime.cli compile 命令测试（确定性 + 批次登记）。

运行：
    cd <repo_root> && PYTHONUTF8=1 python3 -m unittest tests.test_cli_compile -v

compile 对一个两节点 DAG 生成确定的 TypeScript 源码：两次编译字节
一致（确定性红线在 CLI 面复验），节点 id 原样出现在生成源码中；编
译成功即经 task.record_batch 登记批次，缺省输出路径的批次号递增，
同一脚本路径不得复用。进程内调用 cli.main（同 tests/test_cli.py 的
夹具风格，tests/support_v32.py 共享装置）；临时 git 仓库 + 临时账
本；GLM_CONDUCTOR_HOME 注入临时目录；resolve_window 注入固定观测
（零网络）。仅 Python 3.7 标准库。
"""

import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "plugins" / "glm-conductor"))
from runtime import cli, state  # noqa: E402

RESET_AT = "2027-06-01T00:00:00Z"
FIXED_WINDOW = {
    "status": "AVAILABLE",
    "remaining_percent": 90.0,
    "reset_at": RESET_AT,
    "source": "provider",
}

TWO_NODE_DAG = {"nodes": [
    {"id": "impl-auth", "objective": "Implement auth",
     "depends_on": [], "ownership": ["src/auth/**"]},
    {"id": "impl-docs", "objective": "Write docs",
     "depends_on": ["impl-auth"], "ownership": ["docs/auth/**"]},
]}


class CompileCase(unittest.TestCase):
    """每测试隔离的临时 git 仓库 + env 隔离 + cwd 钉扎 + 固定窗口。"""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.repo = self._tmp.name
        subprocess.run(["git", "init", "-q"], cwd=self.repo, check=True)
        home = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, home, True)
        env_patch = mock.patch.dict(os.environ, {
            "GLM_CONDUCTOR_HOME": home,
            "ZCODE_AGENTS_STATE": os.path.join(home, "agents-state.json"),
        })
        env_patch.start()
        self.addCleanup(env_patch.stop)
        original_cwd = os.getcwd()
        self.addCleanup(os.chdir, original_cwd)
        os.chdir(self.repo)
        window = mock.patch(
            "runtime.quota.resolver.resolve_window",
            return_value=dict(FIXED_WINDOW))
        window.start()
        self.addCleanup(window.stop)

    def run_cli(self, *args):
        """进程内调用 cli.main 并捕获 stdout → (code, payload dict)。"""
        buf = io.StringIO()
        with redirect_stdout(buf):
            code = cli.main(list(args))
        return code, json.loads(buf.getvalue())


class CompileDeterminismTest(CompileCase):
    """compile 两节点 DAG 的确定性编译面。"""

    def test_two_node_dag_deterministic_source(self):
        """两次 compile 字节一致，节点 id 原样出现在生成源码中。"""
        Path(self.repo, "dag.json").write_text(
            json.dumps(TWO_NODE_DAG), encoding="utf-8")
        self.run_cli("start", "t-det", "goal", "--blocks", "dag.json",
                     "--repo", self.repo)
        code, p = self.run_cli("compile", "dag.json", "--task", "t-det",
                               "--out", "out-1.ts", "--repo", self.repo)
        self.assertEqual(code, 0, p)
        self.assertTrue(p["ok"])
        self.assertEqual(p["nodes"], 2)
        first = Path(self.repo, "out-1.ts").read_bytes()
        code, p = self.run_cli("compile", "dag.json", "--task", "t-det",
                               "--out", "out-2.ts", "--repo", self.repo)
        self.assertEqual(code, 0, p)
        second = Path(self.repo, "out-2.ts").read_bytes()
        self.assertEqual(first, second)
        text = first.decode("utf-8")
        # 节点 id 原样出现在 actor 标签与结果映射中
        self.assertIn('"node-impl-auth"', text)
        self.assertIn('allResults["impl-auth"]', text)
        self.assertIn('"node-impl-docs"', text)
        self.assertIn('allResults["impl-docs"]', text)
        # task_context 来自任务事实（task_ref / goal / repository）
        self.assertIn("// task_ref: t-det", text)
        self.assertIn("// goal: goal", text)
        self.assertIn("// repository:", text)

    def test_two_node_dag_two_stages(self):
        """两节点链式 DAG 恰编译出两个阶段（并行 barrier 分界）。"""
        Path(self.repo, "dag.json").write_text(
            json.dumps(TWO_NODE_DAG), encoding="utf-8")
        self.run_cli("start", "t-det", "goal", "--blocks", "dag.json",
                     "--repo", self.repo)
        code, p = self.run_cli("compile", "dag.json", "--task", "t-det",
                               "--out", "out-3.ts", "--repo", self.repo)
        self.assertEqual(code, 0, p)
        self.assertEqual(p["stages"], 2)
        text = Path(self.repo, "out-3.ts").read_text(encoding="utf-8")
        self.assertEqual(text.count("await Promise.all(["), 2)


class CompileBatchRegistrationTest(CompileCase):
    """compile 的批次登记面：登记批次、缺省输出路径批次号递增、同
    一脚本路径不得复用。"""

    def test_compile_registers_batch(self):
        """编译成功即登记批次（record_batch 正门）：批号、脚本路径、
        词汇初值与 journal 事件全部落账。"""
        Path(self.repo, "dag.json").write_text(
            json.dumps(TWO_NODE_DAG), encoding="utf-8")
        self.run_cli("start", "t-b", "goal", "--blocks", "dag.json",
                     "--repo", self.repo)
        code, p = self.run_cli("compile", "dag.json", "--task", "t-b",
                               "--repo", self.repo)
        self.assertEqual(code, 0, p)
        self.assertEqual(p["batch"], 1)
        self.assertEqual(p["kind"], "implement")
        self.assertEqual(p["depends_on_batches"], [])
        loaded = state.load_state(self.repo, "t-b")
        self.assertEqual(len(loaded["batches"]), 1)
        record = loaded["batches"][0]
        self.assertEqual(record["batch"], 1)
        self.assertEqual(record["blocks"], ["impl-auth", "impl-docs"])
        self.assertEqual(record["script"], p["out"])
        self.assertEqual(record["reservation"], "none")
        self.assertEqual(record["submit"], "not_submitted")
        self.assertIsNone(record["run"])
        from runtime import journal
        events = journal.read_events(self.repo, "t-b")
        self.assertEqual(
            [e.get("event") for e in events][-1], "batch_compiled")

    def test_compile_default_out_batch_number_increments(self):
        """缺省输出路径的批次号递增（k = 现有最大批次号 + 1）：两批
        脚本文件互不覆盖。"""
        Path(self.repo, "dag.json").write_text(
            json.dumps(TWO_NODE_DAG), encoding="utf-8")
        self.run_cli("start", "t-b", "goal", "--blocks", "dag.json",
                     "--repo", self.repo)
        code, p = self.run_cli("compile", "dag.json", "--task", "t-b",
                               "--repo", self.repo)
        self.assertEqual(code, 0, p)
        self.assertEqual(p["batch"], 1)
        self.assertTrue(p["out"].endswith("workflow-t-b-1.ts"))
        first = Path(self.repo, ".glm-conductor", "workflow-t-b-1.ts"
                     ).read_bytes()
        # 第二批（新块 impl-c）写入 workflow-t-b-2.ts，第一批保持原样
        Path(self.repo, "more.json").write_text(json.dumps({"nodes": [
            {"id": "impl-c", "objective": "C", "depends_on": ["impl-docs"],
             "ownership": ["src/c/**"]},
        ]}), encoding="utf-8")
        code, p = self.run_cli("compile", "more.json", "--task", "t-b",
                               "--repo", self.repo)
        self.assertEqual(code, 0, p)
        self.assertEqual(p["batch"], 2)
        self.assertTrue(p["out"].endswith("workflow-t-b-2.ts"))
        self.assertEqual(
            Path(self.repo, ".glm-conductor", "workflow-t-b-1.ts"
                 ).read_bytes(), first)
        loaded = state.load_state(self.repo, "t-b")
        self.assertEqual([b["batch"] for b in loaded["batches"]], [1, 2])

    def test_compile_same_script_path_rejected(self):
        """同一脚本路径不得复用（record_batch 的脚本重用闸）：第二次
        编译对同一 --out 退出码 2；脚本文件已经写出——如实报告、不回
        删，批次登记保持只有第一批。"""
        Path(self.repo, "dag.json").write_text(
            json.dumps(TWO_NODE_DAG), encoding="utf-8")
        self.run_cli("start", "t-b", "goal", "--blocks", "dag.json",
                     "--repo", self.repo)
        out = str(Path(self.repo, "same.ts"))
        code, p = self.run_cli("compile", "dag.json", "--task", "t-b",
                               "--out", out, "--repo", self.repo)
        self.assertEqual(code, 0, p)
        Path(self.repo, "more.json").write_text(json.dumps({"nodes": [
            {"id": "impl-c", "objective": "C", "depends_on": ["impl-auth"],
             "ownership": ["src/c/**"]},
        ]}), encoding="utf-8")
        code, p = self.run_cli("compile", "more.json", "--task", "t-b",
                               "--out", out, "--repo", self.repo)
        self.assertEqual(code, 2)
        self.assertIn("already the script of batch 1", p["error"])
        # 脚本文件如实保留（登记失败不回删），批次登记未增加
        self.assertTrue(os.path.isfile(out))
        loaded = state.load_state(self.repo, "t-b")
        self.assertEqual([b["batch"] for b in loaded["batches"]], [1])


if __name__ == "__main__":
    unittest.main()
