#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""runtime.cli compile 命令测试（确定性 + 批次登记 + 冻结策略面）。

运行：
    cd <repo_root> && PYTHONUTF8=1 python3 -m unittest tests.test_cli_compile -v

compile 对一个两节点 DAG 生成确定的 TypeScript 源码：两次编译字节
一致（确定性红线在 CLI 面复验），节点 id 原样出现在生成源码中；编
译成功即经 task.record_batch 登记批次，缺省策略下 restrictions 为四
条禁止项、max_gate_attempts 为 5，冻结策略经 CLI 传到编译输出与生成
源（max_gate_attempts 钳制落在生成源的门循环上界），而
allow_real_execution 为假时带门块直接拒绝（退出码 2、零磁盘写入）。
进程内调用 cli.main（同 tests/test_cli.py 的夹具风格）；临时 git 仓库
+ 临时账本；GLM_CONDUCTOR_HOME 注入临时目录；resolve_window 注入固
定观测（零网络）。仅 Python 3.7 标准库。

v3.2.0 补救（p2-cli-robustness，M15 的 compile 半边）覆盖：--kind
先于一切读写拒绝（退出码 2、无孤儿脚本、无批次登记），--out 的父
目录不存在则先建（CompileKindAndOutDirTest）。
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
from runtime import cli, continuity, state  # noqa: E402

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

GATED_DAG = {"nodes": [
    {"id": "impl-auth", "objective": "Implement auth",
     "depends_on": [], "ownership": ["src/auth/**"],
     "gate": ["npm", "test"]},
]}

DEFAULT_RESTRICTIONS = [
    "Do not download anything.",
    "Do not submit HPC jobs.",
    "Do not push.",
    "Do not merge branches.",
]


