#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""runtime.cli v3 十动词命令测试（v3 P1-C）。

运行：
    cd <repo_root> && PYTHONUTF8=1 python3 -m unittest tests.test_cli -v

调用方式：进程内调用 cli.main([...]) + redirect_stdout 捕获（沿用
v2 时代 CLI 测试的进程内调用风格）。全部用临时 git 仓库 + 临时账本
（git init 的 unborn 仓库可行——resolve_base 对 unborn 仓库返回 "-"，
change_id 仍可稳定计算）；GLM_CONDUCTOR_HOME 注入临时目录，绝不读
真实用户配置；resolve_window 一律 mock（固定 reset_at，零网络）。
仅 Python 3.7 标准库。
"""

import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "plugins" / "glm-conductor"))
from runtime import cli, config, journal, recovery, state  # noqa: E402

# 固定时钟与固定 reset_at 配套（唤醒载体为后台睡眠——v3 P1-C2 的
# delay 上限 6 小时，reset + 宽限必须落在上限内，且唤醒规划与真实
# 时钟解耦）：FIXED_NOW → RESET_AT +1 小时 → wake_at +5 分钟宽限
FIXED_NOW = datetime(2026, 9, 1, 10, 0, 0, tzinfo=timezone.utc)
RESET_AT = "2026-09-01T11:00:00Z"
FIXED_WINDOW = {
    "status": "AVAILABLE",
    "remaining_percent": 90.0,
    "reset_at": RESET_AT,
    "source": "provider",
}
# wake_at = reset + 缺省宽限 5 分钟；delay = 3900s <= 21600
EXPECTED_WAKE_AT = "2026-09-01T11:05:00.000Z"

# 高峰内启动用例的配套时钟（星期二 09:20Z = 17:20 UTC+8，窗口内）：
# wake = reset 09:30Z + 5 分钟宽限 = 09:35Z（17:35 UTC+8）落在窗口内
PEAK_START_NOW = datetime(2026, 9, 1, 9, 20, 0, tzinfo=timezone.utc)

# F1 修复用例的配套时钟（星期二 04:00Z = 12:00 UTC+8，工作日午前）：
# wake = reset 05:55Z（13:55 UTC+8）+ 5 分钟宽限 = 06:00Z（14:00
# UTC+8）恰在窗口左端点 → 推迟到 18:05 UTC+8（10:05Z），推迟后
# delay 21900 s 超过六小时上限但到重置的距离 7200 s 在上限内
PEAK_SKIP_START_NOW = datetime(2026, 9, 1, 4, 0, 0, tzinfo=timezone.utc)


class _FrozenDateTime(datetime):
    """cli.datetime 的冻结时钟（datetime 子类：now() 恒返 FIXED_NOW）。"""

    @classmethod
    def now(cls, tz=None):
        if tz is not None:
            return FIXED_NOW.astimezone(tz)
        return FIXED_NOW.replace(tzinfo=None)


class _PeakFrozenDateTime(datetime):
    """高峰内启动用例的冻结时钟（now() 恒返 PEAK_START_NOW）。"""

    @classmethod
    def now(cls, tz=None):
        if tz is not None:
            return PEAK_START_NOW.astimezone(tz)
        return PEAK_START_NOW.replace(tzinfo=None)


class _PeakSkipFrozenDateTime(datetime):
    """F1 修复用例的冻结时钟（now() 恒返 PEAK_SKIP_START_NOW）。"""

    @classmethod
    def now(cls, tz=None):
        if tz is not None:
            return PEAK_SKIP_START_NOW.astimezone(tz)
        return PEAK_SKIP_START_NOW.replace(tzinfo=None)

NODES = [
    {"id": "impl-a", "objective": "Implement A", "depends_on": [],
     "ownership": ["src/a/**"]},
    {"id": "impl-b", "objective": "Implement B", "depends_on": ["impl-a"],
     "ownership": ["src/b/**"]},
]


def patch_window():
    """resolve_window 的固定观测注入（零网络；固定 reset_at）。"""
    return mock.patch("runtime.quota.resolver.resolve_window",
                      return_value=dict(FIXED_WINDOW))


class CliCase(unittest.TestCase):
    """每测试隔离的临时 git 仓库 + 临时账本 + env 驱动的用户配置隔离。"""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.repo = self._tmp.name
        subprocess.run(["git", "init", "-q"], cwd=self.repo, check=True)
        home = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, home, True)
        env_patch = mock.patch.dict(os.environ, {
            config.ENV_HOME: home,
            cli.AGENTS_STATE_ENV: os.path.join(home, "agents-state.json"),
        })
        env_patch.start()
        self.addCleanup(env_patch.stop)
        # 进程内调用：CWD 钉在临时仓库根（相对 --blocks 文件名与缺省
        # --repo 都落在临时目录，绝不触碰真实仓库账本）
        original_cwd = os.getcwd()
        self.addCleanup(os.chdir, original_cwd)
        os.chdir(self.repo)
        # resolve_window 全夹具级 mock（固定 reset_at，零网络——任何
        # start / wake 的唤醒规划都不得发起真实观测）；固定时钟使
        # RESET_AT + 宽限的 delay 恒落在后台睡眠上限内
        window = patch_window()
        window.start()
        self.addCleanup(window.stop)
        clock = mock.patch.object(cli, "datetime", _FrozenDateTime)
        clock.start()
        self.addCleanup(clock.stop)

    def run_cli(self, *args):
        """进程内调用 cli.main 并捕获 stdout → (code, payload dict)。"""
        buf = io.StringIO()
        with redirect_stdout(buf):
            code = cli.main(list(args))
        return code, json.loads(buf.getvalue())

    def run_cli_stderr(self, *args):
        """同 run_cli，另捕获 stderr → (code, payload, stderr 文本)。"""
        err = io.StringIO()
        buf = io.StringIO()
        with redirect_stdout(buf), redirect_stderr(err):
            code = cli.main(list(args))
        return code, json.loads(buf.getvalue()), err.getvalue()

    def write_json(self, name, payload):
        """临时仓库根（或任意相对路径）写 JSON 文件，返回路径名。"""
        path = Path(self.repo) / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(payload), encoding="utf-8")
        return name

    def blocks_file(self, name="blocks.json"):
        """标准两节点块文件。"""
        return self.write_json(name, {"nodes": NODES})

    def state_bytes(self, task_id):
        """任务 state.json 当前原始字节（零写盘断言用）。"""
        return state.state_path(self.repo, task_id).read_bytes()


class TestStart(CliCase):

    def test_start_success_shape(self):
        self.blocks_file()
        with patch_window():
            code, p = self.run_cli(
                "start", "t-1", "goal one", "--blocks", "blocks.json",
                "--repo", self.repo)
        self.assertEqual(code, 0)
        self.assertEqual(
            sorted(p.keys()),
            ["assure", "auto_approve_workflow", "blocks", "final_review",
             "gates", "goal", "resume", "task_card", "task_id", "wake",
             "worker_model"])
        self.assertEqual(p["task_id"], "t-1")
        self.assertEqual(p["gates"], [])
        self.assertEqual(p["blocks"], 2)
        self.assertEqual(p["auto_approve_workflow"], "all")
        self.assertEqual(p["resume"],
                         {"mode": "auto", "max": 3, "count": 0,
                          "carrier_id": None, "wake_at": None,
                          "armed_at": None, "wake_state": "none"})
        self.assertEqual(p["wake"]["action"], "background")
        self.assertEqual(p["wake"]["wake_at"], EXPECTED_WAKE_AT)
        self.assertEqual(p["wake"]["delay_seconds"], 3900)
        # command 恰为后台睡眠：sleep <n>; echo '<message>'
        self.assertTrue(p["wake"]["command"].startswith("sleep 3900; echo "))
        self.assertIn("wake t-1 --repo", p["wake"]["message"])
        self.assertIn("t-1", p["task_card"])
        self.assertIn("## conductor task t-1", p["task_card"])
        self.assertIn("auto resume: on (budget 3, first wake ",
                      p["task_card"])
        self.assertIn("gates: none", p["task_card"])
        loaded = state.load_state(self.repo, "t-1")
        self.assertEqual(loaded["resume"]["mode"], "auto")
        self.assertNotIn("auto_approve_workflow", loaded)

    def test_start_wake_paths_forward_slash(self):
        # 唤醒载体的路径恒为正斜杠形态（仅换分隔符，其余不变）：
        # Windows 反斜杠路径不加引号粘进 Git Bash 类 shell 会丢失
        # 分隔符——无论本平台分隔符如何，载体行都不得含反斜杠
        self.blocks_file()
        with patch_window():
            code, p = self.run_cli(
                "start", "t-1", "goal one", "--blocks", "blocks.json",
                "--repo", self.repo)
        self.assertEqual(code, 0)
        self.assertEqual(p["wake"]["action"], "background")
        self.assertNotIn("\\", p["wake"]["command"])
        self.assertNotIn("\\", p["wake"]["message"])

    def test_start_wake_skips_peak_window(self):
        # v3.1 q1 §5：高峰内的 reset_at → wake.wake_at 推迟到窗口结束
        # （14:00–18:00 UTC+8 = 06:00–10:00Z）+ 宽限，并带 skipped_peak。
        # 夹具时钟 FIXED_NOW（10:00Z = 18:00 UTC+8）恰在窗口右端点外，
        # 其后的唤醒必然出窗——本用例把 cli.datetime 冻结到 09:20Z
        # （17:20 UTC+8），reset 09:30Z + 宽限 5 分钟 = 09:35Z（17:35
        # UTC+8）落在窗口内 → 推迟到 18:05 UTC+8（10:05Z）
        self.blocks_file()
        peak_window = dict(FIXED_WINDOW,
                           reset_at="2026-09-01T09:30:00Z")
        with mock.patch.object(cli, "datetime", _PeakFrozenDateTime), \
                mock.patch("runtime.quota.resolver.resolve_window",
                           return_value=peak_window):
            code, p = self.run_cli(
                "start", "t-peak", "goal", "--blocks", "blocks.json",
                "--repo", self.repo)
        self.assertEqual(code, 0, p)
        wake = p["wake"]
        self.assertEqual(wake["action"], "background")
        self.assertIs(wake["skipped_peak"], True)
        self.assertEqual(wake["wake_at"], "2026-09-01T10:05:00.000Z")
        self.assertEqual(wake["delay_seconds"], 2700)
        self.assertTrue(wake["command"].startswith("sleep 2700; echo "))
        # wake_at 严格晚于所在窗口的结束时刻（18:00 UTC+8 = 10:00Z）
        wake_moment = datetime.strptime(
            wake["wake_at"], "%Y-%m-%dT%H:%M:%S.%fZ").replace(
            tzinfo=timezone.utc)
        self.assertGreater(
            wake_moment, datetime(2026, 9, 1, 10, 0, tzinfo=timezone.utc))
        loaded = state.load_state(self.repo, "t-peak")
        self.assertEqual(loaded["resume"]["mode"], "auto")

    def test_start_wake_postponed_past_six_hours_still_armed(self):
        # F1 修复：工作日 12:00（UTC+8）武装、重置 13:55（UTC+8）→
        # wake_at 14:00（UTC+8）恰在高峰窗口左端点 → 推迟到 18:05
        # （10:05Z），推迟后 delay 21900 s 超过六小时上限，但到重置的
        # 距离 7200 s 在上限内 → 照常武装（修复前被静默取消为
        # reset_too_far）
        self.blocks_file()
        peak_window = dict(FIXED_WINDOW,
                           reset_at="2026-09-01T05:55:00Z")
        with mock.patch.object(cli, "datetime", _PeakSkipFrozenDateTime), \
                mock.patch("runtime.quota.resolver.resolve_window",
                           return_value=peak_window):
            code, p = self.run_cli(
                "start", "t-skip", "goal", "--blocks", "blocks.json",
                "--repo", self.repo)
        self.assertEqual(code, 0, p)
        wake = p["wake"]
        self.assertEqual(wake["action"], "background")
        self.assertIs(wake["skipped_peak"], True)
        self.assertEqual(wake["wake_at"], "2026-09-01T10:05:00.000Z")
        self.assertEqual(wake["delay_seconds"], 21900)
        self.assertTrue(wake["command"].startswith("sleep 21900; echo "))

    def test_start_missing_blocks_flag(self):
        code, p = self.run_cli("start", "t-1", "goal", "--repo", self.repo)
        self.assertEqual(code, 2)
        self.assertIn("error", p)

    def test_start_models_manifest_without_worker_model(self):
        self.blocks_file()
        self.write_json("models.json", ["account:other/model-1"])
        code, p = self.run_cli(
            "start", "t-1", "goal", "--blocks", "blocks.json",
            "--models", "models.json", "--repo", self.repo)
        self.assertEqual(code, 2)
        self.assertIn("account:other/model-1", p["error"])

    def test_start_models_object_shape_ok(self):
        self.blocks_file()
        self.write_json("models.json", {
            "models": [
                "account:bigmodel-individual-coding-plan/GLM-5.3-Flash",
                {"id": "account:other/model-2"},
            ]})
        with patch_window():
            code, p = self.run_cli(
                "start", "t-1", "goal", "--blocks", "blocks.json",
                "--models", "models.json", "--repo", self.repo)
        self.assertEqual(code, 0)
        self.assertEqual(p["wake"]["action"], "background")

    def test_start_strict_no_review_cross_constraint(self):
        self.blocks_file()
        code, p = self.run_cli(
            "start", "t-1", "goal", "--blocks", "blocks.json",
            "--assure", "strict", "--no-review", "--repo", self.repo)
        self.assertEqual(code, 2)
        self.assertIn("final_review", p["error"])

    def test_start_no_resume_wake_none(self):
        self.blocks_file()
        code, p = self.run_cli(
            "start", "t-1", "goal", "--blocks", "blocks.json",
            "--no-resume", "--repo", self.repo)
        self.assertEqual(code, 0)
        self.assertEqual(p["wake"], {"action": "none", "reason": "manual"})
        self.assertEqual(p["resume"]["mode"], "manual")
        self.assertIn("auto resume: off (manual)", p["task_card"])

    def test_start_gates_key_and_card_line(self):
        # R1 §5：start 输出 gates 键（任务全部块的门命令全文，去重，
        # 按块 id 升序）与任务卡 gates: 行（worker model 行之后）
        self.write_json("gated.json", {"nodes": [
            {"id": "impl-a", "objective": "Implement A",
             "depends_on": [], "ownership": ["src/a/**"],
             "gate": ["python3", "-m", "unittest", "tests.test_x"]},
            {"id": "impl-b", "objective": "Implement B",
             "depends_on": ["impl-a"], "ownership": ["src/b/**"],
             "gate": ["ruff", "check", "."]},
        ]})
        code, p = self.run_cli(
            "start", "t-gates", "goal", "--blocks", "gated.json",
            "--repo", self.repo)
        self.assertEqual(code, 0, p)
        self.assertEqual(
            p["gates"],
            ["python3 -m unittest tests.test_x", "ruff check ."])
        card = p["task_card"]
        self.assertIn("gates: python3 -m unittest tests.test_x"
                      " | ruff check .", card)
        # gates 行紧跟 worker model 行
        lines = card.split("\n")
        worker_index = [index for index, line in enumerate(lines)
                        if line.startswith("worker model: ")]
        gates_index = [index for index, line in enumerate(lines)
                       if line.startswith("gates: ")]
        self.assertEqual(len(gates_index), 1)
        self.assertEqual(gates_index[0], worker_index[0] + 1)
        self.assertLessEqual(len(lines), 12)

    def test_start_duplicate_task_id(self):
        self.blocks_file()
        with patch_window():
            code, _p = self.run_cli(
                "start", "t-1", "goal", "--blocks", "blocks.json",
                "--repo", self.repo)
            self.assertEqual(code, 0)
        code, p = self.run_cli(
            "start", "t-1", "goal again", "--blocks", "blocks.json",
            "--repo", self.repo)
        self.assertEqual(code, 2)
        self.assertIn("already exists", p["error"])

    def test_start_empty_blocks_rejected(self):
        self.write_json("empty.json", {"nodes": []})
        code, p = self.run_cli(
            "start", "t-1", "goal", "--blocks", "empty.json",
            "--repo", self.repo)
        self.assertEqual(code, 2)

    def test_start_blocks_file_missing(self):
        code, p = self.run_cli(
            "start", "t-1", "goal", "--blocks", "no-such.json",
            "--repo", self.repo)
        self.assertEqual(code, 2)


class TestCompile(CliCase):

    def test_compile_success_merges_new_blocks(self):
        self.blocks_file()
        with patch_window():
            self.run_cli("start", "t-1", "goal", "--blocks", "blocks.json",
                         "--repo", self.repo)
        self.write_json("more.json", {"nodes": [
            {"id": "impl-a", "objective": "Implement A", "depends_on": [],
             "ownership": ["src/a/**"]},
            {"id": "impl-b", "objective": "Implement B",
             "depends_on": ["impl-a"], "ownership": ["src/b/**"]},
            {"id": "impl-c", "objective": "C", "depends_on": ["impl-b"],
             "ownership": ["src/c/**"]}]})
        code, p = self.run_cli(
            "compile", "more.json", "--task", "t-1", "--repo", self.repo)
        self.assertEqual(code, 0)
        self.assertTrue(p["ok"])
        self.assertEqual(p["task_id"], "t-1")
        self.assertEqual(p["nodes"], 3)
        self.assertEqual(p["stages"], 3)
        self.assertEqual(p["blocks"], ["impl-a", "impl-b", "impl-c"])
        self.assertEqual(p["gates"], [])
        # out 恒为绝对路径、正斜杠形式（R1 §4）；缺省名带批次号
        # workflow-<task_id>-<k>.ts，k = workflow_runs 长度 + 1（S1 §6）
        self.assertTrue(os.path.isabs(p["out"]))
        self.assertNotIn("\\", p["out"])
        self.assertTrue(p["out"].endswith("workflow-t-1-1.ts"))
        self.assertTrue(os.path.isfile(
            os.path.join(self.repo, ".glm-conductor",
                         "workflow-t-1-1.ts")))

    def test_compile_same_id_replaces(self):
        self.blocks_file()
        with patch_window():
            self.run_cli("start", "t-1", "goal", "--blocks", "blocks.json",
                         "--repo", self.repo)
        self.write_json("replace.json", {"nodes": [
            {"id": "impl-a", "objective": "Implement A", "depends_on": [],
             "ownership": ["src/a/**"]},
            {"id": "impl-b", "objective": "Revised B",
             "depends_on": ["impl-a"], "ownership": ["src/b/**"]}]})
        code, p = self.run_cli(
            "compile", "replace.json", "--task", "t-1", "--repo", self.repo)
        self.assertEqual(code, 0)
        self.assertEqual(p["nodes"], 2)
        self.assertEqual(p["blocks"], ["impl-a", "impl-b"])
        blocks = state.load_state(self.repo, "t-1")["blocks"]
        self.assertEqual(len(blocks), 2)
        self.assertEqual(blocks[1]["objective"], "Revised B")

    def test_compile_second_batch_may_depend_on_existing_blocks(self):
        """v3 P1-C2 §7.1 + R1 §4：第二批块文件 depends_on 任务已有的
        块 id → 合并成功，且只编译本批（子图剪掉任务内依赖）；合并后
        成环 → 退出码 2 且不落盘。"""
        self.blocks_file()
        with patch_window():
            self.run_cli("start", "t-1", "goal", "--blocks", "blocks.json",
                         "--repo", self.repo)
        # 第二批：只含 impl-c（带门命令），depends_on 任务中已有的
        # impl-a——块文件读取只做逐节点校验（文件级缺失引用检查已按
        # §7.1 退役）
        self.write_json("second.json", {"nodes": [
            {"id": "impl-c", "objective": "C", "depends_on": ["impl-a"],
             "ownership": ["src/c/**"],
             "gate": ["python3", "-m", "unittest", "tests.test_c"]}]})
        code, p = self.run_cli(
            "compile", "second.json", "--task", "t-1", "--repo", self.repo)
        self.assertEqual(code, 0, p)
        # R1 §4：只编译本批——nodes/stages/blocks 都按本批计
        self.assertEqual(p["nodes"], 1)
        self.assertEqual(p["stages"], 1)
        self.assertEqual(p["blocks"], ["impl-c"])
        # gates 是本批块的门命令全文（按块 id 升序）
        self.assertEqual(p["gates"], ["python3 -m unittest tests.test_c"])
        self.assertEqual(
            [n["id"] for n in state.load_state(self.repo, "t-1")["blocks"]],
            ["impl-a", "impl-b", "impl-c"])
        # 生成的脚本只含本批块：不出现旧块的 agent 声明
        script = (Path(self.repo) / ".glm-conductor" / "workflow-t-1-1.ts"
                  ).read_text(encoding="utf-8")
        self.assertNotIn('agent("node-impl-a"', script)
        self.assertNotIn('agent("node-impl-b"', script)
        self.assertIn('agent("node-impl-c"', script)
        # 合并后成环：重声明 impl-a 依赖 impl-c → impl-a ↔ impl-c 环，
        # 整图校验在合并后拒绝且零落盘
        before = self.state_bytes("t-1")
        self.write_json("cycle2.json", {"nodes": [
            {"id": "impl-a", "objective": "A2", "depends_on": ["impl-c"],
             "ownership": ["src/a/**"]}]})
        code, p = self.run_cli(
            "compile", "cycle2.json", "--task", "t-1", "--repo", self.repo)
        self.assertEqual(code, 2)
        self.assertEqual(self.state_bytes("t-1"), before)

    def test_compile_invalid_gate_rejected_zero_disk_write(self):
        # R1 §4：门命令非法（gate[0] 是 shell 解释器）→ 退出码 2 且
        # 任务 blocks 未变（失败零落盘）
        self.blocks_file()
        with patch_window():
            self.run_cli("start", "t-1", "goal", "--blocks", "blocks.json",
                         "--repo", self.repo)
        before = self.state_bytes("t-1")
        self.write_json("badgate.json", {"nodes": [
            {"id": "impl-a", "objective": "Implement A",
             "depends_on": [], "ownership": ["src/a/**"],
             "gate": ["bash", "build.sh"]}]})
        code, p = self.run_cli(
            "compile", "badgate.json", "--task", "t-1", "--repo", self.repo)
        self.assertEqual(code, 2)
        self.assertIn("shell interpreter", p["error"])
        self.assertEqual(self.state_bytes("t-1"), before)

    def test_compile_empty_blocks_rejected(self):
        # R1 §4 步骤 1：本批节点非空，空批 → 退出码 2
        self.blocks_file()
        with patch_window():
            self.run_cli("start", "t-1", "goal", "--blocks", "blocks.json",
                         "--repo", self.repo)
        before = self.state_bytes("t-1")
        self.write_json("empty.json", {"nodes": []})
        code, p = self.run_cli(
            "compile", "empty.json", "--task", "t-1", "--repo", self.repo)
        self.assertEqual(code, 2)
        self.assertEqual(self.state_bytes("t-1"), before)

    def test_compile_task_missing(self):
        self.blocks_file()
        code, p = self.run_cli(
            "compile", "blocks.json", "--task", "ghost",
            "--repo", self.repo)
        self.assertEqual(code, 2)
        self.assertIn("does not exist", p["error"])

    def test_compile_cycle_rejected_zero_disk_write(self):
        self.blocks_file()
        with patch_window():
            self.run_cli("start", "t-1", "goal", "--blocks", "blocks.json",
                         "--repo", self.repo)
        before = self.state_bytes("t-1")
        self.write_json("cycle.json", {"nodes": [
            {"id": "impl-x", "objective": "X", "depends_on": ["impl-y"],
             "ownership": ["src/x/**"]},
            {"id": "impl-y", "objective": "Y", "depends_on": ["impl-x"],
             "ownership": ["src/y/**"]}]})
        code, p = self.run_cli(
            "compile", "cycle.json", "--task", "t-1", "--repo", self.repo)
        self.assertEqual(code, 2)
        self.assertEqual(self.state_bytes("t-1"), before)
        self.assertFalse(os.path.isfile(
            os.path.join(self.repo, ".glm-conductor",
                         "workflow-t-1-1.ts")))

    def test_compile_bad_file(self):
        with open(os.path.join(self.repo, "bad.json"), "w",
                  encoding="utf-8") as fh:
            fh.write("{ broken")
        code, p = self.run_cli(
            "compile", "bad.json", "--task", "t-1", "--repo", self.repo)
        self.assertEqual(code, 2)

    def test_compile_task_flag_required(self):
        self.blocks_file()
        code, p = self.run_cli(
            "compile", "blocks.json", "--repo", self.repo)
        self.assertEqual(code, 2)

    def test_compile_out_dir_missing_exit_1_task_untouched(self):
        """写文件失败（--out 目录不存在）→ 退出码 1 且任务未被改动
        （脚本文件在合并提交之前写出——S1 §6）。"""
        self.blocks_file()
        with patch_window():
            self.run_cli("start", "t-1", "goal", "--blocks", "blocks.json",
                         "--repo", self.repo)
        before = self.state_bytes("t-1")
        code, p = self.run_cli(
            "compile", "blocks.json", "--task", "t-1",
            "--out", str(Path(self.repo) / "no-such-dir" / "wf.ts"),
            "--repo", self.repo)
        self.assertEqual(code, 1)
        self.assertIn("error", p)
        self.assertEqual(self.state_bytes("t-1"), before)
        self.assertEqual(
            [node["id"] for node in
             state.load_state(self.repo, "t-1")["blocks"]],
            ["impl-a", "impl-b"])
        self.assertFalse(os.path.isfile(
            os.path.join(self.repo, "no-such-dir", "wf.ts")))

    def test_compile_default_out_batch_number(self):
        """缺省输出路径带批次号 k = workflow_runs 长度 + 1（S1 §6）：
        两批块的脚本文件互不覆盖。"""
        self.blocks_file()
        with patch_window():
            self.run_cli("start", "t-1", "goal", "--blocks", "blocks.json",
                         "--repo", self.repo)
        code, p = self.run_cli(
            "compile", "blocks.json", "--task", "t-1", "--repo", self.repo)
        self.assertEqual(code, 0, p)
        self.assertTrue(p["out"].endswith("workflow-t-1-1.ts"))
        first = (Path(self.repo) / ".glm-conductor" / "workflow-t-1-1.ts"
                 ).read_text(encoding="utf-8")
        # 第二批（launch 一次后 k=2）：写入 workflow-t-1-2.ts，第一批
        # 的脚本文件保持原样
        self.run_cli("launch", "t-1", "run-1", "--repo", self.repo)
        self.write_json("second.json", {"nodes": [
            {"id": "impl-c", "objective": "C", "depends_on": ["impl-a"],
             "ownership": ["src/c/**"]}]})
        code, p = self.run_cli(
            "compile", "second.json", "--task", "t-1", "--repo", self.repo)
        self.assertEqual(code, 0, p)
        self.assertTrue(p["out"].endswith("workflow-t-1-2.ts"))
        self.assertEqual(
            (Path(self.repo) / ".glm-conductor" / "workflow-t-1-1.ts"
             ).read_text(encoding="utf-8"), first)


class TestLaunch(CliCase):

    def test_launch_success(self):
        self.blocks_file()
        self.run_cli("start", "t-1", "goal", "--blocks", "blocks.json",
                     "--repo", self.repo)
        code, p = self.run_cli("launch", "t-1", "run-1",
                               "--repo", self.repo)
        self.assertEqual(code, 0)
        self.assertEqual(p["task_id"], "t-1")
        self.assertEqual(p["run_id"], "run-1")
        self.assertEqual(p["kind"], "implement")
        self.assertIsNone(p["resumed_from"])
        self.assertEqual(p["workflow_runs"], 1)
        st = state.load_state(self.repo, "t-1")
        self.assertEqual(st["workflow_runs"][0]["run_id"], "run-1")

    def test_launch_kind_flag(self):
        self.blocks_file()
        self.run_cli("start", "t-1", "goal", "--blocks", "blocks.json",
                     "--repo", self.repo)
        code, p = self.run_cli("launch", "t-1", "run-2", "--kind", "fix",
                               "--repo", self.repo)
        self.assertEqual(code, 0)
        self.assertEqual(p["kind"], "fix")
        st = state.load_state(self.repo, "t-1")
        self.assertEqual(st["workflow_runs"][0]["kind"], "fix")

    def test_launch_guard_conflict(self):
        self.blocks_file()
        self.run_cli("start", "t-1", "goal", "--blocks", "blocks.json",
                     "--repo", self.repo)
        self.run_cli("start", "t-2", "goal", "--blocks", "blocks.json",
                     "--repo", self.repo)
        self.run_cli("launch", "t-2", "run-other", "--repo", self.repo)
        code, p = self.run_cli("launch", "t-1", "run-1",
                               "--repo", self.repo)
        self.assertEqual(code, 2)
        self.assertIn("writer guard", p["error"])

    def test_launch_missing_task(self):
        code, p = self.run_cli("launch", "ghost", "run-1",
                               "--repo", self.repo)
        self.assertEqual(code, 2)
        self.assertIn("does not exist", p["error"])


class TestValidate(CliCase):

    def test_validate_success(self):
        self.blocks_file()
        self.run_cli("start", "t-1", "goal", "--blocks", "blocks.json",
                     "--repo", self.repo)
        # 零 run 拦截（S1 §2）之后：验收记账必须先有一次实施 run
        self.run_cli("launch", "t-1", "run-1", "--repo", self.repo)
        code, p = self.run_cli(
            "validate", "t-1", "passed", "--summary", "ok",
            "--commands", "echo one", "--commands", "echo two",
            "--repo", self.repo)
        self.assertEqual(code, 0)
        validation = p["validation"]
        self.assertEqual(validation["status"], "passed")
        self.assertEqual(validation["summary"], "ok")
        self.assertEqual(validation["commands"], ["echo one", "echo two"])
        self.assertIsInstance(validation["recorded_at"], str)
        self.assertTrue(validation["recorded_at"])
        self.assertEqual(p["task_id"], "t-1")

    def test_validate_invalid_status_word(self):
        self.blocks_file()
        self.run_cli("start", "t-1", "goal", "--blocks", "blocks.json",
                     "--repo", self.repo)
        code, p = self.run_cli("validate", "t-1", "skipped",
                               "--repo", self.repo)
        self.assertEqual(code, 2)
        self.assertIn("allowed values", p["error"])

    def test_validate_missing_task(self):
        code, p = self.run_cli("validate", "ghost", "passed",
                               "--repo", self.repo)
        self.assertEqual(code, 2)

    def test_validate_zero_run_rejected(self):
        """零 run 任务的 validate → 退出码 2（S1 §2）。"""
        self.blocks_file()
        self.run_cli("start", "t-1", "goal", "--blocks", "blocks.json",
                     "--repo", self.repo)
        code, p = self.run_cli("validate", "t-1", "passed",
                               "--repo", self.repo)
        self.assertEqual(code, 2)
        self.assertIn("workflow run", p["error"])


class TestReview(CliCase):

    def _prepared(self):
        """start + launch + validate 的正门夹具（零 run 拦截与 review
        顺序闸需要，S1 §2）。"""
        self.blocks_file()
        self.run_cli("start", "t-1", "goal", "--blocks", "blocks.json",
                     "--repo", self.repo)
        self.run_cli("launch", "t-1", "run-1", "--repo", self.repo)
        self.run_cli("validate", "t-1", "passed", "--repo", self.repo)

    def test_review_success(self):
        self._prepared()
        code, p = self.run_cli("review", "t-1", "glm-reviewer", "ship",
                               "--findings", "all good",
                               "--repo", self.repo)
        self.assertEqual(code, 0)
        self.assertEqual(p["review"]["verdict"], "ship")
        self.assertEqual(p["review"]["reviewer"], "glm-reviewer")
        self.assertEqual(p["fix_rounds"], 0)

    def test_review_requires_validation_first(self):
        self.blocks_file()
        self.run_cli("start", "t-1", "goal", "--blocks", "blocks.json",
                     "--repo", self.repo)
        code, p = self.run_cli("review", "t-1", "glm-reviewer", "ship",
                               "--repo", self.repo)
        self.assertEqual(code, 2)
        self.assertIn("validation", p["error"])

    def test_review_rejected_after_new_launch(self):
        self._prepared()
        self.run_cli("launch", "t-1", "run-2", "--repo", self.repo)
        code, p = self.run_cli("review", "t-1", "glm-reviewer", "ship",
                               "--repo", self.repo)
        self.assertEqual(code, 2)
        self.assertIn("launched after", p["error"])

    def test_review_fix_round_cap(self):
        self._prepared()
        self.run_cli("review", "t-1", "glm-reviewer", "fix-first",
                     "--repo", self.repo)
        self.run_cli("review", "t-1", "glm-reviewer", "fix-first",
                     "--repo", self.repo)
        code, p = self.run_cli("review", "t-1", "glm-reviewer", "fix-first",
                               "--repo", self.repo)
        self.assertEqual(code, 2)
        self.assertIn("fix round cap (2) reached", p["error"])
        self.assertIn("parked in waiting_user", p["error"])
        st = state.load_state(self.repo, "t-1")
        self.assertEqual(st["status"], "waiting_user")
        self.assertEqual(st["fix_rounds"], 2)
        self.assertEqual(st["review"]["round"], 1)
        self.assertEqual(st["review"]["verdict"], "fix-first")

    def test_review_invalid_verdict(self):
        self._prepared()
        code, p = self.run_cli("review", "t-1", "glm-reviewer", "needs-work",
                               "--repo", self.repo)
        self.assertEqual(code, 2)
        self.assertIn("verdict", p["error"])

    def test_review_pending_records_and_rejects_findings(self):
        """review pending（终审进行中登记，S1 §4）：记录块 findings 为
        None、fix_rounds 不变；--findings → 退出码 2。"""
        self._prepared()
        code, p = self.run_cli("review", "t-1", "glm-reviewer", "pending",
                               "--repo", self.repo)
        self.assertEqual(code, 0, p)
        self.assertEqual(p["review"]["verdict"], "pending")
        self.assertEqual(p["review"]["reviewer"], "glm-reviewer")
        self.assertIsNone(p["review"]["findings"])
        self.assertEqual(p["fix_rounds"], 0)
        # 不允许带 --findings
        code, p = self.run_cli("review", "t-1", "glm-reviewer", "pending",
                               "--findings", "some findings",
                               "--repo", self.repo)
        self.assertEqual(code, 2)
        self.assertIn("pending", p["error"])
        self.assertIn("--findings", p["error"])

    def test_review_zero_run_with_planted_validation_rejected(self):
        """零 run 任务的 review → 退出码 2，错误消息含 workflow run。

        经 state.update_task_state 直接植入完整验收块（顺序闸一、二
        都放行——change_id 现算、recorded_at 取当前时刻；写法参照
        tests/test_completion_guard.py 的 pending 直写用例），拦下的
        是零 run 拦截（TASK_NO_WORKFLOW_RUN）本身。"""
        from runtime import task as task_module
        self.blocks_file()
        self.run_cli("start", "t-1", "goal", "--blocks", "blocks.json",
                     "--repo", self.repo)
        st = state.load_state(self.repo, "t-1")
        planted_change_id = task_module._compute_change_id(st, self.repo)

        def _mutate(current):
            current["validation"] = {
                "status": "passed",
                "change_id": planted_change_id,
                "summary": None,
                "commands": None,
                "recorded_at": datetime.now(timezone.utc).isoformat(
                    timespec="milliseconds"),
            }
            return current

        state.update_task_state(self.repo, "t-1", _mutate)
        code, p = self.run_cli("review", "t-1", "glm-reviewer", "ship",
                               "--repo", self.repo)
        self.assertEqual(code, 2)
        self.assertIn("workflow run", p["error"])
        self.assertEqual(state.load_state(self.repo, "t-1")["review"]
                         ["verdict"], None)

    def test_review_cap_park_reports_stop_for_armed_timer(self):
        """上限停泊（S1 §4）：停泊且计时中的载体在挂 → 错误输出附带
        停计时器的 stop 指令，退出码 2。"""
        self._prepared()
        # 预算内手动武装一个计时中的载体（wake_state == "armed"）
        self.run_cli("wake", "t-1", "--armed", "bg-task-77",
                     "--wake-at", "2026-09-01T11:05:00Z",
                     "--repo", self.repo)
        self.run_cli("review", "t-1", "glm-reviewer", "fix-first",
                     "--repo", self.repo)
        self.run_cli("review", "t-1", "glm-reviewer", "fix-first",
                     "--repo", self.repo)
        code, p = self.run_cli("review", "t-1", "glm-reviewer", "fix-first",
                               "--repo", self.repo)
        self.assertEqual(code, 2)
        self.assertIn("fix round cap (2) reached", p["error"])
        self.assertIn("parked in waiting_user", p["error"])
        self.assertEqual(p["wake"],
                         {"action": "stop", "carrier_id": "bg-task-77"})
        st = state.load_state(self.repo, "t-1")
        self.assertEqual(st["status"], "waiting_user")
        self.assertEqual(st["fix_rounds"], 2)
        # 盘上载体已清（armed → none，carrier_id 保留）
        self.assertEqual(st["resume"]["wake_state"], "none")
        self.assertEqual(st["resume"]["carrier_id"], "bg-task-77")


class TestFinish(CliCase):

    def owned_blocks_file(self):
        """blocks 文件落进 ownership 范围（src/a/**）：完成判定会拦
        越界改动——blocks.json 放仓库根会被判越界。"""
        return str(self.write_json(Path("src/a") / "blocks.json",
                                   {"nodes": NODES}))

    def test_finish_three_outcomes(self):
        blocks = self.owned_blocks_file()
        # complete：只在完成检查全过时成功——先 launch、validate，任务
        # 以 --no-review 创建（无终审义务），然后 finish complete 成功
        self.run_cli("start", "t-complete", "goal", "--blocks", blocks,
                     "--no-review", "--repo", self.repo)
        self.run_cli("launch", "t-complete", "run-1", "--repo", self.repo)
        self.run_cli("validate", "t-complete", "passed",
                     "--repo", self.repo)
        code, p = self.run_cli("finish", "t-complete", "complete",
                               "--repo", self.repo)
        self.assertEqual(code, 0, p)
        self.assertEqual(p["status"], "completed")
        self.assertEqual(p["wake"], {"action": "none"})
        self.assertEqual(
            state.load_state(self.repo, "t-complete")["status"],
            "completed")
        # fail / cancel 不变（零 run 任务直接收尾）
        for outcome, status in (("fail", "failed"),
                                ("cancel", "cancelled")):
            task_id = "t-" + outcome
            self.run_cli("start", task_id, "goal", "--blocks", blocks,
                         "--repo", self.repo)
            code, p = self.run_cli("finish", task_id, outcome,
                                   "--repo", self.repo)
            self.assertEqual(code, 0, p)
            self.assertEqual(p["status"], status)
            self.assertEqual(p["wake"], {"action": "none"})
            self.assertEqual(
                state.load_state(self.repo, task_id)["status"], status)

    def test_finish_complete_not_ready_blocks(self):
        """finish complete 的完成判定（S1 §5）：零 run / 未验收 /
        无裁决 → 退出码 2 且任务状态不变。"""
        blocks = self.owned_blocks_file()
        # 零 run：判定在无 run 拦截处 block
        self.run_cli("start", "t-zerorun", "goal", "--blocks", blocks,
                     "--repo", self.repo)
        before = self.state_bytes("t-zerorun")
        code, p = self.run_cli("finish", "t-zerorun", "complete",
                               "--repo", self.repo)
        self.assertEqual(code, 2)
        self.assertIn("task is not ready to complete", p["error"])
        self.assertIn("no workflow run", p["error"])
        self.assertEqual(self.state_bytes("t-zerorun"), before)
        # 已 launch 未验收：实施中放行（pass）→ 退出码 2、状态不变
        self.run_cli("start", "t-noval", "goal", "--blocks", blocks,
                     "--no-review", "--repo", self.repo)
        self.run_cli("launch", "t-noval", "run-1", "--repo", self.repo)
        code, p = self.run_cli("finish", "t-noval", "complete",
                               "--repo", self.repo)
        self.assertEqual(code, 2)
        self.assertIn("task is not ready to complete", p["error"])
        self.assertEqual(
            state.load_state(self.repo, "t-noval")["status"], "active")
        # 验收已过、final_review 任务无裁决：判定在终审缺失处 block
        self.run_cli("start", "t-noreview", "goal", "--blocks", blocks,
                     "--repo", self.repo)
        self.run_cli("launch", "t-noreview", "run-1", "--repo", self.repo)
        self.run_cli("validate", "t-noreview", "passed",
                     "--repo", self.repo)
        code, p = self.run_cli("finish", "t-noreview", "complete",
                               "--repo", self.repo)
        self.assertEqual(code, 2)
        self.assertIn("task is not ready to complete", p["error"])
        self.assertEqual(
            state.load_state(self.repo, "t-noreview")["status"], "active")

    def test_finish_armed_outputs_stop_instruction(self):
        # 完成判定通过的任务 finish complete：退出码 0 + 停泊中的计时
        # 器 → stop 指令（armed → stop，沿用现状规则）
        blocks = self.owned_blocks_file()
        self.run_cli("start", "t-1", "goal", "--blocks", blocks,
                     "--no-review", "--repo", self.repo)
        self.run_cli("launch", "t-1", "run-1", "--repo", self.repo)
        self.run_cli("validate", "t-1", "passed", "--repo", self.repo)
        self.run_cli("wake", "t-1", "--armed", "bg-task-77",
                     "--wake-at", "2026-09-01T11:05:00Z",
                     "--repo", self.repo)
        code, p = self.run_cli("finish", "t-1", "complete",
                               "--repo", self.repo)
        self.assertEqual(code, 0)
        self.assertEqual(p["status"], "completed")
        self.assertEqual(p["wake"],
                         {"action": "stop", "carrier_id": "bg-task-77"})

    def test_finish_invalid_word(self):
        self.blocks_file()
        self.run_cli("start", "t-1", "goal", "--blocks", "blocks.json",
                     "--repo", self.repo)
        code, p = self.run_cli("finish", "t-1", "pause", "--repo", self.repo)
        self.assertEqual(code, 2)
        self.assertIn("allowed values", p["error"])

    def test_finish_missing_task(self):
        code, p = self.run_cli("finish", "ghost", "complete",
                               "--repo", self.repo)
        self.assertEqual(code, 2)


class TestStatus(CliCase):

    def test_status_single_task_shape(self):
        self.blocks_file()
        self.run_cli("start", "t-1", "goal one", "--blocks", "blocks.json",
                     "--repo", self.repo)
        code, p = self.run_cli("status", "t-1", "--repo", self.repo)
        self.assertEqual(code, 0)
        self.assertEqual(
            sorted(p.keys()),
            ["assure", "blocks", "final_review", "fix_rounds", "goal",
             "resume", "review", "status", "task_id", "validation",
             "workflow_runs", "writer_guard"])
        self.assertEqual(p["task_id"], "t-1")
        self.assertEqual(p["blocks"], ["impl-a", "impl-b"])
        self.assertEqual(p["validation"],
                         {"status": None, "recorded_at": None})
        self.assertEqual(p["review"], {"verdict": None, "round": None})
        self.assertIsNone(p["writer_guard"])
        self.assertEqual(p["resume"]["mode"], "auto")

    def test_status_all_tasks_shape(self):
        self.blocks_file()
        self.run_cli("start", "t-2", "goal two", "--blocks", "blocks.json",
                     "--repo", self.repo)
        self.run_cli("start", "t-1", "goal one", "--blocks", "blocks.json",
                     "--repo", self.repo)
        code, p = self.run_cli("status", "--repo", self.repo)
        self.assertEqual(code, 0)
        self.assertEqual(
            sorted(p.keys()), ["config", "corrupt", "tasks",
                               "writer_guard"])
        self.assertEqual(
            [t["task_id"] for t in p["tasks"]], ["t-1", "t-2"])
        entry = p["tasks"][0]
        self.assertEqual(entry["goal"], "goal one")
        self.assertEqual(entry["status"], "active")
        # R1 §6：全量条目直接取 recovery.build_recovery_summary——含
        # 运行次数 / 验收与终审状态 / 续跑预算 / 下一步
        for key in ("runs", "validation_status", "review_verdict",
                    "review_round", "resume", "next_action"):
            self.assertIn(key, entry)
        self.assertEqual(entry["runs"], 0)
        self.assertIsNone(entry["validation_status"])
        self.assertIsNone(entry["review_verdict"])
        self.assertEqual(entry["resume"]["mode"], "auto")
        self.assertEqual(entry["next_action"],
                         recovery.NEXT_ACTION_IMPLEMENT)
        self.assertEqual(p["corrupt"], [])
        self.assertIsNone(p["writer_guard"])
        self.assertEqual(p["config"], config.load_config(self.repo))

    def test_status_all_includes_corrupt_dir(self):
        self.blocks_file()
        self.run_cli("start", "t-1", "goal", "--blocks", "blocks.json",
                     "--repo", self.repo)
        corrupt_dir = Path(self.repo) / ".glm-conductor" / "tasks" / "zzz-broken"
        corrupt_dir.mkdir(parents=True)
        (corrupt_dir / "state.json").write_text("{ broken", encoding="utf-8")
        code, p = self.run_cli("status", "--repo", self.repo)
        self.assertEqual(code, 0)
        self.assertEqual(p["corrupt"], ["zzz-broken"])

    def test_status_missing_task(self):
        code, p = self.run_cli("status", "ghost", "--repo", self.repo)
        self.assertEqual(code, 2)


class TestWake(CliCase):

    def test_wake_readonly_decision_leaves_task_state_unchanged(self):
        # 只读判定：不改动任务状态（任务 state.json 字节不变）；会刷新
        # 额度窗口缓存（resolve_window 写 quota-cache.json，不在断言面）
        self.blocks_file()
        self.run_cli("start", "t-1", "goal", "--blocks", "blocks.json",
                     "--repo", self.repo)
        before = self.state_bytes("t-1")
        code, p = self.run_cli("wake", "t-1", "--repo", self.repo)
        self.assertEqual(code, 0)
        self.assertEqual(p["action"], "resume_candidate")
        self.assertEqual(p["status"], "active")
        self.assertEqual(p["resume"]["mode"], "auto")
        # rearm：auto 且有预算 → arm_instruction 的 background 结果
        self.assertEqual(p["rearm"]["action"], "background")
        self.assertEqual(p["rearm"]["wake_at"], EXPECTED_WAKE_AT)
        self.assertTrue(p["rearm"]["command"].startswith("sleep "))
        self.assertEqual(self.state_bytes("t-1"), before)

    def test_wake_readonly_manual_noop(self):
        # 只读 wake（noop）：零写盘——任务 state.json 字节不变
        self.blocks_file()
        self.run_cli("start", "t-1", "goal", "--blocks", "blocks.json",
                     "--no-resume", "--repo", self.repo)
        before = self.state_bytes("t-1")
        code, p = self.run_cli("wake", "t-1", "--repo", self.repo)
        self.assertEqual(code, 0)
        self.assertEqual(p["action"], "noop")
        self.assertEqual(p["rearm"], {"action": "none", "reason": "manual"})
        self.assertEqual(self.state_bytes("t-1"), before)

    def test_wake_readonly_terminal_noop(self):
        # 块 Y §1：已终结（failed）的 auto 任务只读 wake → action 为
        # noop、rearm 为 none / terminal（旧行为给 manual /
        # budget_exhausted，都不对）；零写盘——任务 state.json 字节
        # 不变
        self.blocks_file()
        self.run_cli("start", "t-1", "goal", "--blocks", "blocks.json",
                     "--repo", self.repo)
        self.run_cli("finish", "t-1", "fail", "--repo", self.repo)
        before = self.state_bytes("t-1")
        code, p = self.run_cli("wake", "t-1", "--repo", self.repo)
        self.assertEqual(code, 0)
        self.assertEqual(p["action"], "noop")
        self.assertEqual(p["rearm"],
                         {"action": "none", "reason": "terminal"})
        self.assertEqual(self.state_bytes("t-1"), before)

    def test_wake_readonly_waiting_user_no_timer(self):
        # v3.1 q1 §2：waiting_user 任务的只读 wake 不给计时器——
        # rearm 为 none / waiting_user（旧行为可能给出 background 载体）
        self.blocks_file()
        self.run_cli("start", "t-1", "goal", "--blocks", "blocks.json",
                     "--repo", self.repo)
        self.run_cli("wake", "t-1", "--wait", "--repo", self.repo)
        before = self.state_bytes("t-1")
        code, p = self.run_cli("wake", "t-1", "--repo", self.repo)
        self.assertEqual(code, 0)
        self.assertEqual(p["action"], "waiting_user")
        self.assertEqual(p["rearm"],
                         {"action": "none", "reason": "waiting_user"})
        self.assertEqual(self.state_bytes("t-1"), before)

    def test_wake_armed_waiting_user_rejected(self):
        # v3.1 q1 §2：--armed 对 waiting_user 任务退出码 2 且状态不变
        self.blocks_file()
        self.run_cli("start", "t-1", "goal", "--blocks", "blocks.json",
                     "--repo", self.repo)
        self.run_cli("wake", "t-1", "--wait", "--repo", self.repo)
        before = self.state_bytes("t-1")
        code, p = self.run_cli("wake", "t-1", "--armed", "bg-task-1",
                               "--wake-at", "2026-09-01T11:05:00Z",
                               "--repo", self.repo)
        self.assertEqual(code, 2)
        self.assertIn("waiting_user", p["error"])
        self.assertIn("--resume", p["error"])
        self.assertEqual(self.state_bytes("t-1"), before)

    def test_wake_readonly_rearm_budget_exhausted(self):
        self.blocks_file()
        self.run_cli("start", "t-1", "goal", "--blocks", "blocks.json",
                     "--repo", self.repo)
        self.run_cli("wake", "t-1", "--resume", "--repo", self.repo)
        self.run_cli("wake", "t-1", "--resume", "--repo", self.repo)
        self.run_cli("wake", "t-1", "--resume", "--repo", self.repo)
        before = self.state_bytes("t-1")
        code, p = self.run_cli("wake", "t-1", "--repo", self.repo)
        self.assertEqual(code, 0)
        self.assertEqual(p["action"], "budget_exhausted")
        self.assertEqual(p["rearm"], {"action": "none",
                                      "reason": "budget_exhausted"})
        self.assertEqual(self.state_bytes("t-1"), before)

    def test_wake_wait_and_idempotent(self):
        self.blocks_file()
        self.run_cli("start", "t-1", "goal", "--blocks", "blocks.json",
                     "--repo", self.repo)
        code, p = self.run_cli("wake", "t-1", "--wait", "--repo", self.repo)
        self.assertEqual(code, 0)
        self.assertEqual(p, {"task_id": "t-1", "status": "waiting_user",
                             "wake": {"action": "none"}})
        code, p = self.run_cli("wake", "t-1", "--wait", "--repo", self.repo)
        self.assertEqual(code, 0)
        self.assertEqual(p["status"], "waiting_user")
        self.assertEqual(p["wake"], {"action": "none"})
        events = [e.get("event") for e in
                  journal.read_events(self.repo, "t-1")]
        self.assertEqual(events.count("waiting_user"), 1)

    def test_wake_wait_clears_armed_timer_reports_stop(self):
        # R1 §3：--wait 同时清掉计时中的载体并输出 stop 指令；盘上
        # wake_state 置 none（carrier_id 保留供追溯）；重复调用幂等
        self.blocks_file()
        self.run_cli("start", "t-1", "goal", "--blocks", "blocks.json",
                     "--repo", self.repo)
        self.run_cli("wake", "t-1", "--armed", "bg-task-77",
                     "--wake-at", "2026-09-01T11:05:00Z",
                     "--repo", self.repo)
        code, p = self.run_cli("wake", "t-1", "--wait", "--repo", self.repo)
        self.assertEqual(code, 0)
        self.assertEqual(p, {"task_id": "t-1", "status": "waiting_user",
                             "wake": {"action": "stop",
                                      "carrier_id": "bg-task-77"}})
        loaded = state.load_state(self.repo, "t-1")
        self.assertEqual(loaded["resume"]["wake_state"], "none")
        self.assertEqual(loaded["resume"]["carrier_id"], "bg-task-77")
        # 重复调用幂等：输出 {"action": "none"}
        code, p = self.run_cli("wake", "t-1", "--wait", "--repo", self.repo)
        self.assertEqual(code, 0)
        self.assertEqual(p["wake"], {"action": "none"})

    def test_wake_resume_counts_and_rearm(self):
        self.blocks_file()
        self.run_cli("start", "t-1", "goal", "--blocks", "blocks.json",
                     "--repo", self.repo)
        code, p = self.run_cli("wake", "t-1", "--resume",
                               "--repo", self.repo)
        self.assertEqual(code, 0)
        self.assertEqual(p["action"], "resume")
        self.assertEqual(p["count"], 1)
        self.assertEqual(p["max"], 3)
        self.assertEqual(p["status"], "active")
        self.assertEqual(p["rearm"]["action"], "background")
        self.assertEqual(p["rearm"]["wake_at"], EXPECTED_WAKE_AT)
        self.assertTrue(p["rearm"]["command"].startswith("sleep "))
        self.assertIn("wake t-1 --repo", p["rearm"]["message"])

    def test_wake_resume_budget_exhausted(self):
        # S1 §3：前三次 --resume 照常计数；第四次（active 的 auto 任务
        # 预算用完）停泊进 waiting_user、count 仍为 3、退出码 0
        self.blocks_file()
        self.run_cli("start", "t-1", "goal", "--blocks", "blocks.json",
                     "--repo", self.repo)
        for expected_count in (1, 2, 3):
            code, p = self.run_cli("wake", "t-1", "--resume",
                                   "--repo", self.repo)
            self.assertEqual(code, 0)
            self.assertEqual(p["action"], "resume")
            self.assertEqual(p["count"], expected_count)
            self.assertEqual(p["status"], "active")
        code, p = self.run_cli("wake", "t-1", "--resume",
                               "--repo", self.repo)
        self.assertEqual(code, 0)
        self.assertEqual(p["action"], "budget_exhausted")
        self.assertEqual(p["status"], "waiting_user")
        self.assertEqual(p["count"], 3)
        self.assertEqual(p["max"], 3)
        self.assertEqual(p["rearm"],
                         {"action": "none", "reason": "budget_exhausted"})
        self.assertNotIn("wake", p)
        self.assertEqual(
            state.load_state(self.repo, "t-1")["status"], "waiting_user")

    def test_wake_resume_budget_exhausted_armed_reports_stop(self):
        # 停泊前 wake_state == "armed" → 输出附带停计时器的 stop 指令
        # （计时中的载体在挂：三次 --resume 后重新武装，第四次停泊）
        self.blocks_file()
        self.run_cli("start", "t-1", "goal", "--blocks", "blocks.json",
                     "--repo", self.repo)
        self.run_cli("wake", "t-1", "--resume", "--repo", self.repo)
        self.run_cli("wake", "t-1", "--resume", "--repo", self.repo)
        self.run_cli("wake", "t-1", "--resume", "--repo", self.repo)
        self.run_cli("wake", "t-1", "--armed", "bg-task-77",
                     "--wake-at", "2026-09-01T11:05:00Z",
                     "--repo", self.repo)
        code, p = self.run_cli("wake", "t-1", "--resume",
                               "--repo", self.repo)
        self.assertEqual(code, 0)
        self.assertEqual(p["action"], "budget_exhausted")
        self.assertEqual(p["status"], "waiting_user")
        self.assertEqual(p["wake"],
                         {"action": "stop", "carrier_id": "bg-task-77"})
        loaded = state.load_state(self.repo, "t-1")
        self.assertEqual(loaded["resume"]["wake_state"], "none")
        self.assertEqual(loaded["resume"]["carrier_id"], "bg-task-77")

    def test_wake_resume_waiting_user_back_to_active(self):
        # R1 §1：waiting_user 任务的「继续」不消耗自动预算——count 不
        # 变、状态回 active、rearm 给出下一条后台睡眠指令
        self.blocks_file()
        self.run_cli("start", "t-1", "goal", "--blocks", "blocks.json",
                     "--repo", self.repo)
        self.run_cli("wake", "t-1", "--wait", "--repo", self.repo)
        code, p = self.run_cli("wake", "t-1", "--resume",
                               "--repo", self.repo)
        self.assertEqual(code, 0)
        self.assertEqual(p["status"], "active")
        self.assertEqual(p["count"], 0)
        self.assertEqual(p["max"], 3)
        self.assertEqual(p["rearm"]["action"], "background")
        self.assertEqual(p["rearm"]["wake_at"], EXPECTED_WAKE_AT)
        # 预算面在盘上未被消耗（后续三次自动续跑仍可用）
        loaded = state.load_state(self.repo, "t-1")
        self.assertEqual(loaded["resume"]["count"], 0)

    def test_wake_resume_broken_config_exit_2_no_count(self):
        # R1 §1 目标 1：配置加载先于一切写盘——ConfigError → 退出码 2
        # 且零落盘（count 不变）
        self.blocks_file()
        self.run_cli("start", "t-1", "goal", "--blocks", "blocks.json",
                     "--repo", self.repo)
        config_path = Path(self.repo, ".glm-conductor", "config.json")
        config_path.parent.mkdir(parents=True, exist_ok=True)
        config_path.write_text("{ broken", encoding="utf-8")
        before = self.state_bytes("t-1")
        code, p = self.run_cli("wake", "t-1", "--resume",
                               "--repo", self.repo)
        self.assertEqual(code, 2)
        self.assertIn("error", p)
        self.assertEqual(self.state_bytes("t-1"), before)
        self.assertEqual(
            state.load_state(self.repo, "t-1")["resume"]["count"], 0)

    def test_wake_resume_manual_no_count(self):
        self.blocks_file()
        self.run_cli("start", "t-1", "goal", "--blocks", "blocks.json",
                     "--no-resume", "--repo", self.repo)
        code, p = self.run_cli("wake", "t-1", "--resume",
                               "--repo", self.repo)
        self.assertEqual(code, 0)
        self.assertEqual(p["count"], 0)
        self.assertEqual(p["rearm"],
                         {"action": "none", "reason": "manual"})

    def test_wake_resume_terminal_rejected(self):
        self.blocks_file()
        self.run_cli("start", "t-1", "goal", "--blocks", "blocks.json",
                     "--repo", self.repo)
        self.run_cli("finish", "t-1", "fail", "--repo", self.repo)
        code, p = self.run_cli("wake", "t-1", "--resume",
                               "--repo", self.repo)
        self.assertEqual(code, 2)
        self.assertIn("terminal", p["error"])

    def test_wake_armed_registers_block(self):
        self.blocks_file()
        self.run_cli("start", "t-1", "goal", "--blocks", "blocks.json",
                     "--repo", self.repo)
        code, p = self.run_cli("wake", "t-1", "--armed", "bg-task-1",
                               "--wake-at", "2026-09-01T11:05:00Z",
                               "--repo", self.repo)
        self.assertEqual(code, 0)
        block = p["resume"]
        self.assertEqual(block["carrier_id"], "bg-task-1")
        self.assertEqual(block["wake_state"], "armed")

    def test_wake_armed_without_wake_at(self):
        self.blocks_file()
        self.run_cli("start", "t-1", "goal", "--blocks", "blocks.json",
                     "--repo", self.repo)
        code, p = self.run_cli("wake", "t-1", "--armed", "auto-1",
                               "--repo", self.repo)
        self.assertEqual(code, 2)
        self.assertIn("--wake-at", p["error"])

    def test_wake_wait_resume_together(self):
        self.blocks_file()
        self.run_cli("start", "t-1", "goal", "--blocks", "blocks.json",
                     "--repo", self.repo)
        code, p = self.run_cli("wake", "t-1", "--wait", "--resume",
                               "--repo", self.repo)
        self.assertEqual(code, 2)
        self.assertIn("mutually exclusive", p["error"])

    def test_wake_only_wake_at(self):
        self.blocks_file()
        self.run_cli("start", "t-1", "goal", "--blocks", "blocks.json",
                     "--repo", self.repo)
        code, p = self.run_cli("wake", "t-1", "--wake-at",
                               "2027-06-01T00:05:00Z", "--repo", self.repo)
        self.assertEqual(code, 2)
        self.assertIn("--armed", p["error"])


class TestConfig(CliCase):

    def test_config_list_without_file(self):
        code, p = self.run_cli("config", "list", "--repo", self.repo)
        self.assertEqual(code, 0)
        self.assertEqual(
            sorted(p.keys()), ["config", "file", "path", "scope"])
        self.assertEqual(p["scope"], "project")
        self.assertEqual(p["file"], None)
        self.assertEqual(p["config"], config.load_config(self.repo))

    def test_config_list_with_existing_file(self):
        self.write_json(Path(".glm-conductor") / "config.json",
                        {"max_resumes": 4})
        code, p = self.run_cli("config", "list", "--repo", self.repo)
        self.assertEqual(code, 0)
        self.assertEqual(p["file"], {"max_resumes": 4})
        self.assertEqual(p["config"]["max_resumes"], 4)

    def test_config_get_value_and_unknown_key(self):
        code, p = self.run_cli("config", "get", "worker_model",
                               "--repo", self.repo)
        self.assertEqual(code, 0)
        self.assertEqual(p["value"],
                         config.DEFAULTS["worker_model"])
        self.assertEqual(p["scope"], "project")
        code, p = self.run_cli("config", "get", "bogus_key",
                               "--repo", self.repo)
        self.assertEqual(code, 2)
        self.assertIn("not editable", p["error"])

    def test_config_set_number_and_string(self):
        code, p = self.run_cli("config", "set", "wake_grace_minutes",
                               "10", "--repo", self.repo)
        self.assertEqual(code, 0)
        self.assertEqual(p["value"], 10)
        self.assertEqual(
            config.load_config(self.repo)["wake_grace_minutes"], 10)
        code, p = self.run_cli("config", "set", "auto_approve_workflow",
                               '"path"', "--repo", self.repo)
        self.assertEqual(code, 0)
        self.assertEqual(p["value"], "path")
        self.assertEqual(
            config.load_config(self.repo)["auto_approve_workflow"],
            "path")

    def test_config_set_invalid_value_no_write(self):
        code, p = self.run_cli("config", "set", "max_resumes", "99",
                               "--repo", self.repo)
        self.assertEqual(code, 2)
        self.assertFalse(os.path.isfile(
            os.path.join(self.repo, ".glm-conductor", "config.json")))
        code, p = self.run_cli("config", "set", "auto_approve_workflow",
                               "true", "--repo", self.repo)
        self.assertEqual(code, 2)
        self.assertFalse(os.path.isfile(
            os.path.join(self.repo, ".glm-conductor", "config.json")))

    def test_config_set_file_format(self):
        code, _p = self.run_cli("config", "set", "max_resumes", "2",
                                "--repo", self.repo)
        self.assertEqual(code, 0)
        text = Path(self.repo, ".glm-conductor", "config.json").read_text(
            encoding="utf-8")
        self.assertTrue(text.endswith("\n"))
        self.assertIn('"max_resumes": 2', text)

    def test_config_set_corrupt_file_not_overwritten(self):
        target = Path(self.repo, ".glm-conductor")
        target.mkdir(parents=True, exist_ok=True)
        cfg_path = target / "config.json"
        cfg_path.write_text("{ broken", encoding="utf-8")
        code, p = self.run_cli("config", "set", "max_resumes", "2",
                               "--repo", self.repo)
        self.assertEqual(code, 2)
        self.assertEqual(cfg_path.read_text(encoding="utf-8"), "{ broken")

    def test_config_user_scope(self):
        home = os.environ[config.ENV_HOME]
        code, p = self.run_cli("config", "set", "max_resumes", "5",
                               "--user", "--repo", self.repo)
        self.assertEqual(code, 0)
        self.assertEqual(p["scope"], "user")
        self.assertTrue(os.path.isfile(
            os.path.join(home, "config.json")))
        self.assertEqual(p["config"]["max_resumes"], 5)
        # 项目级覆盖用户级
        code, p = self.run_cli("config", "set", "max_resumes", "7",
                               "--repo", self.repo)
        self.assertEqual(code, 0)
        code, p = self.run_cli("config", "get", "max_resumes",
                               "--repo", self.repo)
        self.assertEqual(code, 0)
        self.assertEqual(p["value"], 7)

    def test_config_unknown_subcommand(self):
        code, p = self.run_cli("config", "tail", "--repo", self.repo)
        self.assertEqual(code, 2)

    def test_config_set_peak_keys(self):
        # v3.1 q1 §5：config set 能写入跳高峰三键（JSON 解析取值）
        code, p = self.run_cli("config", "set", "skip_peak_hours",
                               "false", "--repo", self.repo)
        self.assertEqual(code, 0, p)
        self.assertIs(p["value"], False)
        code, p = self.run_cli("config", "set", "peak_days",
                               "[6, 7]", "--repo", self.repo)
        self.assertEqual(code, 0, p)
        self.assertEqual(p["value"], [6, 7])
        code, p = self.run_cli("config", "set", "peak_windows",
                               '[["09:00", "11:00"]]', "--repo", self.repo)
        self.assertEqual(code, 0, p)
        self.assertEqual(p["value"], [["09:00", "11:00"]])
        loaded = config.load_config(self.repo)
        self.assertIs(loaded["skip_peak_hours"], False)
        self.assertEqual(loaded["peak_days"], [6, 7])
        self.assertEqual(loaded["peak_windows"], [["09:00", "11:00"]])
        # 被拒绝的写盘前先取配置文件原始字节（零写盘断言用）
        cfg_path = config.project_config_path(self.repo)
        before = cfg_path.read_bytes()
        # 非法形状被 validate_config 拒绝、零写盘
        code, p = self.run_cli("config", "set", "peak_windows",
                               '[["9:00", "11:00"]]', "--repo", self.repo)
        self.assertEqual(code, 2)
        self.assertIn("peak_windows", p["error"])
        self.assertEqual(cfg_path.read_bytes(), before)


class TestDoctor(CliCase):

    def test_doctor_shape_and_checks(self):
        code, p = self.run_cli("doctor", "--repo", self.repo)
        self.assertEqual(code, 0)
        self.assertEqual(
            sorted(p.keys()), ["agent_overrides", "checks", "ok", "quota"])
        self.assertTrue(p["ok"])
        names = [c["name"] for c in p["checks"]]
        self.assertEqual(names, ["python", "plugin_root", "hooks_manifest",
                                 "config", "auto_approve", "ledger",
                                 "writer_guard", "quota",
                                 "agent_overrides"])
        self.assertEqual(p["quota"], FIXED_WINDOW)
        self.assertEqual(p["agent_overrides"], [])

    def test_doctor_agent_overrides_fixture(self):
        # fixture 描述 v3.1 现行 agent 面：glm-reviewer 与 v3.1 恢复
        # 的只读侦察员 conductor-scout 都在 agents/ 下（stale 均
        # false）；已退役的视觉角色 visual-implementer 的覆盖是遗留
        # 残留（stale 为 true——agents/ 下已无同名 .md）；非本插件的
        # 键（visual-judge）不产生条目。
        fixture = {
            "pluginAgentModelSelectionOverrides": {
                "plugin:other@market:visual-judge": {
                    "providerId": "account:p", "modelId": "m2"},
                "plugin:glm-conductor@glm-conductor:conductor-scout": {
                    "providerId": "account:p", "modelId": "m0",
                    "options": {"reasoningLevel": "max"}},
                "plugin:glm-conductor@glm-conductor:glm-reviewer": {
                    "providerId": "account:p", "modelId": "m3",
                    "options": {"reasoningLevel": "high"}},
                "plugin:glm-conductor@glm-conductor:visual-implementer": {
                    "providerId": "account:p", "modelId": "m4"},
            }}
        home = os.environ[config.ENV_HOME]
        self.write_json(Path(home) / "agents-state.json", fixture)
        code, p = self.run_cli("doctor", "--repo", self.repo)
        self.assertEqual(code, 0)
        entries = p["agent_overrides"]
        self.assertEqual(
            [e["agent"] for e in entries],
            ["conductor-scout", "glm-reviewer", "visual-implementer"])
        self.assertEqual(entries[0]["model"], "account:p/m0")
        self.assertEqual(entries[0]["reasoning_level"], "max")
        self.assertFalse(entries[0]["stale"])
        self.assertFalse(entries[1]["stale"])
        # 已退役的 visual-implementer：agents/ 下无同名 .md → stale
        self.assertTrue(entries[2]["stale"])
        names = [c["name"] for c in p["checks"]]
        self.assertIn("reviewer_override", names)
        override_check = [c for c in p["checks"]
                          if c["name"] == "reviewer_override"][0]
        self.assertEqual(override_check["status"], "warn")
        self.assertTrue(p["ok"])

    def test_doctor_config_failure_ok_false_exit_zero(self):
        target = Path(self.repo, ".glm-conductor")
        target.mkdir(parents=True, exist_ok=True)
        (target / "config.json").write_text("{ broken", encoding="utf-8")
        code, p = self.run_cli("doctor", "--repo", self.repo)
        self.assertEqual(code, 0)
        self.assertFalse(p["ok"])
        config_check = [c for c in p["checks"] if c["name"] == "config"][0]
        self.assertEqual(config_check["status"], "fail")

    def test_doctor_quota_peak_note_inside_window(self):
        # v3.1 q1 §5：高峰内（星期二 07:00Z = 15:00 UTC+8）quota detail
        # 末尾追加 peak 提示（结束时刻按 UTC+8 显示；时钟经 _utc_now
        # 注入固定）
        peak_now = datetime(2026, 9, 1, 7, 0, tzinfo=timezone.utc)
        with mock.patch.object(cli, "_utc_now", return_value=peak_now):
            code, p = self.run_cli("doctor", "--repo", self.repo)
        self.assertEqual(code, 0)
        quota_check = [c for c in p["checks"]
                       if c["name"] == "quota"][0]
        self.assertEqual(quota_check["status"], "ok")
        self.assertTrue(quota_check["detail"].endswith(
            "; peak hours until 18:00 (UTC+8), automatic resumes wait"))

    def test_doctor_quota_no_peak_note_outside_window(self):
        # 非高峰（星期二 10:00Z = 18:00 UTC+8，右端点不算窗口内）：
        # 现有输出不变
        outside_now = datetime(2026, 9, 1, 10, 0, tzinfo=timezone.utc)
        with mock.patch.object(cli, "_utc_now", return_value=outside_now):
            code, p = self.run_cli("doctor", "--repo", self.repo)
        self.assertEqual(code, 0)
        quota_check = [c for c in p["checks"]
                       if c["name"] == "quota"][0]
        self.assertNotIn("peak hours", quota_check["detail"])
        self.assertEqual(
            quota_check["detail"],
            "quota window status 'AVAILABLE' (remaining_percent 90.0)")

    def test_doctor_quota_peak_note_disabled_by_config(self):
        # skip_peak_hours false：即使在高峰内也不追加提示
        self.write_json(Path(".glm-conductor") / "config.json",
                        {"skip_peak_hours": False})
        peak_now = datetime(2026, 9, 1, 7, 0, tzinfo=timezone.utc)
        with mock.patch.object(cli, "_utc_now", return_value=peak_now):
            code, p = self.run_cli("doctor", "--repo", self.repo)
        self.assertEqual(code, 0)
        quota_check = [c for c in p["checks"]
                       if c["name"] == "quota"][0]
        self.assertNotIn("peak hours", quota_check["detail"])


class TestCommandsContract(CliCase):

    def test_unknown_command_exits_2_with_usage_on_stderr(self):
        code, p, err = self.run_cli_stderr("nope", "--repo", self.repo)
        self.assertEqual(code, 2)
        self.assertIn("error", p)
        self.assertIn("Usage:", err)
        self.assertIn("start <task_id>", err)

    def test_no_args_exits_2_with_usage_on_stderr(self):
        code, p, err = self.run_cli_stderr("--repo", self.repo)
        self.assertEqual(code, 2)
        self.assertIn("Usage:", err)

    def test_commands_tuple_exactly_ten_sorted(self):
        self.assertEqual(
            cli.COMMANDS,
            ("compile", "config", "doctor", "finish", "launch", "review",
             "start", "status", "validate", "wake"))
        self.assertEqual(len(cli.COMMANDS), 10)


if __name__ == "__main__":
    unittest.main()