class CompileCase(unittest.TestCase):
    """每测试隔离的临时 git 仓库 + env 隔离 + cwd 钉扎 + 固定窗口。"""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.repo = self._tmp.name
        subprocess.run(["git", "init", "-q"], cwd=self.repo, check=True)
        home = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, home, True)
        self.home = home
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
        # 延续性闸与载体探针的夹具旁路（legacy 面）：延续性判定一律
        # off（无计时器可要求）、探针一律 unknown（零真实进程表查询）
        # ——遗留用例照测 compile 行为；测试可经 real_gate() 提前放行
        self._gate_live = True
        self.gate_patch = mock.patch(
            "runtime.continuity.evaluate_task",
            return_value=continuity.not_required(continuity.STATE_OFF))
        self.gate_patch.start()
        self.probe_patch = mock.patch(
            "runtime.timer_probe.running",
            return_value={"state": "unknown", "method": "none",
                          "pids": []})
        self.probe_patch.start()

    def real_gate(self):
        """停掉两个夹具补丁（若仍在）→ 返回探针补丁的目标名。"""
        if self._gate_live:
            self.gate_patch.stop()
            self.probe_patch.stop()
            self._gate_live = False
        return "runtime.timer_probe.running"

    def tearDown(self):
        # 夹具补丁收尾：旗标收口——real_gate 提前停过的第二次 stop 是
        # no-op（对未启动的 mock 补丁再 stop 会炸）
        if getattr(self, "_gate_live", False):
            self.gate_patch.stop()
            self.probe_patch.stop()
            self._gate_live = False

    def run_cli(self, *args):
        """进程内调用 cli.main 并捕获 stdout → (code, payload dict)。"""
        buf = io.StringIO()
        with redirect_stdout(buf):
            code = cli.main(list(args))
        return code, json.loads(buf.getvalue())

    def write_user_config(self, payload):
        """把用户级配置写进隔离的 GLM_CONDUCTOR_HOME（冻结策略面用）。"""
        with open(os.path.join(self.home, "config.json"), "w",
                  encoding="utf-8") as handle:
            json.dump(payload, handle)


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
        # 第二批（新块 impl-c，无批外依赖）写入 workflow-t-b-2.ts，
        # 第一批保持原样
        Path(self.repo, "more.json").write_text(json.dumps({"nodes": [
            {"id": "impl-c", "objective": "C", "depends_on": [],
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
        """同一脚本路径不得复用（写盘之前拒绝，task.assert_script_
        unused）：显式 --out 第二次编译退出码 2（消息点名路径与既有
        批次号），盘上旧脚本的字节与第一次编译完全相同（不被覆盖），
        批次登记保持只有第一批。"""
        Path(self.repo, "dag.json").write_text(
            json.dumps(TWO_NODE_DAG), encoding="utf-8")
        self.run_cli("start", "t-b", "goal", "--blocks", "dag.json",
                     "--repo", self.repo)
        out = str(Path(self.repo, "same.ts"))
        code, p = self.run_cli("compile", "dag.json", "--task", "t-b",
                               "--out", out, "--repo", self.repo)
        self.assertEqual(code, 0, p)
        first_bytes = Path(out).read_bytes()
        Path(self.repo, "more.json").write_text(json.dumps({"nodes": [
            {"id": "impl-c", "objective": "C", "depends_on": [],
             "ownership": ["src/c/**"]},
        ]}), encoding="utf-8")
        code, p = self.run_cli("compile", "more.json", "--task", "t-b",
                               "--out", out, "--repo", self.repo)
        self.assertEqual(code, 2)
        self.assertIn("already the script of batch 1", p["error"])
        # 消息点名脚本路径（写盘前预检传的是 posix 形式的绝对路径）
        self.assertIn(Path(out).as_posix(), p["error"])
        # 盘上旧脚本不被覆盖：字节与第一次编译完全相同
        self.assertEqual(Path(out).read_bytes(), first_bytes)
        loaded = state.load_state(self.repo, "t-b")
        self.assertEqual([b["batch"] for b in loaded["batches"]], [1])


class CompilePolicyTest(CompileCase):
    """冻结策略面：restrictions 与 max_gate_attempts 从冻结 policy 传
    到编译输出与生成源；allow_real_execution 为假 + 带门块 → 拒绝。"""

    def test_compile_output_includes_restrictions_and_cap(self):
        """缺省冻结策略 → 输出恰四条禁止项（固定顺序）与 cap 5。"""
        Path(self.repo, "dag.json").write_text(
            json.dumps(TWO_NODE_DAG), encoding="utf-8")
        self.run_cli("start", "t-p", "goal", "--blocks", "dag.json",
                     "--repo", self.repo)
        code, p = self.run_cli("compile", "dag.json", "--task", "t-p",
                               "--out", "out-p.ts", "--repo", self.repo)
        self.assertEqual(code, 0, p)
        self.assertEqual(p["restrictions"], DEFAULT_RESTRICTIONS)
        self.assertEqual(p["max_gate_attempts"], 5)
        text = Path(self.repo, "out-p.ts").read_text(encoding="utf-8")
        for item in DEFAULT_RESTRICTIONS:
            self.assertIn("- %s" % item, text)
        self.assertIn("Policy restrictions", text)

    def test_compile_passes_policy_cap_to_compiler(self):
        """用户配置 max_gate_attempts=2 → 冻结后传给编译器，钳制落进
        生成源的门循环上界与输出键。"""
        self.write_user_config({"max_gate_attempts": 2})
        Path(self.repo, "dag.json").write_text(
            json.dumps(GATED_DAG), encoding="utf-8")
        self.run_cli("start", "t-cap", "goal", "--blocks", "dag.json",
                     "--repo", self.repo)
        code, p = self.run_cli("compile", "dag.json", "--task", "t-cap",
                               "--out", "out-cap.ts", "--repo", self.repo)
        self.assertEqual(code, 0, p)
        self.assertEqual(p["max_gate_attempts"], 2)
        text = Path(self.repo, "out-cap.ts").read_text(encoding="utf-8")
        self.assertIn("attempt_impl_2dauth <= 2", text)

    def test_compile_refuses_gated_blocks_when_real_execution_off(self):
        """allow_real_execution 为假 + 本批带门块 → 退出码 2（点名块），
        零磁盘写入（无脚本、无批次登记）。"""
        self.write_user_config({"allow_real_execution": False})
        Path(self.repo, "dag.json").write_text(
            json.dumps(GATED_DAG), encoding="utf-8")
        self.run_cli("start", "t-off", "goal", "--blocks", "dag.json",
                     "--repo", self.repo)
        out = str(Path(self.repo, "out-off.ts"))
        code, p = self.run_cli("compile", "dag.json", "--task", "t-off",
                               "--out", out, "--repo", self.repo)
        self.assertEqual(code, 2)
        self.assertIn("allow_real_execution is false", p["error"])
        self.assertIn("impl-auth", p["error"])
        self.assertFalse(os.path.isfile(out))
        loaded = state.load_state(self.repo, "t-off")
        self.assertEqual(loaded["batches"], [])

    def test_compile_non_gated_ok_when_real_execution_off(self):
        """allow_real_execution 为假但本批无带门块 → 正常编译，输出带
        真实执行禁令的 restrictions。"""
        self.write_user_config({"allow_real_execution": False})
        Path(self.repo, "dag.json").write_text(
            json.dumps(TWO_NODE_DAG), encoding="utf-8")
        self.run_cli("start", "t-off2", "goal", "--blocks", "dag.json",
                     "--repo", self.repo)
        code, p = self.run_cli("compile", "dag.json", "--task", "t-off2",
                               "--out", "out-off2.ts", "--repo", self.repo)
        self.assertEqual(code, 0, p)
        self.assertIn(
            "Do not run commands or tests: real execution is not "
            "authorized by the project policy.", p["restrictions"])
        text = Path(self.repo, "out-off2.ts").read_text(encoding="utf-8")
        self.assertIn("Do not run commands or tests: real execution is "
                      "not authorized by the project policy.", text)


class CrossBatchDependencyTest(CompileCase):
    """跨批依赖的剪枝面（B10）：剪枝以既有成功事实为前提；被剪依赖
    的来源批号落 depends_on_batches；输出带 stale_downstream 提示。"""

    def _first_batch_delivered(self, task_id, status="complete",
                               gate="passed", finish=True):
        """批 1（impl-auth 单节点）编译、交付并登记结果，返回批 2 块文
        件名。finish=True 时顺带 finish cancel（释放写者守卫，供同一仓
        库里的下一个任务使用）；要继续用同一任务（如成功剪枝用例）传
        finish=False。"""
        first = Path(self.repo, "first.json")
        first.write_text(
            json.dumps({"nodes": [TWO_NODE_DAG["nodes"][0]]}),
            encoding="utf-8")
        self.run_cli("start", task_id, "goal", "--blocks", "first.json",
                     "--repo", self.repo)
        self.run_cli("compile", "first.json", "--task", task_id,
                     "--repo", self.repo)
        self.run_cli("reserve", task_id, "--batch", "1", "--repo", self.repo)
        self.run_cli("launch", task_id, "run-1", "--batch", "1",
                     "--repo", self.repo)
        rb = Path(self.repo, "rb1.json")
        rb.write_text(json.dumps(
            {"impl-auth": {"status": status, "gate": gate}}),
            encoding="utf-8")
        code, p = self.run_cli(
            "result", task_id, "--batch", "1", "--run", "run-1",
            "--state", "completed", "--source", "host_observed",
            "--blocks", "rb1.json", "--repo", self.repo)
        self.assertEqual(code, 0, p)
        if finish:
            # 收尾：释放本任务持有的写者守卫（同一仓库同时只有一个任
            # 务持预约），避免影响同一仓库里的下一个任务
            code, p = self.run_cli("finish", task_id, "cancel",
                                   "--repo", self.repo)
            self.assertEqual(code, 0, p)
        second = Path(self.repo, "second.json")
        second.write_text(
            json.dumps({"nodes": [TWO_NODE_DAG["nodes"][1]]}),
            encoding="utf-8")
        return "second.json"

    def test_compile_cross_batch_dependency_success_prunes(self):
        """依赖块已成功交付 → 批 2 剪掉跨批依赖并通过；depends_on_batches
        记录来源批号，生成源不含被剪块。"""
        second = self._first_batch_delivered("t-dep", finish=False)
        code, p = self.run_cli("compile", second, "--task", "t-dep",
                               "--repo", self.repo)
        self.assertEqual(code, 0, p)
        self.assertEqual(p["depends_on_batches"], [1])
        self.assertEqual(p["stale_downstream"], [])
        self.assertEqual(p["nodes"], 1)
        self.assertEqual(p["blocks"], ["impl-docs"])
        text = Path(self.repo, p["out"]).read_text(encoding="utf-8")
        self.assertIn('allResults["impl-docs"]', text)
        self.assertNotIn('allResults["impl-auth"]', text)
        loaded = state.load_state(self.repo, "t-dep")
        self.assertEqual(loaded["batches"][1]["depends_on_batches"], [1])

    def test_compile_cross_batch_dependency_refused_without_success(self):
        """从未交付 / failed / partial → 退出码 2，点名本块、依赖块与
        其当前结果。"""
        second = Path(self.repo, "second.json")
        second.write_text(
            json.dumps({"nodes": [TWO_NODE_DAG["nodes"][1]]}),
            encoding="utf-8")
        # a) 从未交付：批 1 只登记未运行
        first = Path(self.repo, "first.json")
        first.write_text(
            json.dumps({"nodes": [TWO_NODE_DAG["nodes"][0]]}),
            encoding="utf-8")
        self.run_cli("start", "t-r1", "goal", "--blocks", "first.json",
                     "--repo", self.repo)
        self.run_cli("compile", "first.json", "--task", "t-r1",
                     "--repo", self.repo)
        code, p = self.run_cli("compile", "second.json", "--task", "t-r1",
                               "--repo", self.repo)
        self.assertEqual(code, 2)
        self.assertIn("impl-docs", p["error"])
        self.assertIn("impl-auth", p["error"])
        self.assertIn("status=None gate=None", p["error"])
        # b) failed 交付
        second = self._first_batch_delivered("t-r2", status="failed",
                                             gate="failed")
        code, p = self.run_cli("compile", second, "--task", "t-r2",
                               "--repo", self.repo)
        self.assertEqual(code, 2)
        self.assertIn("status=failed gate=failed", p["error"])
        # c) partial 交付
        second = self._first_batch_delivered("t-r3", status="partial",
                                             gate="failed")
        code, p = self.run_cli("compile", second, "--task", "t-r3",
                               "--repo", self.repo)
        self.assertEqual(code, 2)
        self.assertIn("status=partial gate=failed", p["error"])

    def test_compile_output_includes_stale_downstream(self):
        """compile 输出带 stale_downstream（只是提示）：批 1 两块交付成
        功后批 2 只重交上游 impl-auth。"""
        dag = Path(self.repo, "dag.json")
        dag.write_text(json.dumps(TWO_NODE_DAG), encoding="utf-8")
        self.run_cli("start", "t-stale", "goal", "--blocks", "dag.json",
                     "--repo", self.repo)
        self.run_cli("compile", "dag.json", "--task", "t-stale",
                     "--repo", self.repo)
        self.run_cli("reserve", "t-stale", "--batch", "1",
                     "--repo", self.repo)
        self.run_cli("launch", "t-stale", "run-1", "--batch", "1",
                     "--repo", self.repo)
        rb = Path(self.repo, "rb-dag.json")
        rb.write_text(json.dumps({
            "impl-auth": {"status": "complete", "gate": "passed"},
            "impl-docs": {"status": "complete", "gate": "passed"}}),
            encoding="utf-8")
        code, p = self.run_cli(
            "result", "t-stale", "--batch", "1", "--run", "run-1",
            "--state", "completed", "--source", "host_observed",
            "--blocks", "rb-dag.json", "--repo", self.repo)
        self.assertEqual(code, 0, p)
        upstream = Path(self.repo, "upstream.json")
        upstream.write_text(
            json.dumps({"nodes": [TWO_NODE_DAG["nodes"][0]]}),
            encoding="utf-8")
        code, p = self.run_cli("compile", "upstream.json", "--task",
                               "t-stale", "--repo", self.repo)
        self.assertEqual(code, 0, p)
        self.assertEqual(p["stale_downstream"], ["impl-auth -> impl-docs"])
        # 只是提示：批次照常登记
        loaded = state.load_state(self.repo, "t-stale")
        self.assertEqual([b["batch"] for b in loaded["batches"]], [1, 2])

class CompileSpecReferenceGateTest(CompileCase):
    """规格引用闸（compile 面）：批次文件里引用缺失 → 拒绝且批次未登记。"""

    def test_compile_missing_spec_reference_rejected_without_registration(
            self):
        """objective 引用的规格文件不存在 → 退出码 2、点名节点与路径并
        给出两条出路；批次未登记（state 的 batches 不变）、脚本文件未写出。"""
        Path(self.repo, "dag.json").write_text(
            json.dumps(TWO_NODE_DAG), encoding="utf-8")
        self.run_cli("start", "t-gate", "goal", "--blocks", "dag.json",
                     "--repo", self.repo)
        Path(self.repo, "gated-ref.json").write_text(
            json.dumps({"nodes": [
                {"id": "impl-auth", "objective": "Implement auth per"
                 " .glm-conductor/specs/t-gate/missing.md",
                 "depends_on": [], "ownership": ["src/auth/**"]},
            ]}), encoding="utf-8")
        code, p = self.run_cli("compile", "gated-ref.json", "--task",
                               "t-gate", "--repo", self.repo)
        self.assertEqual(code, 2)
        self.assertIn("impl-auth", p["error"])
        self.assertIn("missing.md", p["error"])
        self.assertIn("does not exist", p["error"])
        self.assertIn("write the spec file first", p["error"])
        loaded = state.load_state(self.repo, "t-gate")
        self.assertEqual(loaded["batches"], [])
        self.assertFalse(os.path.isfile(
            os.path.join(self.repo, ".glm-conductor",
                         "workflow-t-gate-1.ts")))

    def test_compile_existing_spec_reference_passes(self):
        """引用的规格文件存在 → 正常编译并登记批次。"""
        spec_dir = Path(self.repo, ".glm-conductor", "specs", "t-gate2")
        spec_dir.mkdir(parents=True)
        Path(spec_dir, "impl-auth.md").write_text("spec\n", encoding="utf-8")
        Path(self.repo, "dag.json").write_text(
            json.dumps({"nodes": [
                {"id": "impl-auth", "objective": "Implement auth per"
                 " .glm-conductor/specs/t-gate2/impl-auth.md",
                 "depends_on": [], "ownership": ["src/auth/**"]},
            ]}), encoding="utf-8")
        self.run_cli("start", "t-gate2", "goal", "--blocks", "dag.json",
                     "--repo", self.repo)
        code, p = self.run_cli("compile", "dag.json", "--task", "t-gate2",
                               "--repo", self.repo)
        self.assertEqual(code, 0, p)
        self.assertEqual(p["batch"], 1)
        loaded = state.load_state(self.repo, "t-gate2")
        self.assertEqual([b["batch"] for b in loaded["batches"]], [1])


class CompileKindAndOutDirTest(CompileCase):
    """compile 的入口闸（M15 的 compile 半边）：--kind 先于一切读写，
    --out 的父目录不存在则先建。"""

    def test_compile_bad_kind_refused_before_any_write(self):
        """--kind 不在 state.BATCH_KINDS 内 → 退出码 2 用法错误，零写盘：
        无脚本文件、无批次登记（修掉「先写后验」的孤儿脚本）。"""
        Path(self.repo, "dag.json").write_text(
            json.dumps(TWO_NODE_DAG), encoding="utf-8")
        self.run_cli("start", "t-kind", "goal", "--blocks", "dag.json",
                     "--repo", self.repo)
        code, p = self.run_cli("compile", "dag.json", "--task", "t-kind",
                               "--kind", "bogus", "--out", "orphan.ts",
                               "--repo", self.repo)
        self.assertEqual(code, 2)
        self.assertIn("compile requires", p["error"])
        self.assertFalse(Path(self.repo, "orphan.ts").exists())
        loaded = state.load_state(self.repo, "t-kind")
        self.assertEqual(loaded["batches"], [])

    def test_compile_out_parent_dir_created(self):
        """--out 指向尚不存在的目录 → 先建目录再写脚本，批次照常登记。"""
        Path(self.repo, "dag.json").write_text(
            json.dumps(TWO_NODE_DAG), encoding="utf-8")
        self.run_cli("start", "t-dir", "goal", "--blocks", "dag.json",
                     "--repo", self.repo)
        out = os.path.join(self.repo, "new-dir", "x.ts")
        code, p = self.run_cli("compile", "dag.json", "--task", "t-dir",
                               "--out", out, "--repo", self.repo)
        self.assertEqual(code, 0, p)
        self.assertEqual(p["kind"], "implement")
        self.assertTrue(os.path.isfile(out))
        loaded = state.load_state(self.repo, "t-dir")
        self.assertEqual([b["batch"] for b in loaded["batches"]], [1])


if __name__ == "__main__":
    unittest.main()
