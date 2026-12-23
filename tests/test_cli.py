#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""runtime.cli v3.2 十三动词命令测试（合同 2.5 的 CLI 面）。

运行：
    cd <repo_root> && PYTHONUTF8=1 python3 -m unittest tests.test_cli -v

调用方式：进程内调用 cli.main([...]) + redirect_stdout 捕获。夹具用
tests/support_v32.py 的共享装置（临时 git 仓库、能过 validate_state
的冻结 policy / roles、批次生命周期正门一条龙）；GLM_CONDUCTOR_HOME
注入临时目录，绝不读真实用户配置；resolve_window 与 cli._utc_now 一
律注入固定观测 / 固定时钟（零网络）。

六小时上限量的是「唤醒时刻到额度重置的距离」（高峰推迟不计入），
推迟后的后台睡眠另有三十小时绝对上限——跳峰用例据此构造。

仅 Python 3.7 标准库。

v3.2.0 补救（p0-config-ceiling）覆盖：doctor 对 capped 非空记 warn
并点名被忽略的键（TestDoctor）；start 的显式参数仍是最后一层
（test_start_overrides_beat_project_ceiling）；config set 拒绝
auto_approve_workflow 的 null（TestConfig）。

v3.2.0 补救（p0-hooks-hardening，M10）覆盖：doctor 在
auto_approve_workflow 为 path / all（不查账本与信任清单的宽档）时
记 warn 并点名档位，conductor / off 保持 ok（TestDoctor）。

v3.2.0 补救（p1-fix-wake-budget）覆盖：wake --resume（带与不带
--carrier）在任何写盘之前核实 resume.count / resume.max 是普通
int——坏值（str / null / bool / 浮点）退出码 2、error 点名坏键与
任务、账本字节不变、零 journal 事件（TestWakeResumeBudgetGuard）。

v3.2.0 补救（p2-cli-robustness，M15 / L14 / M8 的 CLI 半边）覆盖：
compile 的 --kind 先于一切读写拒绝（零孤儿脚本零登记）、compile /
handoff --out 的父目录自动创建、wake --wait 对非 dict resume 块按
「无计时中载体」处理、_parse_checks 的退出码前缀为可选负号的 ASCII
数字、_parse_args 的 -- 终结符、_cmd_review 的补充载入不再顶替原
始拒绝、start / status / doctor / handoff 共用 _role_conflict_paths
的同一套观察路径、十一命令入口的 task_id 闸——compile 的任务 id 走
--task 旗标，在 _cmd_compile 入口过 _require_task_id 闸
（TestCliRobustness）。

v3.2.0 补救（p3-role-paths-worktree，M15 / M16）覆盖：--worktree 任务的
status / doctor / handoff 经 _role_observation_root 穿过 start 观察角色
的同一根（账本仓库的规范根，不是绑定到 worktree 的 repository.root）
——任务卡、status、doctor 与 handoff 四处一致；反例（文件只留在
worktree、主检出删副本）四处同样一致（TestCliRobustness）。cli.py 的三
处观察来源枚举改为代码实际顺序（工作区级 agent 文件 / 宿主覆盖 /
插件 frontmatter，M16 的代码半边）。

v3.3.0 清理（release-330-cleanup）覆盖：四个 --worktree 用例统一用
CliCase.drop_worktree 收尾（git worktree remove --force，失败吞掉），
套件跑完不再在系统临时目录留下 <repo 名>-conductor-t-<task id> 目录
（TestStart / TestCliRobustness）；新用例从 git 根的子目录启动任务：
账本在 --repo 给的目录下，任务卡与 status / doctor / handoff 经
_role_observation_root 的规范根观察同一份工作区级 agent 文件，四处
一致（TestCliRobustness）。
"""

import io
import json
import os
import shutil
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "plugins" / "glm-conductor"))
from tests import support_v32 as support  # noqa: E402
from runtime import cli, config, continuity, journal, messages, recovery, state, task  # noqa: E402
from runtime import writer_guard  # noqa: E402

# 固定时钟与固定 reset_at 配套（唤醒规划与真实时钟解耦）：FIXED_NOW
# （星期二 10:00Z = 18:00 UTC+8，恰在高峰窗口右端点外）→ RESET_AT
# +1 小时 → wake_at +5 分钟宽限；delay = 3900 s 在六小时上限内
FIXED_NOW = datetime(2026, 9, 1, 10, 0, 0, tzinfo=timezone.utc)
RESET_AT = "2026-09-01T11:00:00Z"
FIXED_WINDOW = {
    "status": "AVAILABLE",
    "remaining_percent": 90.0,
    "reset_at": RESET_AT,
    "source": "provider",
    "family": "zai",
}
# wake_at = reset + 缺省宽限 5 分钟
EXPECTED_WAKE_AT = "2026-09-01T11:05:00.000Z"

# 跳峰用例的配套时钟：星期二 07:00Z = 15:00 UTC+8（窗口内），reset
# 07:30Z + 5 分钟宽限 = 07:35Z（15:35 UTC+8）落在窗口内 → 推迟到
# 窗口结束 18:00 UTC+8 + 5 分钟宽限 = 10:05Z（18:05 UTC+8）
PEAK_NOW = datetime(2026, 9, 1, 7, 0, 0, tzinfo=timezone.utc)
PEAK_WINDOW = dict(FIXED_WINDOW, reset_at="2026-09-01T07:30:00Z")
EXPECTED_PEAK_WAKE_AT = "2026-09-01T10:05:00.000Z"

NODES = [
    {"id": "impl-a", "objective": "Implement A", "depends_on": [],
     "ownership": ["src/a/**"]},
    {"id": "impl-b", "objective": "Implement B", "depends_on": ["impl-a"],
     "ownership": ["src/b/**"]},
]


def patch_window(window=None):
    """resolve_window 的固定观测注入（零网络；固定 reset_at）。"""
    return mock.patch("runtime.quota.resolver.resolve_window",
                      return_value=dict(window or FIXED_WINDOW))


class CliCase(support.GitRepoCase):
    """GitRepoCase + env 驱动的用户配置隔离 + cwd 钉扎 + 固定窗口与时钟。"""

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
        # 进程内调用：CWD 钉在临时仓库根（相对块文件名与缺省 --repo
        # 都落在临时目录，绝不触碰真实仓库账本）
        original_cwd = os.getcwd()
        self.addCleanup(os.chdir, original_cwd)
        os.chdir(self.repo)
        # resolve_window 全夹具级 mock（固定 reset_at，零网络——任何
        # start / wake 的本块之前的行为测试不得发起真实观测）；固定时
        # 钟使 RESET_AT + 宽限的 delay 恒落在后台睡眠上限内
        window = patch_window()
        window.start()
        self.addCleanup(window.stop)
        clock = mock.patch.object(cli, "_utc_now", return_value=FIXED_NOW)
        clock.start()
        self.addCleanup(clock.stop)
        # 延续性闸与载体探针的夹具旁路（legacy 面）：遗留用例照测其它
        # 行为——延续性判定一律 off（无计时器可要求）、探针一律
        # unknown（零真实进程表查询）；新用例先调 real_gate() 放行真
        # 闸，再按需重新 patch 探针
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
        """停掉两个夹具补丁（若仍在）→ 返回探针补丁的目标名。

        测试先调本助手再按需重新 patch runtime.timer_probe.running；
        tearDown 对已停过的补丁是 no-op（旗标收口——对未启动的补丁
        再 stop 会炸）。"""
        if self._gate_live:
            self.gate_patch.stop()
            self.probe_patch.stop()
            self._gate_live = False
        return "runtime.timer_probe.running"

    def probe(self, answer):
        """real_gate() 之后按需重新 patch 探针 → 探针 mock（已启动并
        登记收尾，测试直接对它断言调用与否）。"""
        patcher = mock.patch("runtime.timer_probe.running",
                             return_value=answer)
        probe_mock = patcher.start()
        self.addCleanup(patcher.stop)
        return probe_mock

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
        try:
            payload = json.loads(buf.getvalue())
        except ValueError:
            payload = {"RAW": buf.getvalue()}
        return code, payload

    def run_cli_stderr(self, *args):
        """同 run_cli，另捕获 stderr → (code, payload, stderr 文本)。"""
        err = io.StringIO()
        buf = io.StringIO()
        with redirect_stdout(buf), redirect_stderr(err):
            code = cli.main(list(args))
        return code, json.loads(buf.getvalue()), err.getvalue()

    def write_json(self, rel, payload):
        """仓库相对路径写 JSON 文件，返回该相对路径名。"""
        path = Path(self.repo) / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(payload), encoding="utf-8")
        return rel

    def write_text(self, rel, content):
        """仓库相对路径写文本文件，返回该相对路径名（--spec 用例用）。"""
        path = Path(self.repo) / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
        return rel

    def blocks_file(self, name="src/a/blocks.json", nodes=None):
        """标准两节点块文件（放在 ownership 覆盖的路径下——验收与完
        成判定的越界检查会把仓库根的杂散文件判出界）。"""
        return self.write_json(name, {"nodes": NODES if nodes is None
                                      else nodes})

    def state_bytes(self, task_id):
        """任务 state.json 当前原始字节（零写盘断言用）。"""
        return state.state_path(self.repo, task_id).read_bytes()

    def gated_blocks(self):
        """带门命令的两节点块文件（gates 输出与任务卡行用）。"""
        return self.write_json("src/a/gated.json", {"nodes": [
            {"id": "impl-a", "objective": "Implement A",
             "depends_on": [], "ownership": ["src/a/**"],
             "gate": ["python3", "-m", "unittest", "tests.test_x"]},
            {"id": "impl-b", "objective": "Implement B",
             "depends_on": ["impl-a"], "ownership": ["src/b/**"],
             "gate": ["ruff", "check", "."]},
        ]})

    def setup_full(self, task_id, src="src/a", node_id="impl-a",
                   final_review=True):
        """CLI 正门一条龙：start → compile → reserve → launch →
        result(completed) → validate(passed)，返回批号。"""
        nodes = [{"id": node_id, "objective": "Implement",
                  "depends_on": [], "ownership": [src + "/**"]}]
        blocks = self.blocks_file(src + "/blocks.json", nodes)
        flags = [] if final_review else ["--no-review"]
        code, p = self.run_cli("start", task_id, "goal", "--blocks",
                               blocks, *flags, "--repo", self.repo)
        assert code == 0, p
        code, p = self.run_cli("compile", blocks, "--task", task_id,
                               "--repo", self.repo)
        assert code == 0, p
        batch = p["batch"]
        code, p = self.run_cli("reserve", task_id, "--batch", str(batch),
                               "--repo", self.repo)
        assert code == 0, p
        run_id = "run-" + task_id
        code, p = self.run_cli("launch", task_id, run_id, "--batch",
                               str(batch), "--repo", self.repo)
        assert code == 0, p
        # completed 的 run 必须登记块结果（B8 合同：passed 验收要求）
        result_blocks = self.write_json(
            src + "/result-blocks.json",
            {node_id: {"status": "complete", "gate": "passed"}})
        code, p = self.run_cli("result", task_id, "--batch", str(batch),
                               "--run", run_id, "--state", "completed",
                               "--source", "host_observed",
                               "--blocks", result_blocks,
                               "--repo", self.repo)
        assert code == 0, p
        code, p = self.run_cli("validate", task_id, "passed",
                               "--summary", "ok", "--repo", self.repo)
        assert code == 0, p
        return batch, run_id

    def drop_worktree(self, path):
        # 装置收尾：删掉本用例建的 worktree（run_git 失败不追问）——
        # worktree 建在夹具仓库旁边、夹具清不到，用例必须自清
        try:
            support.run_git(self.repo, "worktree", "remove",
                            "--force", str(path))
        except AssertionError:
            pass


class TestStart(CliCase):

    def test_start_success_shape(self):
        blocks = self.blocks_file()
        code, p = self.run_cli(
            "start", "t-1", "goal one", "--blocks", blocks,
            "--repo", self.repo)
        self.assertEqual(code, 0, p)
        self.assertEqual(
            sorted(p.keys()),
            ["blocks", "gates", "goal", "policy", "resume", "roles",
             "task_card", "task_id", "wake"])
        self.assertEqual(p["task_id"], "t-1")
        self.assertEqual(p["goal"], "goal one")
        self.assertEqual(p["blocks"], 2)
        self.assertEqual(p["gates"], [])
        self.assertEqual(
            sorted(p["policy"]),
            sorted(list(state.POLICY_KEYS) + ["sources"]))
        self.assertEqual(sorted(p["roles"]),
                         ["effective", "reviewer_model", "scout_model",
                          "sources", "worker_model"])
        self.assertEqual(p["resume"],
                         {"mode": "auto", "max": 3, "count": 0,
                          "carrier_id": None, "wake_at": None,
                          "armed_at": None, "wake_state": "none"})
        self.assertEqual(p["wake"]["action"], "background")
        self.assertEqual(p["wake"]["wake_at"], EXPECTED_WAKE_AT)
        self.assertEqual(p["wake"]["delay_seconds"], 3900)
        self.assertTrue(p["wake"]["command"].startswith("sleep 3900; echo "))
        self.assertIn("wake t-1 --resume --carrier", p["wake"]["message"])
        self.assertIn("--repo", p["wake"]["message"])
        loaded = state.load_state(self.repo, "t-1")
        self.assertEqual(loaded["policy"]["assure"], "standard")
        self.assertEqual(loaded["policy"]["sources"]["assure"], "default")
        self.assertEqual(loaded["roles"]["sources"]["worker"], "default")

    def test_start_policy_sources_task_override(self):
        # --assure / --max-resumes / --no-review 覆盖生效的键来源记
        # "task"，其余取配置层来源
        blocks = self.blocks_file()
        code, p = self.run_cli(
            "start", "t-1", "goal", "--blocks", blocks, "--assure",
            "strict", "--max-resumes", "5", "--repo", self.repo)
        self.assertEqual(code, 0, p)
        self.assertEqual(p["policy"]["assure"], "strict")
        self.assertEqual(p["policy"]["max_resumes"], 5)
        self.assertEqual(p["policy"]["sources"]["assure"], "task")
        self.assertEqual(p["policy"]["sources"]["max_resumes"], "task")
        self.assertEqual(p["policy"]["sources"]["final_review"], "default")
        loaded = state.load_state(self.repo, "t-1")
        self.assertEqual(loaded["policy"]["sources"]["assure"], "task")

    def test_start_overrides_beat_project_ceiling(self):
        # start 的显式参数是最后一层：不受项目文件天花板 / 地板限制
        # ——项目文件把 final_review 抬到 true，--no-review 仍能关掉
        self.write_json(Path(".glm-conductor") / "config.json",
                        {"final_review": True})
        result = config.load_config_with_sources(self.repo)
        policy = cli.effective_policy(result, {"final_review": False})
        self.assertIs(policy["final_review"], False)
        self.assertEqual(policy["sources"]["final_review"], "task")

    def test_start_roles_model_override(self):
        # --model 只覆盖 worker（主会话提交工作流时显式传 subagent_model）；
        # scout 生效定义来自插件 frontmatter（conductor-scout.md 钉了
        # model + thoughtLevel），reviewer 无定义 → unknown / default
        blocks = self.blocks_file()
        code, p = self.run_cli(
            "start", "t-1", "goal", "--blocks", blocks, "--model",
            "account:team-a/GLM-5.3-Flash", "--repo", self.repo)
        self.assertEqual(code, 0, p)
        self.assertEqual(p["roles"]["worker_model"],
                         "account:team-a/GLM-5.3-Flash")
        self.assertEqual(p["roles"]["effective"]["worker"],
                         "account:team-a/GLM-5.3-Flash")
        self.assertEqual(
            p["roles"]["effective"]["scout"],
            "account:bigmodel-individual-coding-plan/GLM-5.3-Flash")
        self.assertEqual(p["roles"]["sources"]["scout"], "frontmatter")
        self.assertEqual(p["roles"]["effective"]["reviewer"], "unknown")
        self.assertEqual(p["roles"]["sources"]["reviewer"], "default")
        self.assertEqual(p["roles"]["sources"]["worker"], "task")

    def test_start_workspace_agent_reviewer_source(self):
        # 工作区级 <repo>/.zcode/agents/glm-reviewer.md 存在 → reviewer
        # 生效按它（来源 workspace_agent），状态校验放行；任务卡
        # reviewer 行带该模型与来源，并带「只对文件创建之后启动的会话
        # 生效」的说明
        blocks = self.blocks_file()
        self.write_text(Path(".zcode") / "agents" / "glm-reviewer.md",
                        "---\nname: glm-reviewer\ndescription: workspace"
                        " fixture\nmodel: \"account:team-x/model-x\"\n"
                        "thoughtLevel: max\n---\n\nbody\n")
        code, p = self.run_cli(
            "start", "t-wsa", "goal", "--blocks", blocks, "--no-resume",
            "--repo", self.repo)
        self.assertEqual(code, 0, p)
        loaded = state.load_state(self.repo, "t-wsa")
        self.assertEqual(loaded["roles"]["sources"]["reviewer"],
                         "workspace_agent")
        self.assertEqual(loaded["roles"]["effective"]["reviewer"],
                         "account:team-x/model-x")
        self.assertEqual(p["roles"]["sources"]["reviewer"],
                         "workspace_agent")
        self.assertEqual(p["roles"]["effective"]["reviewer"],
                         "account:team-x/model-x")
        self.assertIn(
            "models: reviewer requested default -> effective"
            " account:team-x/model-x (workspace_agent)", p["task_card"])
        self.assertIn(
            "role reviewer: the workspace-level agent file only applies"
            " to sessions started after it was created", p["task_card"])

    def test_start_models_manifest_without_worker_model(self):
        blocks = self.blocks_file()
        self.write_json("models.json", ["account:other/model-1"])
        code, p = self.run_cli(
            "start", "t-1", "goal", "--blocks", blocks,
            "--models", "models.json", "--repo", self.repo)
        self.assertEqual(code, 2)
        self.assertIn("account:other/model-1", p["error"])

    def test_start_models_object_shape_ok(self):
        blocks = self.blocks_file()
        self.write_json("models.json", {
            "models": [
                "account:bigmodel-individual-coding-plan/GLM-5.3-Flash",
                {"id": "account:other/model-2"},
            ]})
        code, p = self.run_cli(
            "start", "t-1", "goal", "--blocks", blocks,
            "--models", "models.json", "--repo", self.repo)
        self.assertEqual(code, 0, p)
        self.assertEqual(p["wake"]["action"], "background")

    def test_start_strict_no_review_cross_constraint(self):
        blocks = self.blocks_file()
        code, p = self.run_cli(
            "start", "t-1", "goal", "--blocks", blocks,
            "--assure", "strict", "--no-review", "--repo", self.repo)
        self.assertEqual(code, 2)
        self.assertIn("final_review", p["error"])

    def test_start_no_resume_wake_none(self):
        blocks = self.blocks_file()
        code, p = self.run_cli(
            "start", "t-1", "goal", "--blocks", blocks,
            "--no-resume", "--repo", self.repo)
        self.assertEqual(code, 0)
        self.assertEqual(p["wake"], {"action": "none", "reason": "manual"})
        self.assertEqual(p["resume"]["mode"], "manual")

    def test_start_wake_paths_forward_slash(self):
        # 唤醒载体路径恒为正斜杠形态：Windows 反斜杠路径不加引号粘进
        # Git Bash 类 shell 会丢失分隔符
        blocks = self.blocks_file()
        code, p = self.run_cli(
            "start", "t-1", "goal", "--blocks", blocks,
            "--repo", self.repo)
        self.assertEqual(code, 0, p)
        self.assertEqual(p["wake"]["action"], "background")
        self.assertNotIn("\\", p["wake"]["command"])
        self.assertNotIn("\\", p["wake"]["message"])

    def test_start_wake_skips_peak_window(self):
        # 默认跳峰配置（skip_peak_hours 缺省 true）：start 的唤醒落在
        # 高峰窗口内即推迟到窗口结束 + 宽限，并带 skipped_peak
        blocks = self.blocks_file()
        with mock.patch.object(cli, "_utc_now", return_value=PEAK_NOW), \
                mock.patch("runtime.quota.resolver.resolve_window",
                           return_value=dict(PEAK_WINDOW)):
            code, p = self.run_cli(
                "start", "t-peak", "goal", "--blocks", blocks,
                "--repo", self.repo)
        self.assertEqual(code, 0, p)
        wake = p["wake"]
        self.assertEqual(wake["action"], "background")
        self.assertIs(wake["skipped_peak"], True)
        self.assertEqual(wake["wake_at"], EXPECTED_PEAK_WAKE_AT)
        self.assertEqual(wake["delay_seconds"], 11100)
        self.assertTrue(wake["command"].startswith("sleep 11100; echo "))

    def test_start_task_card_contents_and_line_limit(self):
        # 任务卡：目标 / 范围 / 验证命令（去重全给）/ 角色模型逐行 /
        # 策略 / 免确认档与信任状态 / 自动续跑 / 高风险授权逐项
        blocks = self.gated_blocks()
        code, p = self.run_cli(
            "start", "t-card", "ship the thing", "--blocks", blocks,
            "--repo", self.repo)
        self.assertEqual(code, 0, p)
        card = p["task_card"]
        lines = card.split("\n")
        self.assertEqual(lines[0], "## conductor task t-card")
        self.assertIn("goal: ship the thing", card)
        self.assertIn("blocks: 2 (impl-a, impl-b)", card)
        self.assertIn(
            "gates: python3 -m unittest tests.test_x | ruff check .", card)
        self.assertIn("assure: standard | final review: on | fix rounds: 2",
                      card)
        self.assertIn("workflow confirmation-free: conductor", card)
        self.assertIn(
            "first submit prompts once for confirmation", card)
        self.assertIn("auto resume: on (budget 3, first wake ", card)
        self.assertIn("enabled authorizations: real execution", card)
        # models 逐角色三行；gates 行紧跟 models 块（无冲突行时紧邻）
        model_indexes = [i for i, line in enumerate(lines)
                         if line.startswith("models: ")]
        self.assertEqual(len(model_indexes), 3)
        gates_index = [i for i, line in enumerate(lines)
                       if line.startswith("gates: ")]
        self.assertEqual(len(gates_index), 1)
        self.assertEqual(gates_index[0],
                         model_indexes[-1] + 1)
        self.assertIn(
            "models: reviewer requested default -> effective inherits"
            " the session model (not pinned) (default)", card)
        self.assertIn("models: scout requested default -> effective", card)

    def test_start_task_card_trusted_workspace(self):
        # 用户级信任清单包含本仓库 → 卡上的信任子句为已信任。信任的
        # 锚点是钩子比对的工作区目录：夹具显式把 ZCODE_PROJECT_DIR 钉
        # 在仓库上（不依赖「缺省回退 --repo」这一巧合）
        blocks = self.blocks_file()
        self.write_json(Path(".glm-conductor") / "config.json", {})
        with open(os.path.join(self.home, "config.json"), "w",
                  encoding="utf-8") as handle:
            json.dump({"trusted_workspaces": [self.repo]}, handle)
        with mock.patch.dict(os.environ,
                             {"ZCODE_PROJECT_DIR": self.repo}):
            code, p = self.run_cli(
                "start", "t-trust", "goal", "--blocks", blocks,
                "--repo", self.repo)
        self.assertEqual(code, 0, p)
        self.assertIn("workspace trusted", p["task_card"])
        self.assertNotIn("first submit prompts once", p["task_card"])

    def test_start_trust_anchors_to_workspace_dir_not_git_root(self):
        # 打开的工作区（ZCODE_PROJECT_DIR）与 --repo 不同时，信任按
        # 工作区目录判断：仓库已信任而工作区未信任 → 卡片如实报
        # not trusted yet（钩子比对的就是工作区目录）
        blocks = self.blocks_file()
        with open(os.path.join(self.home, "config.json"), "w",
                  encoding="utf-8") as handle:
            json.dump({"trusted_workspaces": [self.repo]}, handle)
        with mock.patch.dict(os.environ,
                             {"ZCODE_PROJECT_DIR": self.home}):
            code, p = self.run_cli(
                "start", "t-trust2", "goal", "--blocks", blocks,
                "--repo", self.repo)
        self.assertEqual(code, 0, p)
        self.assertIn("not trusted yet", p["task_card"])

    def test_start_trust_trusted_workspace_when_repo_elsewhere(self):
        # 反向：环境变量指向已信任的仓库、--repo 是别处（另一 git
        # 仓库）→ 卡片仍报 workspace trusted（锚点是环境变量指的工作
        # 区目录，不是 --repo 解析的 Git 根）
        blocks = self.blocks_file()
        other = os.path.join(self.home, "other-repo")
        os.makedirs(other)
        support.run_git(other, "init")
        support.run_git(other, "config", "user.email", "s@example.com")
        support.run_git(other, "config", "user.name", "S")
        with open(os.path.join(self.home, "config.json"), "w",
                  encoding="utf-8") as handle:
            json.dump({"trusted_workspaces": [self.repo]}, handle)
        with mock.patch.dict(os.environ,
                             {"ZCODE_PROJECT_DIR": self.repo}):
            code, p = self.run_cli(
                "start", "t-trust3", "goal", "--blocks", blocks,
                "--repo", other)
        self.assertEqual(code, 0, p)
        self.assertIn("workspace trusted", p["task_card"])

    def test_start_high_risk_authorizations_listed(self):
        # 高风险授权开启时逐项列出（git_push + allow_downloads）；
        # v3.2.0 补救（p0-config-ceiling）后授权六键以用户级为天花板，
        # 开启必须写在用户级文件——项目文件写 true 被忽略并记 capped
        # （tests/test_config.py 的 AuthorizationCeilingTests）
        blocks = self.blocks_file()
        with open(os.path.join(self.home, "config.json"), "w",
                  encoding="utf-8") as handle:
            json.dump({"git_push": True, "allow_downloads": True}, handle)
        code, p = self.run_cli(
            "start", "t-auth", "goal", "--blocks", blocks,
            "--repo", self.repo)
        self.assertEqual(code, 0, p)
        self.assertIn(
            "enabled authorizations: real execution, external downloads,"
            " git push", p["task_card"])

    def test_start_duplicate_task_id(self):
        blocks = self.blocks_file()
        code, _p = self.run_cli(
            "start", "t-1", "goal", "--blocks", blocks, "--repo", self.repo)
        self.assertEqual(code, 0)
        code, p = self.run_cli(
            "start", "t-1", "goal again", "--blocks", blocks,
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

    def test_start_spec_reference_missing_rejected_before_any_write(self):
        # 规格引用闸：objective 引用的 .glm-conductor/specs/... 不存在 →
        # 退出码 2，消息点名节点 id 与路径并给出两条出路；任何写盘之前
        # 拒绝（任务账本目录不创建、worktree 不建）
        blocks = self.write_json("src/a/blocks-missing-ref.json", {"nodes": [
            {"id": "impl-a", "objective": "Implement per"
             " .glm-conductor/specs/t-9/impl-a.md, word for word",
             "depends_on": [], "ownership": ["src/a/**"]},
        ]})
        code, p = self.run_cli(
            "start", "t-ref1", "goal", "--blocks", blocks, "--repo",
            self.repo)
        self.assertEqual(code, 2)
        self.assertIn("impl-a", p["error"])
        self.assertIn(".glm-conductor/specs/t-9/impl-a.md", p["error"])
        self.assertIn("does not exist", p["error"])
        self.assertIn("write the spec file first", p["error"])
        self.assertFalse(os.path.exists(
            os.path.join(self.repo, ".glm-conductor", "tasks", "t-ref1")))

    def test_start_spec_reference_existing_file_passes(self):
        # 规格文件存在 → 放行（任务正常创建）
        self.write_text(".glm-conductor/specs/t-ref2/impl-a.md",
                        "impl-a spec\n")
        blocks = self.write_json("src/a/blocks-ok-ref.json", {"nodes": [
            {"id": "impl-a", "objective": "Implement per"
             " .glm-conductor/specs/t-ref2/impl-a.md",
             "depends_on": [], "ownership": ["src/a/**"]},
        ]})
        code, p = self.run_cli(
            "start", "t-ref2", "goal", "--blocks", blocks, "--repo",
            self.repo)
        self.assertEqual(code, 0, p)
        self.assertEqual(state.load_state(self.repo, "t-ref2")["status"],
                         "active")

    def test_start_no_spec_reference_passes(self):
        # objective 不含 .glm-conductor/specs/... 引用 → 不受影响
        blocks = self.blocks_file()
        code, p = self.run_cli(
            "start", "t-ref3", "goal", "--blocks", blocks, "--repo",
            self.repo)
        self.assertEqual(code, 0, p)

    def test_start_missing_blocks_flag(self):
        code, p = self.run_cli("start", "t-1", "goal", "--repo", self.repo)
        self.assertEqual(code, 2)
        self.assertIn("error", p)

    def test_start_spec_flag_rejected_as_unknown(self):
        # --spec 已落地：可读的规格文件与它的 Git 对象号一起进 journal
        blocks = self.blocks_file()
        spec = self.write_text("docs/spec.md", "goal spec\n")
        code, p = self.run_cli(
            "start", "t-spec", "goal", "--blocks", blocks, "--spec", spec,
            "--repo", self.repo)
        self.assertEqual(code, 0, p)
        events = journal.read_events(self.repo, "t-spec")
        started = [e for e in events
                   if e.get("event") == "task_started"]
        self.assertEqual(len(started), 1)
        self.assertEqual(started[0]["spec_path"], "docs/spec.md")
        # spec_blob = git hash-object（无 -w）的对象号（装置自取对账）
        expected_blob = support.run_git(
            self.repo, "hash-object", "docs/spec.md").strip()
        self.assertEqual(started[0]["spec_blob"], expected_blob)

    def test_start_spec_unreadable_rejected(self):
        # 文件不可读 → CLI_START_SPEC_UNREADABLE，退出码 2
        blocks = self.blocks_file()
        code, p = self.run_cli(
            "start", "t-1", "goal", "--blocks", blocks, "--spec",
            "no-such-spec.md", "--repo", self.repo)
        self.assertEqual(code, 2)
        self.assertIn("cannot read the spec file", p["error"])

    def test_start_spec_outside_repo_records_absolute_path(self):
        # 文件在仓库外 → journal 记绝对路径的正斜杠形式
        blocks = self.blocks_file()
        outside = Path(self.home) / "outside-spec.md"
        outside.write_text("outer spec\n", encoding="utf-8")
        code, p = self.run_cli(
            "start", "t-out", "goal", "--blocks", blocks, "--spec",
            str(outside), "--repo", self.repo)
        self.assertEqual(code, 0, p)
        started = [e for e in journal.read_events(self.repo, "t-out")
                   if e.get("event") == "task_started"]
        self.assertEqual(started[0]["spec_path"],
                         outside.as_posix())

    def test_start_spec_required_enforced(self):
        # 冻结策略 spec_required 为真：不给 --spec 拒绝，给了则通过
        blocks = self.blocks_file()
        self.write_json(Path(".glm-conductor") / "config.json",
                        {"spec_required": True})
        code, p = self.run_cli(
            "start", "t-req", "goal", "--blocks", blocks,
            "--repo", self.repo)
        self.assertEqual(code, 2)
        self.assertIn("spec_required is true", p["error"])
        spec = self.write_text("spec.md", "content\n")
        code, p = self.run_cli(
            "start", "t-req", "goal", "--blocks", blocks, "--spec", spec,
            "--repo", self.repo)
        self.assertEqual(code, 0, p)

    def test_start_worktree_creates_and_survives_finish(self):
        # --worktree 建立独立工作区（create-only）；status 显示它；
        # finish 之后 worktree 仍在（没有任何自动清理入口）
        blocks = self.blocks_file()
        code, p = self.run_cli(
            "start", "t-wt", "goal", "--blocks", blocks, "--worktree",
            "--repo", self.repo)
        self.assertEqual(code, 0, p)
        expected_dir = (Path(self.repo).name + "-conductor-t-wt")
        expected_path = (Path(self.repo).parent / expected_dir)
        self.assertTrue(expected_path.is_dir())
        st = state.load_state(self.repo, "t-wt")
        self.addCleanup(self.drop_worktree, st["repository"]["root"])
        self.assertEqual(st["repository"]["root"], str(expected_path))
        self.assertEqual(st["repository"]["worktree"]["branch"],
                         "conductor/t-wt")
        self.assertEqual(st["repository"]["worktree"]["path"],
                         Path(expected_path).as_posix())
        code, p = self.run_cli("status", "t-wt", "--repo", self.repo)
        self.assertEqual(code, 0, p)
        self.assertEqual(p["worktree"]["branch"], "conductor/t-wt")
        # finish 之后 worktree 仍在（create-only：无自动清理）
        code, p = self.run_cli("finish", "t-wt", "cancel",
                               "--repo", self.repo)
        self.assertEqual(code, 0, p)
        self.assertTrue(expected_path.is_dir())

    def test_start_worktree_compile_repository_points_at_worktree(self):
        # compile 的 task_context.repository 取任务冻结的 repository.root
        # （worktree 任务即 worktree 路径；编译产物注释里点名）
        blocks = self.blocks_file()
        code, p = self.run_cli(
            "start", "t-wtc", "goal", "--blocks", blocks, "--worktree",
            "--repo", self.repo)
        self.assertEqual(code, 0, p)
        code, p = self.run_cli("compile", blocks, "--task", "t-wtc",
                               "--repo", self.repo)
        self.assertEqual(code, 0, p)
        source = Path(p["out"]).read_text(encoding="utf-8")
        st = state.load_state(self.repo, "t-wtc")
        self.addCleanup(self.drop_worktree, st["repository"]["root"])
        self.assertIn("// repository: %s" % st["repository"]["root"],
                      source)

    def test_start_card_models_spec_worktree_lines(self):
        # 任务卡：models 逐角色行（requested -> effective (来源)）；
        # 冲突说明紧随其后；spec / worktree 行按需出现
        blocks = self.blocks_file()
        self.write_json(Path(".glm-conductor") / "config.json",
                        {"scout_model": "account:team-x/model-x"})
        code, p = self.run_cli(
            "start", "t-card2", "ship it", "--blocks", blocks,
            "--spec", self.write_text("spec.md", "content\n"),
            "--worktree", "--repo", self.repo)
        self.assertEqual(code, 0, p)
        card = p["task_card"]
        self.assertIn(
            "models: worker requested "
            "account:bigmodel-individual-coding-plan/GLM-5.3-Flash$max"
            " -> effective "
            "account:bigmodel-individual-coding-plan/GLM-5.3-Flash$max"
            " (default)", card)
        self.assertIn("models: scout requested account:team-x/model-x",
                      card)
        self.assertIn(
            "models: reviewer requested default -> effective inherits"
            " the session model (not pinned) (default)", card)
        self.assertIn("conflict: role scout: requested model"
                      " account:team-x/model-x", card)
        self.assertIn("spec: spec.md", card)
        st = state.load_state(self.repo, "t-card2")
        self.addCleanup(self.drop_worktree, st["repository"]["root"])
        wt_path = st["repository"]["worktree"]["path"]
        self.assertIn("worktree: %s (conductor/t-card2)" % wt_path, card)

    def test_start_worktree_leak_reported_not_deleted(self):
        # 创建成功而启动失败 → 如实报告残留的 worktree（消息给出
        # git worktree list 与手动清理办法），绝不自动删除
        blocks = self.blocks_file()
        with mock.patch("runtime.task.start_task",
                        side_effect=ValueError("boom")):
            code, p = self.run_cli(
                "start", "t-leak", "goal", "--blocks", blocks,
                "--worktree", "--repo", self.repo)
        self.assertEqual(code, 2)
        self.assertIn("worktree remains on disk", p["error"])
        self.assertIn("git worktree list", p["error"])
        expected = Path(self.repo).parent / (
            Path(self.repo).name + "-conductor-t-leak")
        self.assertTrue(expected.is_dir())
        self.addCleanup(support.run_git, self.repo, "worktree", "remove",
                        str(expected), "--force")

    def test_doctor_roles_check_warns_on_unobservable(self):
        # doctor 的 roles 检查：冻结 roles 有「无法观察」说明 → warn，
        # 且顶层 ok 仍为 true（warn 不是 fail）
        blocks = self.blocks_file()
        self.write_json(Path(".glm-conductor") / "config.json",
                        {"reviewer_model": "account:other/m-1"})
        code, p = self.run_cli(
            "start", "t-doc", "goal", "--blocks", blocks,
            "--repo", self.repo)
        self.assertEqual(code, 0, p)
        code, p = self.run_cli("doctor", "--repo", self.repo)
        self.assertEqual(code, 0)
        roles_check = [c for c in p["checks"] if c["name"] == "roles"][0]
        self.assertEqual(roles_check["status"], "warn")
        self.assertIn("task t-doc: role reviewer", roles_check["detail"])
        self.assertTrue(p["ok"])


class TestCompile(CliCase):

    def test_compile_registers_batch_and_output_keys(self):
        blocks = self.blocks_file()
        self.run_cli("start", "t-1", "goal", "--blocks", blocks,
                     "--repo", self.repo)
        code, p = self.run_cli("compile", blocks, "--task", "t-1",
                               "--repo", self.repo)
        self.assertEqual(code, 0, p)
        self.assertEqual(
            sorted(p.keys()),
            ["batch", "blocks", "depends_on_batches", "gates", "kind",
             "max_gate_attempts", "nodes", "ok", "out", "restrictions",
             "stages", "stale_downstream", "task_id"])
        self.assertTrue(p["ok"])
        self.assertEqual(p["batch"], 1)
        self.assertEqual(p["kind"], "implement")
        self.assertEqual(p["blocks"], ["impl-a", "impl-b"])
        self.assertEqual(p["stages"], 2)
        self.assertEqual(p["nodes"], 2)
        self.assertEqual(p["gates"], [])
        self.assertEqual(p["depends_on_batches"], [])
        self.assertEqual(p["stale_downstream"], [])
        self.assertTrue(os.path.isabs(p["out"]))
        self.assertNotIn("\\", p["out"])
        self.assertTrue(p["out"].endswith("workflow-t-1-1.ts"))
        loaded = state.load_state(self.repo, "t-1")
        self.assertEqual(len(loaded["batches"]), 1)
        record = loaded["batches"][0]
        self.assertEqual(record["batch"], 1)
        self.assertEqual(record["kind"], "implement")
        self.assertEqual(record["blocks"], ["impl-a", "impl-b"])
        self.assertEqual(record["script"], p["out"])
        self.assertEqual(record["reservation"], "none")
        self.assertEqual(record["submit"], "not_submitted")
        self.assertIsNone(record["run"])
        events = [e.get("event") for e in
                  journal.read_events(self.repo, "t-1")]
        self.assertIn("batch_compiled", events)

    def test_compile_kind_fix_recorded(self):
        blocks = self.blocks_file()
        self.run_cli("start", "t-1", "goal", "--blocks", blocks,
                     "--repo", self.repo)
        code, p = self.run_cli("compile", blocks, "--task", "t-1",
                               "--kind", "fix", "--repo", self.repo)
        self.assertEqual(code, 0, p)
        self.assertEqual(p["kind"], "fix")
        loaded = state.load_state(self.repo, "t-1")
        self.assertEqual(loaded["batches"][0]["kind"], "fix")

    def test_compile_cycle_rejected_zero_disk_write(self):
        blocks = self.blocks_file()
        self.run_cli("start", "t-1", "goal", "--blocks", blocks,
                     "--repo", self.repo)
        before = self.state_bytes("t-1")
        self.write_json("src/a/cycle.json", {"nodes": [
            {"id": "impl-x", "objective": "X", "depends_on": ["impl-y"],
             "ownership": ["src/x/**"]},
            {"id": "impl-y", "objective": "Y", "depends_on": ["impl-x"],
             "ownership": ["src/y/**"]}]})
        code, p = self.run_cli(
            "compile", "src/a/cycle.json", "--task", "t-1",
            "--repo", self.repo)
        self.assertEqual(code, 2)
        self.assertEqual(self.state_bytes("t-1"), before)
        self.assertFalse(os.path.isfile(
            os.path.join(self.repo, ".glm-conductor",
                         "workflow-t-1-1.ts")))

    def test_compile_task_missing(self):
        blocks = self.blocks_file()
        code, p = self.run_cli(
            "compile", blocks, "--task", "ghost", "--repo", self.repo)
        self.assertEqual(code, 2)
        self.assertIn("does not exist", p["error"])

    def test_compile_bad_file(self):
        with open(os.path.join(self.repo, "bad.json"), "w",
                  encoding="utf-8") as fh:
            fh.write("{ broken")
        code, p = self.run_cli(
            "compile", "bad.json", "--task", "t-1", "--repo", self.repo)
        self.assertEqual(code, 2)

    def test_compile_task_flag_required(self):
        blocks = self.blocks_file()
        code, p = self.run_cli(
            "compile", blocks, "--repo", self.repo)
        self.assertEqual(code, 2)

    def test_compile_empty_blocks_rejected(self):
        blocks = self.blocks_file()
        self.run_cli("start", "t-1", "goal", "--blocks", blocks,
                     "--repo", self.repo)
        before = self.state_bytes("t-1")
        self.write_json("src/a/empty.json", {"nodes": []})
        code, p = self.run_cli(
            "compile", "src/a/empty.json", "--task", "t-1",
            "--repo", self.repo)
        self.assertEqual(code, 2)
        self.assertEqual(self.state_bytes("t-1"), before)

    def test_compile_cross_batch_dependency_success_prunes(self):
        # 跨批依赖：依赖块在早批成功交付 → 允许剪枝；depends_on_batches
        # 记录来源批号；剪掉的依赖不进子图（生成源不含其结果键）
        first = self.blocks_file("src/a/first.json", [NODES[0]])
        second = self.write_json("src/b/second.json",
                                 {"nodes": [NODES[1]]})
        self.run_cli("start", "t-x", "goal", "--blocks", first,
                     "--repo", self.repo)
        self.run_cli("compile", first, "--task", "t-x", "--repo", self.repo)
        self.run_cli("reserve", "t-x", "--batch", "1", "--repo", self.repo)
        self.run_cli("launch", "t-x", "run-1", "--batch", "1",
                     "--repo", self.repo)
        rb1 = self.write_json(
            "src/a/rb1.json",
            {"impl-a": {"status": "complete", "gate": "passed"}})
        code, p = self.run_cli(
            "result", "t-x", "--batch", "1", "--run", "run-1",
            "--state", "completed", "--source", "host_observed",
            "--blocks", rb1, "--repo", self.repo)
        self.assertEqual(code, 0, p)
        code, p = self.run_cli("compile", second, "--task", "t-x",
                               "--repo", self.repo)
        self.assertEqual(code, 0, p)
        self.assertEqual(p["depends_on_batches"], [1])
        self.assertEqual(p["stale_downstream"], [])
        self.assertEqual(p["nodes"], 1)
        self.assertEqual(p["blocks"], ["impl-b"])
        text = Path(self.repo, p["out"]).read_text(encoding="utf-8")
        self.assertIn('allResults["impl-b"]', text)
        self.assertNotIn('allResults["impl-a"]', text)
        loaded = state.load_state(self.repo, "t-x")
        self.assertEqual(loaded["batches"][1]["depends_on_batches"], [1])

    def test_compile_cross_batch_dependency_unsatisfied_rejected(self):
        # 跨批依赖无既有成功事实（从未交付）→ 退出码 2，点名本块、依
        # 赖块与其当前结果，并给出两条出路
        first = self.blocks_file("src/a/first.json", [NODES[0]])
        second = self.write_json("src/b/second.json",
                                 {"nodes": [NODES[1]]})
        self.run_cli("start", "t-y", "goal", "--blocks", first,
                     "--repo", self.repo)
        self.run_cli("compile", first, "--task", "t-y", "--repo", self.repo)
        code, p = self.run_cli("compile", second, "--task", "t-y",
                               "--repo", self.repo)
        self.assertEqual(code, 2)
        self.assertIn("impl-b", p["error"])
        self.assertIn("impl-a", p["error"])
        self.assertIn("status=None gate=None", p["error"])
        self.assertIn("Either include", p["error"])
        # 交付失败 / 部分成功同样拒绝（点名当前结果）
        for status, gate in (("failed", "failed"), ("partial", "failed")):
            task_id = "t-y-" + status
            self.run_cli("start", task_id, "goal", "--blocks", first,
                         "--repo", self.repo)
            self.run_cli("compile", first, "--task", task_id,
                         "--repo", self.repo)
            self.run_cli("reserve", task_id, "--batch", "1",
                         "--repo", self.repo)
            self.run_cli("launch", task_id, "run-1", "--batch", "1",
                         "--repo", self.repo)
            rb = self.write_json(
                "src/a/rb-%s.json" % status,
                {"impl-a": {"status": status, "gate": gate}})
            code, p = self.run_cli(
                "result", task_id, "--batch", "1", "--run", "run-1",
                "--state", "completed", "--source", "host_observed",
                "--blocks", rb, "--repo", self.repo)
            self.assertEqual(code, 0, p)
            code, p = self.run_cli("compile", second, "--task", task_id,
                                   "--repo", self.repo)
            self.assertEqual(code, 2)
            self.assertIn("status=%s gate=%s" % (status, gate), p["error"])
            # 收尾：释放本任务持有的写者守卫（同一仓库同时只有一个任
            # 务持预约），避免影响下一轮
            code, p = self.run_cli("finish", task_id, "cancel",
                                   "--repo", self.repo)
            self.assertEqual(code, 0, p)

    def test_compile_output_lists_stale_downstream(self):
        # compile 输出带 stale_downstream 提示（不拒绝）：批 1 两块交付
        # 成功后批 2 只重交上游 impl-a → impl-b 的旧结果不再算数
        blocks = self.blocks_file()
        self.run_cli("start", "t-s", "goal", "--blocks", blocks,
                     "--repo", self.repo)
        self.run_cli("compile", blocks, "--task", "t-s", "--repo", self.repo)
        self.run_cli("reserve", "t-s", "--batch", "1", "--repo", self.repo)
        self.run_cli("launch", "t-s", "run-1", "--batch", "1",
                     "--repo", self.repo)
        rb = self.write_json("src/a/rb.json", {
            "impl-a": {"status": "complete", "gate": "passed"},
            "impl-b": {"status": "complete", "gate": "passed"}})
        code, p = self.run_cli(
            "result", "t-s", "--batch", "1", "--run", "run-1",
            "--state", "completed", "--source", "host_observed",
            "--blocks", rb, "--repo", self.repo)
        self.assertEqual(code, 0, p)
        upstream = self.write_json("src/a/upstream.json",
                                   {"nodes": [NODES[0]]})
        code, p = self.run_cli("compile", upstream, "--task", "t-s",
                               "--repo", self.repo)
        self.assertEqual(code, 0, p)
        self.assertEqual(p["stale_downstream"], ["impl-a -> impl-b"])
        # 只是提示：批次照常登记
        loaded = state.load_state(self.repo, "t-s")
        self.assertEqual([b["batch"] for b in loaded["batches"]], [1, 2])


class TestReserve(CliCase):

    def test_reserve_success_shape_and_guard(self):
        blocks = self.blocks_file()
        self.run_cli("start", "t-1", "goal", "--blocks", blocks,
                     "--repo", self.repo)
        self.run_cli("compile", blocks, "--task", "t-1",
                     "--repo", self.repo)
        code, p = self.run_cli("reserve", "t-1", "--batch", "1",
                               "--repo", self.repo)
        self.assertEqual(code, 0, p)
        self.assertEqual(
            sorted(p.keys()),
            ["batch", "continuity", "reservation", "submit", "task_id",
             "writer_guard"])
        self.assertEqual(p["reservation"], "reserved")
        self.assertEqual(p["submit"], "not_submitted")
        self.assertEqual(p["writer_guard"]["task_id"], "t-1")
        loaded = state.load_state(self.repo, "t-1")
        self.assertEqual(loaded["batches"][0]["reservation"], "reserved")

    def test_reserve_batch_flag_required(self):
        blocks = self.blocks_file()
        self.run_cli("start", "t-1", "goal", "--blocks", blocks,
                     "--repo", self.repo)
        self.run_cli("compile", blocks, "--task", "t-1",
                     "--repo", self.repo)
        code, p = self.run_cli("reserve", "t-1", "--repo", self.repo)
        self.assertEqual(code, 2)
        self.assertIn("--batch", p["error"])

    def test_reserve_batch_invalid(self):
        blocks = self.blocks_file()
        self.run_cli("start", "t-1", "goal", "--blocks", blocks,
                     "--repo", self.repo)
        code, p = self.run_cli("reserve", "t-1", "--batch", "abc",
                               "--repo", self.repo)
        self.assertEqual(code, 2)

    def test_launch_requires_reserved_batch(self):
        # reserve → launch 顺序强制：未预约不能 launch，退出码 2
        blocks = self.blocks_file()
        self.run_cli("start", "t-1", "goal", "--blocks", blocks,
                     "--repo", self.repo)
        self.run_cli("compile", blocks, "--task", "t-1",
                     "--repo", self.repo)
        code, p = self.run_cli("launch", "t-1", "run-1", "--batch", "1",
                               "--repo", self.repo)
        self.assertEqual(code, 2)
        self.assertIn("reserve", p["error"])
        loaded = state.load_state(self.repo, "t-1")
        self.assertIsNone(loaded["batches"][0]["run"])

    def test_reserve_release_flag(self):
        blocks = self.blocks_file()
        self.run_cli("start", "t-1", "goal", "--blocks", blocks,
                     "--repo", self.repo)
        self.run_cli("compile", blocks, "--task", "t-1",
                     "--repo", self.repo)
        self.run_cli("reserve", "t-1", "--batch", "1", "--repo", self.repo)
        code, p = self.run_cli("reserve", "t-1", "--batch", "1",
                               "--release", "--repo", self.repo)
        self.assertEqual(code, 0, p)
        self.assertEqual(sorted(p.keys()),
                         ["batch", "reservation", "task_id"])
        self.assertEqual(p["reservation"], "released")
        loaded = state.load_state(self.repo, "t-1")
        self.assertEqual(loaded["batches"][0]["reservation"], "released")
        # 释放后可再次 reserve（任务保持可重试）
        code, p = self.run_cli("reserve", "t-1", "--batch", "1",
                               "--repo", self.repo)
        self.assertEqual(code, 0, p)
        self.assertEqual(p["reservation"], "reserved")

    def test_reserve_unknown_flag_keeps_reservation(self):
        blocks = self.blocks_file()
        self.run_cli("start", "t-1", "goal", "--blocks", blocks,
                     "--repo", self.repo)
        self.run_cli("compile", blocks, "--task", "t-1",
                     "--repo", self.repo)
        self.run_cli("reserve", "t-1", "--batch", "1", "--repo", self.repo)
        code, p = self.run_cli("reserve", "t-1", "--batch", "1",
                               "--unknown", "--repo", self.repo)
        self.assertEqual(code, 0, p)
        self.assertEqual(sorted(p.keys()),
                         ["batch", "reservation", "submit", "task_id"])
        self.assertEqual(p["submit"], "unknown")
        self.assertEqual(p["reservation"], "reserved")
        loaded = state.load_state(self.repo, "t-1")
        self.assertEqual(loaded["batches"][0]["submit"], "unknown")
        self.assertEqual(loaded["batches"][0]["reservation"], "reserved")

    def test_reserve_release_and_unknown_together_rejected(self):
        blocks = self.blocks_file()
        self.run_cli("start", "t-1", "goal", "--blocks", blocks,
                     "--repo", self.repo)
        self.run_cli("compile", blocks, "--task", "t-1",
                     "--repo", self.repo)
        code, p = self.run_cli("reserve", "t-1", "--batch", "1",
                               "--release", "--unknown",
                               "--repo", self.repo)
        self.assertEqual(code, 2)
        self.assertIn("error", p)

    def test_reserve_rejected_flag_records_refused_submission(self):
        # 被拒绝的提交有账可记：--rejected 登记提交结局 rejected 并按
        # 释放逻辑释放预约；journal 的 batch_reserved 事件带
        # submit: "rejected"；结果不再是「未知、待核实」
        # （next_action != verify_submit）
        blocks = self.blocks_file()
        self.run_cli("start", "t-1", "goal", "--blocks", blocks,
                     "--repo", self.repo)
        self.run_cli("compile", blocks, "--task", "t-1",
                     "--repo", self.repo)
        self.run_cli("reserve", "t-1", "--batch", "1", "--repo", self.repo)
        code, p = self.run_cli("reserve", "t-1", "--batch", "1",
                               "--rejected", "--repo", self.repo)
        self.assertEqual(code, 0, p)
        self.assertEqual(sorted(p.keys()),
                         ["batch", "reservation", "submit", "task_id"])
        self.assertEqual(p["submit"], "rejected")
        self.assertEqual(p["reservation"], "released")
        loaded = state.load_state(self.repo, "t-1")
        self.assertEqual(loaded["batches"][0]["submit"], "rejected")
        self.assertEqual(loaded["batches"][0]["reservation"], "released")
        event = journal.tail_events(self.repo, "t-1",
                                    event="batch_reserved")[-1]
        self.assertEqual(event["submit"], "rejected")
        self.assertNotEqual(recovery.next_action(loaded), "verify_submit")

    def test_reserve_rejected_with_release_together_rejected(self):
        # --release / --unknown / --rejected 至多其一；同给 → 用法错误
        blocks = self.blocks_file()
        self.run_cli("start", "t-1", "goal", "--blocks", blocks,
                     "--repo", self.repo)
        self.run_cli("compile", blocks, "--task", "t-1",
                     "--repo", self.repo)
        code, p = self.run_cli("reserve", "t-1", "--batch", "1",
                               "--release", "--rejected",
                               "--repo", self.repo)
        self.assertEqual(code, 2)
        self.assertIn("at most one of", p["error"])

    def test_reserve_rejected_after_run_bound_refused_state_unchanged(self):
        # 批次已绑定 run：--rejected 被任务层前置拒绝，消息含 release
        # precondition 的措辞，状态零变更；领域层拒绝按合同 2.5 映射
        # 退出码 2（cli.main 对 ValueError 恒为 2）
        blocks = self.blocks_file()
        self.run_cli("start", "t-1", "goal", "--blocks", blocks,
                     "--repo", self.repo)
        self.run_cli("compile", blocks, "--task", "t-1",
                     "--repo", self.repo)
        self.run_cli("reserve", "t-1", "--batch", "1", "--repo", self.repo)
        self.run_cli("launch", "t-1", "run-1", "--batch", "1",
                     "--repo", self.repo)
        before = self.state_bytes("t-1")
        code, p = self.run_cli("reserve", "t-1", "--batch", "1",
                               "--rejected", "--repo", self.repo)
        self.assertEqual(code, 2)
        self.assertIn("must be a reserved batch", p["error"])
        self.assertEqual(self.state_bytes("t-1"), before)

    def test_reserve_release_never_reserved_rejected(self):
        blocks = self.blocks_file()
        self.run_cli("start", "t-1", "goal", "--blocks", blocks,
                     "--repo", self.repo)
        self.run_cli("compile", blocks, "--task", "t-1",
                     "--repo", self.repo)
        code, p = self.run_cli("reserve", "t-1", "--batch", "1",
                               "--release", "--repo", self.repo)
        self.assertEqual(code, 2)
        self.assertIn("reserved batch", p["error"])

    def test_reserve_second_live_reservation_rejected(self):
        # 同一任务至多一个活预约批次
        blocks = self.blocks_file()
        self.run_cli("start", "t-1", "goal", "--blocks", blocks,
                     "--repo", self.repo)
        self.run_cli("compile", blocks, "--task", "t-1",
                     "--repo", self.repo)
        self.write_json("src/a/more.json", {"nodes": [
            {"id": "impl-c", "objective": "C", "depends_on": [],
             "ownership": ["src/c/**"]}]})
        self.run_cli("compile", "src/a/more.json", "--task", "t-1",
                     "--repo", self.repo)
        self.run_cli("reserve", "t-1", "--batch", "1", "--repo", self.repo)
        code, p = self.run_cli("reserve", "t-1", "--batch", "2",
                               "--repo", self.repo)
        self.assertEqual(code, 2)
        self.assertIn("live reservation", p["error"])

    def test_reserve_waiting_user_rejected(self):
        # 暂停 / 停泊（waiting_user）的任务不派发：reserve 拒绝，状态
        # 与守卫记录不变；回 active 后照常取得
        blocks = self.blocks_file()
        self.run_cli("start", "t-1", "goal", "--blocks", blocks,
                     "--repo", self.repo)
        self.run_cli("compile", blocks, "--task", "t-1",
                     "--repo", self.repo)
        self.run_cli("reserve", "t-1", "--batch", "1", "--repo", self.repo)
        task.set_status(self.repo, "t-1", "waiting_user")
        before = self.state_bytes("t-1")
        code, p = self.run_cli("reserve", "t-1", "--batch", "1",
                               "--repo", self.repo)
        self.assertEqual(code, 2)
        self.assertIn("waiting for the user", p["error"])
        self.assertIn("wake", p["error"])
        self.assertIn("--extra-round", p["error"])
        self.assertEqual(self.state_bytes("t-1"), before)
        task.set_status(self.repo, "t-1", "active")
        code, p = self.run_cli("reserve", "t-1", "--batch", "1",
                               "--repo", self.repo)
        self.assertEqual(code, 0, p)
        self.assertEqual(p["reservation"], "reserved")


class TestLaunch(CliCase):

    def test_launch_success_shape(self):
        blocks = self.blocks_file()
        self.run_cli("start", "t-1", "goal", "--blocks", blocks,
                     "--repo", self.repo)
        self.run_cli("compile", blocks, "--task", "t-1",
                     "--repo", self.repo)
        self.run_cli("reserve", "t-1", "--batch", "1", "--repo", self.repo)
        code, p = self.run_cli("launch", "t-1", "run-1", "--batch", "1",
                               "--repo", self.repo)
        self.assertEqual(code, 0, p)
        self.assertEqual(sorted(p.keys()),
                         ["batch", "run", "run_id", "task_id"])
        self.assertEqual(p["run_id"], "run-1")
        self.assertEqual(p["run"]["state"], "running")
        self.assertEqual(p["run"]["source"], "agent_attested")
        self.assertEqual(
            sorted(p["run"].keys()),
            ["blocks", "bound_at", "observed_at", "run_id", "source",
             "state", "stop_reason"])
        loaded = state.load_state(self.repo, "t-1")
        self.assertEqual(loaded["batches"][0]["submit"], "accepted")

    def test_launch_kind_flag_unknown(self):
        # --kind 已随批次类型迁移到 compile：launch 上按未知旗标拒绝
        blocks = self.blocks_file()
        self.run_cli("start", "t-1", "goal", "--blocks", blocks,
                     "--repo", self.repo)
        self.run_cli("compile", blocks, "--task", "t-1",
                     "--repo", self.repo)
        self.run_cli("reserve", "t-1", "--batch", "1", "--repo", self.repo)
        code, p = self.run_cli("launch", "t-1", "run-1", "--batch", "1",
                               "--kind", "fix", "--repo", self.repo)
        self.assertEqual(code, 2)
        self.assertIn("unknown flag", p["error"])

    def test_launch_missing_task(self):
        code, p = self.run_cli("launch", "ghost", "run-1", "--batch", "1",
                               "--repo", self.repo)
        self.assertEqual(code, 2)
        self.assertIn("does not exist", p["error"])


class TestResult(CliCase):

    def _prepared(self):
        blocks = self.blocks_file()
        self.run_cli("start", "t-1", "goal", "--blocks", blocks,
                     "--repo", self.repo)
        self.run_cli("compile", blocks, "--task", "t-1",
                     "--repo", self.repo)
        self.run_cli("reserve", "t-1", "--batch", "1", "--repo", self.repo)
        self.run_cli("launch", "t-1", "run-1", "--batch", "1",
                     "--repo", self.repo)

    def test_result_success_shape(self):
        self._prepared()
        code, p = self.run_cli(
            "result", "t-1", "--batch", "1", "--run", "run-1",
            "--state", "completed", "--source", "host_observed",
            "--repo", self.repo)
        self.assertEqual(code, 0, p)
        self.assertEqual(sorted(p.keys()), ["batch", "run", "task_id"])
        run = p["run"]
        self.assertEqual(run["state"], "completed")
        self.assertEqual(run["source"], "host_observed")
        self.assertIsNone(run["stop_reason"])
        self.assertIsInstance(run["observed_at"], str)

    def test_result_source_required(self):
        self._prepared()
        code, p = self.run_cli(
            "result", "t-1", "--batch", "1", "--run", "run-1",
            "--state", "completed", "--repo", self.repo)
        self.assertEqual(code, 2)
        self.assertIn("--source", p["error"])

    def test_result_state_invalid(self):
        self._prepared()
        code, p = self.run_cli(
            "result", "t-1", "--batch", "1", "--run", "run-1",
            "--state", "fine", "--source", "host_observed",
            "--repo", self.repo)
        self.assertEqual(code, 2)
        self.assertIn("allowed values", p["error"])

    def test_result_stopped_requires_stop_reason(self):
        self._prepared()
        code, p = self.run_cli(
            "result", "t-1", "--batch", "1", "--run", "run-1",
            "--state", "stopped", "--source", "host_observed",
            "--repo", self.repo)
        self.assertEqual(code, 2)
        self.assertIn("stop_reason", p["error"])
        code, p = self.run_cli(
            "result", "t-1", "--batch", "1", "--run", "run-1",
            "--state", "stopped", "--stop-reason", "user",
            "--source", "host_observed", "--repo", self.repo)
        self.assertEqual(code, 0, p)
        self.assertEqual(p["run"]["stop_reason"], "user")

    def test_result_run_mismatch(self):
        self._prepared()
        code, p = self.run_cli(
            "result", "t-1", "--batch", "1", "--run", "run-other",
            "--state", "completed", "--source", "host_observed",
            "--repo", self.repo)
        self.assertEqual(code, 2)
        self.assertIn("no bound run", p["error"])

    def test_result_blocks_file(self):
        self._prepared()
        self.write_json("src/a/rblocks.json", {
            "impl-a": {"status": "complete", "gate": "passed"},
            "impl-b": {"status": "complete", "gate": "not_applicable"},
        })
        code, p = self.run_cli(
            "result", "t-1", "--batch", "1", "--run", "run-1",
            "--state", "completed", "--source", "workflow_reported",
            "--blocks", "src/a/rblocks.json", "--repo", self.repo)
        self.assertEqual(code, 0, p)
        self.assertEqual(p["run"]["blocks"]["impl-a"],
                         {"status": "complete", "gate": "passed"})
        code, p = self.run_cli("status", "t-1", "--repo", self.repo)
        by_id = {item["id"]: item for item in p["blocks"]}
        self.assertEqual(by_id["impl-a"]["status"], "complete")
        self.assertEqual(by_id["impl-a"]["gate"], "passed")

    def test_result_blocks_file_not_object(self):
        self._prepared()
        self.write_json("src/a/bad-map.json", ["nope"])
        code, p = self.run_cli(
            "result", "t-1", "--batch", "1", "--run", "run-1",
            "--state", "completed", "--source", "host_observed",
            "--blocks", "src/a/bad-map.json", "--repo", self.repo)
        self.assertEqual(code, 2)
        self.assertIn("bad-map.json", p["error"])

    def test_result_blocks_file_unreadable(self):
        self._prepared()
        path = Path(self.repo) / "src/a" / "broken-map.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("{ broken", encoding="utf-8")
        code, p = self.run_cli(
            "result", "t-1", "--batch", "1", "--run", "run-1",
            "--state", "completed", "--source", "host_observed",
            "--blocks", "src/a/broken-map.json", "--repo", self.repo)
        self.assertEqual(code, 2)
        self.assertIn("broken-map.json", p["error"])

    def test_result_blocks_unknown_block_id(self):
        self._prepared()
        self.write_json("src/a/foreign.json", {
            "impl-z": {"status": "complete", "gate": "passed"}})
        code, p = self.run_cli(
            "result", "t-1", "--batch", "1", "--run", "run-1",
            "--state", "completed", "--source", "host_observed",
            "--blocks", "src/a/foreign.json", "--repo", self.repo)
        self.assertEqual(code, 2)
        self.assertIn("impl-z", p["error"])


class TestValidate(CliCase):

    def test_validate_success_shape_and_compact_delivery(self):
        blocks = self.blocks_file()
        self.run_cli("start", "t-1", "goal", "--blocks", blocks,
                     "--repo", self.repo)
        self.run_cli("compile", blocks, "--task", "t-1",
                     "--repo", self.repo)
        self.run_cli("reserve", "t-1", "--batch", "1", "--repo", self.repo)
        self.run_cli("launch", "t-1", "run-1", "--batch", "1",
                     "--repo", self.repo)
        self.run_cli("result", "t-1", "--batch", "1", "--run", "run-1",
                     "--state", "completed", "--source", "host_observed",
                     "--blocks", self.write_json("src/a/rblocks.json", {
                         "impl-a": {"status": "complete", "gate": "passed"},
                         "impl-b": {"status": "complete",
                                    "gate": "not_applicable"}}),
                     "--repo", self.repo)
        code, p = self.run_cli(
            "validate", "t-1", "passed", "--summary", "verified locally",
            "--commands", "0 python3 -m unittest tests.test_x",
            "--commands", "echo one",
            "--repo", self.repo)
        self.assertEqual(code, 0, p)
        self.assertEqual(sorted(p.keys()), ["task_id", "validation"])
        validation = p["validation"]
        self.assertEqual(
            sorted(validation.keys()),
            ["batches", "checks", "delivery", "evidence", "recorded_at",
             "status", "summary"])
        self.assertEqual(validation["status"], "passed")
        self.assertEqual(validation["summary"], "verified locally")
        self.assertEqual(validation["evidence"], "run")
        self.assertEqual(validation["checks"], [
            {"command": "python3 -m unittest tests.test_x",
             "exit_code": 0, "note": None},
            {"command": "echo one", "exit_code": None, "note": None},
        ])
        self.assertEqual(sorted(validation["delivery"].keys()),
                         ["branch", "facts", "head", "observed_at"])
        self.assertIsInstance(validation["delivery"]["facts"], int)
        self.assertEqual(validation["batches"], [1])

    def test_validate_evidence_flag(self):
        blocks = self.blocks_file()
        self.run_cli("start", "t-1", "goal", "--blocks", blocks,
                     "--repo", self.repo)
        self.run_cli("compile", blocks, "--task", "t-1",
                     "--repo", self.repo)
        self.run_cli("reserve", "t-1", "--batch", "1", "--repo", self.repo)
        self.run_cli("launch", "t-1", "run-1", "--batch", "1",
                     "--repo", self.repo)
        self.run_cli("result", "t-1", "--batch", "1", "--run", "run-1",
                     "--state", "completed", "--source", "host_observed",
                     "--blocks", self.write_json("src/a/rblocks.json", {
                         "impl-a": {"status": "complete", "gate": "passed"},
                         "impl-b": {"status": "complete",
                                    "gate": "not_applicable"}}),
                     "--repo", self.repo)
        code, p = self.run_cli(
            "validate", "t-1", "passed", "--evidence", "static_only",
            "--repo", self.repo)
        self.assertEqual(code, 0, p)
        self.assertEqual(p["validation"]["evidence"], "static_only")
        # 块声明了 gate 时 static_only 不被允许（逐块点名）；先收尾 t-1
        # 释放写者守卫（同一仓库只能有一个任务持预约）
        self.run_cli("finish", "t-1", "cancel", "--repo", self.repo)
        self.run_cli("start", "t-2", "goal", "--blocks",
                     self.gated_blocks(), "--repo", self.repo)
        self.run_cli("compile", self.gated_blocks(), "--task", "t-2",
                     "--repo", self.repo)
        self.run_cli("reserve", "t-2", "--batch", "1", "--repo", self.repo)
        self.run_cli("launch", "t-2", "run-1", "--batch", "1",
                     "--repo", self.repo)
        self.run_cli("result", "t-2", "--batch", "1", "--run", "run-1",
                     "--state", "completed", "--source", "host_observed",
                     "--blocks", self.write_json("src/a/rblocks-2.json", {
                         "impl-a": {"status": "complete", "gate": "passed"},
                         "impl-b": {"status": "complete",
                                    "gate": "not_applicable"}}),
                     "--repo", self.repo)
        code, p = self.run_cli(
            "validate", "t-2", "passed", "--evidence", "static_only",
            "--repo", self.repo)
        self.assertEqual(code, 2)
        self.assertIn("static_only", p["error"])
        self.assertIn("impl-a", p["error"])

    def test_validate_empty_command_rejected(self):
        blocks = self.blocks_file()
        self.run_cli("start", "t-1", "goal", "--blocks", blocks,
                     "--repo", self.repo)
        self.run_cli("compile", blocks, "--task", "t-1",
                     "--repo", self.repo)
        self.run_cli("reserve", "t-1", "--batch", "1", "--repo", self.repo)
        self.run_cli("launch", "t-1", "run-1", "--batch", "1",
                     "--repo", self.repo)
        self.run_cli("result", "t-1", "--batch", "1", "--run", "run-1",
                     "--state", "completed", "--source", "host_observed",
                     "--repo", self.repo)
        code, p = self.run_cli(
            "validate", "t-1", "passed", "--commands", "   ",
            "--repo", self.repo)
        self.assertEqual(code, 2)
        self.assertIn("empty", p["error"])

    def test_validate_invalid_status_word(self):
        blocks = self.blocks_file()
        self.run_cli("start", "t-1", "goal", "--blocks", blocks,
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
        blocks = self.blocks_file()
        self.run_cli("start", "t-1", "goal", "--blocks", blocks,
                     "--repo", self.repo)
        code, p = self.run_cli("validate", "t-1", "passed",
                               "--repo", self.repo)
        self.assertEqual(code, 2)
        self.assertIn("workflow run", p["error"])


class TestReview(CliCase):

    def test_review_ship_success_shape(self):
        self.setup_full("t-1")
        code, p = self.run_cli("review", "t-1", "glm-reviewer", "ship",
                               "--findings", "all good",
                               "--repo", self.repo)
        self.assertEqual(code, 0, p)
        self.assertEqual(sorted(p.keys()),
                         ["fix_rounds", "review", "task_id"])
        review = p["review"]
        self.assertEqual(
            sorted(review.keys()),
            ["delivery", "dispatch", "findings", "recorded_at", "reviewer",
             "round", "verdict"])
        self.assertEqual(review["verdict"], "ship")
        self.assertEqual(review["reviewer"], "glm-reviewer")
        self.assertEqual(review["findings"], "all good")
        self.assertEqual(sorted(review["delivery"].keys()),
                         ["branch", "facts", "head", "observed_at"])
        self.assertEqual(p["fix_rounds"], 0)

    def test_review_requires_validation_first(self):
        blocks = self.blocks_file()
        self.run_cli("start", "t-1", "goal", "--blocks", blocks,
                     "--repo", self.repo)
        code, p = self.run_cli("review", "t-1", "glm-reviewer", "ship",
                               "--repo", self.repo)
        self.assertEqual(code, 2)
        self.assertIn("validation", p["error"])

    def test_review_pending_dispatch(self):
        self.setup_full("t-1")
        code, p = self.run_cli("review", "t-1", "glm-reviewer", "pending",
                               "--dispatch", "agent-9", "--repo", self.repo)
        self.assertEqual(code, 0, p)
        self.assertEqual(p["review"]["verdict"], "pending")
        self.assertEqual(p["review"]["dispatch"],
                         {"agent_id": "agent-9", "state": "dispatched"})
        # pending 不允许 --findings
        code, p = self.run_cli("review", "t-1", "glm-reviewer", "pending",
                               "--findings", "some", "--repo", self.repo)
        self.assertEqual(code, 2)
        self.assertIn("pending", p["error"])

    def test_review_dispatch_only_pending(self):
        self.setup_full("t-1")
        code, p = self.run_cli("review", "t-1", "glm-reviewer", "ship",
                               "--dispatch", "agent-9", "--repo", self.repo)
        self.assertEqual(code, 2)
        self.assertIn("--dispatch", p["error"])

    def test_review_extra_round_only_fix_verdicts(self):
        self.setup_full("t-1")
        code, p = self.run_cli("review", "t-1", "glm-reviewer", "ship",
                               "--extra-round", "--repo", self.repo)
        self.assertEqual(code, 2)
        self.assertIn("--extra-round", p["error"])
        code, p = self.run_cli("review", "t-1", "glm-reviewer", "pending",
                               "--extra-round", "--repo", self.repo)
        self.assertEqual(code, 2)
        self.assertIn("--extra-round", p["error"])

    def _advance_fix_round(self, task_id, step):
        """修复轮推进基座：改 owned 文件（交付真的变了）+ 重新验收。
        交付不变的同裁决重复登记是幂等的——推进修复轮必须交付变化。"""
        (Path(self.repo) / "src" / "a" / (
            "fix-%d.txt" % step)).write_bytes(b"fix\n")
        code, p = self.run_cli("validate", task_id, "passed",
                               "--repo", self.repo)
        assert code == 0, p

    def test_review_fix_round_cap_parks(self):
        # 缺省冻结上限 2：两次 fix-first（中间各一轮修复 + 重新验收）
        # 后第三次停泊 waiting_user
        self.setup_full("t-1")
        self._advance_fix_round("t-1", 1)
        self.run_cli("review", "t-1", "glm-reviewer", "fix-first",
                     "--repo", self.repo)
        self._advance_fix_round("t-1", 2)
        self.run_cli("review", "t-1", "glm-reviewer", "fix-first",
                     "--repo", self.repo)
        self._advance_fix_round("t-1", 3)
        code, p = self.run_cli("review", "t-1", "glm-reviewer", "fix-first",
                               "--repo", self.repo)
        self.assertEqual(code, 2)
        self.assertIn("fix round cap (2) reached", p["error"])
        self.assertIn("parked in waiting_user", p["error"])
        self.assertIn("--extra-round", p["error"])
        loaded = state.load_state(self.repo, "t-1")
        self.assertEqual(loaded["status"], "waiting_user")
        self.assertEqual(loaded["fix_rounds"], 2)
        self.assertNotIn("wake", p)

    def test_review_cap_park_reports_stop_for_armed_timer(self):
        # 停泊且计时中的载体在挂 → 错误输出附带停计时器的 stop 指令
        self.setup_full("t-1")
        self._advance_fix_round("t-1", 1)
        self.run_cli("review", "t-1", "glm-reviewer", "fix-first",
                     "--repo", self.repo)
        self._advance_fix_round("t-1", 2)
        self.run_cli("review", "t-1", "glm-reviewer", "fix-first",
                     "--repo", self.repo)
        self._advance_fix_round("t-1", 3)
        self.run_cli("wake", "t-1", "--armed", "bg-task-77",
                     "--wake-at", EXPECTED_WAKE_AT, "--repo", self.repo)
        code, p = self.run_cli("review", "t-1", "glm-reviewer", "fix-first",
                               "--repo", self.repo)
        self.assertEqual(code, 2)
        self.assertIn("fix round cap (2) reached", p["error"])
        self.assertEqual(p["wake"],
                         {"action": "stop", "carrier_id": "bg-task-77"})
        loaded = state.load_state(self.repo, "t-1")
        self.assertEqual(loaded["status"], "waiting_user")
        self.assertEqual(loaded["resume"]["wake_state"], "none")
        self.assertEqual(loaded["resume"]["carrier_id"], "bg-task-77")

    def test_review_extra_round_grants_one_more_round(self):
        # 用户明确授权追加一轮：停泊后 --extra-round 照常登记（授权在
        # record_review 内收口：跳过上限、转回 active、payload 标记）
        self.setup_full("t-1")
        self._advance_fix_round("t-1", 1)
        self.run_cli("review", "t-1", "glm-reviewer", "fix-first",
                     "--repo", self.repo)
        self._advance_fix_round("t-1", 2)
        self.run_cli("review", "t-1", "glm-reviewer", "fix-first",
                     "--repo", self.repo)
        self._advance_fix_round("t-1", 3)
        code, p = self.run_cli("review", "t-1", "glm-reviewer", "fix-first",
                               "--repo", self.repo)
        self.assertEqual(code, 2)  # 上限命中停泊
        code, p = self.run_cli("review", "t-1", "glm-reviewer", "fix-first",
                               "--extra-round", "--repo", self.repo)
        self.assertEqual(code, 0, p)
        self.assertEqual(p["fix_rounds"], 3)
        loaded = state.load_state(self.repo, "t-1")
        self.assertEqual(loaded["status"], "active")
        self.assertEqual(loaded["fix_rounds"], 3)
        self.assertEqual(loaded["review"]["verdict"], "fix-first")

    def test_review_extra_round_not_reusable_indefinitely(self):
        # 一次授权恰多一轮：新一轮命中上限时需要再次显式授权
        self.setup_full("t-1")
        self._advance_fix_round("t-1", 1)
        self.run_cli("review", "t-1", "glm-reviewer", "fix-first",
                     "--repo", self.repo)
        self._advance_fix_round("t-1", 2)
        self.run_cli("review", "t-1", "glm-reviewer", "fix-first",
                     "--repo", self.repo)
        self._advance_fix_round("t-1", 3)
        self.run_cli("review", "t-1", "glm-reviewer", "fix-first",
                     "--repo", self.repo)  # 停泊
        self.run_cli("review", "t-1", "glm-reviewer", "fix-first",
                     "--extra-round", "--repo", self.repo)  # 3（授权多一轮）
        self._advance_fix_round("t-1", 4)
        code, p = self.run_cli("review", "t-1", "glm-reviewer", "fix-first",
                               "--repo", self.repo)
        self.assertEqual(code, 2)
        # 停泊消息报的是冻结上限（2），不是当前轮数
        self.assertIn("fix round cap (2) reached", p["error"])

    def test_review_interrupted_records_dispatch_state(self):
        # --interrupted 只与 pending 搭配：pending 被中断登记
        # dispatch.state=interrupted；非 pending 给出 → 用法错误
        self.setup_full("t-1")
        code, p = self.run_cli("review", "t-1", "glm-reviewer", "ship",
                               "--interrupted", "--repo", self.repo)
        self.assertEqual(code, 2)
        self.assertIn("--interrupted", p["error"])
        code, p = self.run_cli("review", "t-1", "glm-reviewer", "pending",
                               "--dispatch", "agent-9", "--interrupted",
                               "--repo", self.repo)
        self.assertEqual(code, 0, p)
        self.assertEqual(p["review"]["dispatch"],
                         {"agent_id": "agent-9", "state": "interrupted"})
        # 已是 interrupted 再登记一次 → 幂等成功
        code, p = self.run_cli("review", "t-1", "glm-reviewer", "pending",
                               "--dispatch", "agent-9", "--interrupted",
                               "--repo", self.repo)
        self.assertEqual(code, 0, p)
        self.assertEqual(p["review"]["dispatch"]["state"], "interrupted")

    def test_review_pending_after_interrupted_redispatches(self):
        # 被中断的终审重新登记在途：--interrupted 登记后再补一次
        # pending --dispatch（换新 agent）→ dispatch.state 回
        # dispatched、agent_id 换新；status 的 next_action 显示
        # review_pending
        self.setup_full("t-1")
        code, p = self.run_cli("review", "t-1", "glm-reviewer", "pending",
                               "--dispatch", "agent-9", "--interrupted",
                               "--repo", self.repo)
        self.assertEqual(code, 0, p)
        self.assertEqual(p["review"]["dispatch"],
                         {"agent_id": "agent-9", "state": "interrupted"})
        code, p = self.run_cli("review", "t-1", "glm-reviewer", "pending",
                               "--dispatch", "agent-10", "--repo", self.repo)
        self.assertEqual(code, 0, p)
        self.assertEqual(p["review"]["dispatch"],
                         {"agent_id": "agent-10", "state": "dispatched"})
        code, p = self.run_cli("status", "t-1", "--repo", self.repo)
        self.assertEqual(code, 0, p)
        self.assertEqual(p["next_action"], "review_pending")

    def test_review_invalid_verdict(self):
        self.setup_full("t-1")
        code, p = self.run_cli("review", "t-1", "glm-reviewer",
                               "needs-work", "--repo", self.repo)
        self.assertEqual(code, 2)
        self.assertIn("verdict", p["error"])

    def test_review_missing_task(self):
        code, p = self.run_cli("review", "ghost", "glm-reviewer", "ship",
                               "--repo", self.repo)
        self.assertEqual(code, 2)


class TestFinish(CliCase):

    def owned_blocks_file(self):
        """blocks 文件落进 ownership 范围（src/a/**）。"""
        return self.blocks_file("src/a/blocks.json")

    def test_finish_three_outcomes(self):
        blocks = self.owned_blocks_file()
        # complete：--no-review 任务实施 + 验收后完成判定放行
        self.run_cli("start", "t-complete", "goal", "--blocks", blocks,
                     "--no-review", "--repo", self.repo)
        self.run_cli("compile", blocks, "--task", "t-complete",
                     "--repo", self.repo)
        self.run_cli("reserve", "t-complete", "--batch", "1",
                     "--repo", self.repo)
        self.run_cli("launch", "t-complete", "run-1", "--batch", "1",
                     "--repo", self.repo)
        self.run_cli("result", "t-complete", "--batch", "1",
                     "--run", "run-1", "--state", "completed",
                     "--source", "host_observed",
                     "--blocks", self.write_json("src/a/rblocks.json", {
                         "impl-a": {"status": "complete", "gate": "passed"},
                         "impl-b": {"status": "complete",
                                    "gate": "not_applicable"}}),
                     "--repo", self.repo)
        self.run_cli("validate", "t-complete", "passed",
                     "--repo", self.repo)
        code, p = self.run_cli("finish", "t-complete", "complete",
                               "--repo", self.repo)
        self.assertEqual(code, 0, p)
        self.assertEqual(sorted(p.keys()), ["status", "task_id", "wake"])
        self.assertEqual(p["status"], "completed")
        self.assertEqual(p["wake"], {"action": "none"})
        self.assertEqual(
            state.load_state(self.repo, "t-complete")["status"],
            "completed")
        # fail / cancel（零 run 任务直接收尾）
        for outcome, status in (("fail", "failed"), ("cancel", "cancelled")):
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

    def test_finish_complete_not_ready_actionable(self):
        blocks = self.owned_blocks_file()
        # 零 run：判定在无 run 拦截处 block，理由给出完整操作路径
        self.run_cli("start", "t-zerorun", "goal", "--blocks", blocks,
                     "--repo", self.repo)
        before = self.state_bytes("t-zerorun")
        code, p = self.run_cli("finish", "t-zerorun", "complete",
                               "--repo", self.repo)
        self.assertEqual(code, 2)
        self.assertIn("task is not ready to complete", p["error"])
        self.assertIn("no workflow run", p["error"])
        self.assertIn("reserve", p["error"])
        self.assertEqual(self.state_bytes("t-zerorun"), before)
        # 已 launch 未验收：实施中放行（pass）→ 退出码 2、状态不变
        self.run_cli("start", "t-noval", "goal", "--blocks", blocks,
                     "--no-review", "--repo", self.repo)
        self.run_cli("compile", blocks, "--task", "t-noval",
                     "--repo", self.repo)
        self.run_cli("reserve", "t-noval", "--batch", "1",
                     "--repo", self.repo)
        self.run_cli("launch", "t-noval", "run-1", "--batch", "1",
                     "--repo", self.repo)
        code, p = self.run_cli("finish", "t-noval", "complete",
                               "--repo", self.repo)
        self.assertEqual(code, 2)
        self.assertIn("task is not ready to complete", p["error"])
        self.assertEqual(
            state.load_state(self.repo, "t-noval")["status"], "active")

    def test_finish_cancel_in_flight_records_request(self):
        # cancel 被在途拒绝：登记取消请求（幂等）+ 退出码 2 带在途批次
        blocks = self.owned_blocks_file()
        self.run_cli("start", "t-1", "goal", "--blocks", blocks,
                     "--no-resume", "--repo", self.repo)
        self.run_cli("compile", blocks, "--task", "t-1",
                     "--repo", self.repo)
        self.run_cli("reserve", "t-1", "--batch", "1", "--repo", self.repo)
        self.run_cli("launch", "t-1", "run-1", "--batch", "1",
                     "--repo", self.repo)
        code, p = self.run_cli("finish", "t-1", "cancel",
                               "--repo", self.repo)
        self.assertEqual(code, 2)
        self.assertEqual(sorted(p.keys()),
                         ["cancel", "error", "in_flight"])
        self.assertEqual(p["cancel"], "requested")
        self.assertEqual(p["in_flight"], [1])
        self.assertIn("record_result", p["error"])
        loaded = state.load_state(self.repo, "t-1")
        self.assertEqual(loaded["cancel"]["confirmed_at"], None)
        self.assertIsInstance(loaded["cancel"]["requested_at"], str)
        # 幂等重登记：requested_at 不被覆盖（仍是同一个字符串）
        code, p = self.run_cli("finish", "t-1", "cancel",
                               "--repo", self.repo)
        self.assertEqual(code, 2)
        loaded_again = state.load_state(self.repo, "t-1")
        self.assertEqual(loaded_again["cancel"]["requested_at"],
                         loaded["cancel"]["requested_at"])
        # result 登记终态后 cancel 收尾成功
        self.run_cli("result", "t-1", "--batch", "1", "--run", "run-1",
                     "--state", "stopped", "--stop-reason", "user",
                     "--source", "host_observed", "--repo", self.repo)
        code, p = self.run_cli("finish", "t-1", "cancel",
                               "--repo", self.repo)
        self.assertEqual(code, 0, p)
        self.assertEqual(p["status"], "cancelled")
        self.assertEqual(
            state.load_state(self.repo, "t-1")["cancel"]["confirmed_at"],
            state.load_state(self.repo, "t-1")["cancel"]["confirmed_at"])

    def test_finish_fail_in_flight_plain_rejection(self):
        blocks = self.owned_blocks_file()
        self.run_cli("start", "t-1", "goal", "--blocks", blocks,
                     "--no-resume", "--repo", self.repo)
        self.run_cli("compile", blocks, "--task", "t-1",
                     "--repo", self.repo)
        self.run_cli("reserve", "t-1", "--batch", "1", "--repo", self.repo)
        self.run_cli("launch", "t-1", "run-1", "--batch", "1",
                     "--repo", self.repo)
        code, p = self.run_cli("finish", "t-1", "fail", "--repo", self.repo)
        self.assertEqual(code, 2)
        self.assertEqual(sorted(p.keys()), ["error"])
        self.assertIn("in flight", p["error"])

    def test_finish_cancel_unknown_submit_refused(self):
        # 未知提交闸：cancel 被拒（消息写明核实与释放两条出路），
        # 「取消待确认」不登记（in_flight 为空 → 原样上抛），状态不变
        blocks = self.owned_blocks_file()
        self.run_cli("start", "t-1", "goal", "--blocks", blocks,
                     "--no-resume", "--repo", self.repo)
        self.run_cli("compile", blocks, "--task", "t-1",
                     "--repo", self.repo)
        self.run_cli("reserve", "t-1", "--batch", "1", "--repo", self.repo)
        code, p = self.run_cli("reserve", "t-1", "--batch", "1",
                               "--unknown", "--repo", self.repo)
        self.assertEqual(code, 0, p)
        code, p = self.run_cli("finish", "t-1", "cancel",
                               "--repo", self.repo)
        self.assertEqual(code, 2)
        self.assertEqual(sorted(p.keys()), ["error"])
        self.assertIn("submission outcome is unknown", p["error"])
        self.assertIn("launch", p["error"])
        self.assertIn("--release", p["error"])
        loaded = state.load_state(self.repo, "t-1")
        self.assertEqual(loaded["status"], "active")
        self.assertIsNone(loaded["cancel"])
        # 释放预约（submit 复位）后 cancel 照常收尾
        self.run_cli("reserve", "t-1", "--batch", "1", "--release",
                     "--repo", self.repo)
        code, p = self.run_cli("finish", "t-1", "cancel",
                               "--repo", self.repo)
        self.assertEqual(code, 0, p)
        self.assertEqual(p["status"], "cancelled")

    def test_finish_armed_timer_outputs_stop_on_cancel_and_fail(self):
        # 计时器武装着收尾：wake 取自收尾之前的快照——armed
        # → stop + 载体 id（主会话据此停掉后台计时器）；账本里
        # wake_state 随终态清成 none，carrier_id 保留
        # 作历史
        blocks = self.owned_blocks_file()
        for outcome in ("cancel", "fail"):
            task_id = "t-" + outcome
            self.run_cli("start", task_id, "goal", "--blocks", blocks,
                         "--repo", self.repo)
            self.run_cli("wake", task_id, "--armed", "bg-task-77",
                         "--wake-at", EXPECTED_WAKE_AT, "--repo", self.repo)
            code, p = self.run_cli("finish", task_id, outcome,
                                   "--repo", self.repo)
            self.assertEqual(code, 0, p)
            self.assertEqual(sorted(p.keys()),
                             ["status", "task_id", "wake"])
            self.assertEqual(p["wake"],
                             {"action": "stop", "carrier_id": "bg-task-77"})
            loaded = state.load_state(self.repo, task_id)
            self.assertEqual(loaded["resume"]["wake_state"], "none")
            self.assertEqual(loaded["resume"]["carrier_id"], "bg-task-77")

    def test_finish_complete_armed_timer_outputs_stop(self):
        # complete 路径同样取收尾前的快照：计时器武装 + 完成判定全过 →
        # 输出 stop + 载体 id；账本 wake_state 清成 none、carrier_id
        # 保留（借用旧夹具：实施 + 验收 + 武装后完成收尾）
        blocks = self.owned_blocks_file()
        self.run_cli("start", "t-1", "goal", "--blocks", blocks,
                     "--no-review", "--repo", self.repo)
        self.run_cli("compile", blocks, "--task", "t-1",
                     "--repo", self.repo)
        self.run_cli("reserve", "t-1", "--batch", "1", "--repo", self.repo)
        self.run_cli("launch", "t-1", "run-1", "--batch", "1",
                     "--repo", self.repo)
        self.run_cli("result", "t-1", "--batch", "1", "--run", "run-1",
                     "--state", "completed", "--source", "host_observed",
                     "--blocks", self.write_json("src/a/rblocks.json", {
                         "impl-a": {"status": "complete", "gate": "passed"},
                         "impl-b": {"status": "complete",
                                    "gate": "not_applicable"}}),
                     "--repo", self.repo)
        self.run_cli("validate", "t-1", "passed", "--repo", self.repo)
        self.run_cli("wake", "t-1", "--armed", "bg-task-77",
                     "--wake-at", EXPECTED_WAKE_AT, "--repo", self.repo)
        code, p = self.run_cli("finish", "t-1", "complete",
                               "--repo", self.repo)
        self.assertEqual(code, 0, p)
        self.assertEqual(p["status"], "completed")
        self.assertEqual(p["wake"],
                         {"action": "stop", "carrier_id": "bg-task-77"})
        loaded = state.load_state(self.repo, "t-1")
        self.assertEqual(loaded["resume"]["wake_state"], "none")
        self.assertEqual(loaded["resume"]["carrier_id"], "bg-task-77")

    def test_finish_note_flag_unknown(self):
        # --note 已退役：按未知旗标拒绝
        blocks = self.owned_blocks_file()
        self.run_cli("start", "t-1", "goal", "--blocks", blocks,
                     "--repo", self.repo)
        code, p = self.run_cli("finish", "t-1", "fail", "--note", "x",
                               "--repo", self.repo)
        self.assertEqual(code, 2)
        self.assertIn("unknown flag", p["error"])

    def test_finish_invalid_word(self):
        blocks = self.owned_blocks_file()
        self.run_cli("start", "t-1", "goal", "--blocks", blocks,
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
        blocks = self.blocks_file()
        self.run_cli("start", "t-1", "goal one", "--blocks", blocks,
                     "--repo", self.repo)
        code, p = self.run_cli("status", "t-1", "--repo", self.repo)
        self.assertEqual(code, 0)
        self.assertEqual(
            sorted(p.keys()),
            ["batches", "blockers", "blocks", "cancel", "commits",
             "delivery", "delivery_now", "goal", "next_action", "policy",
             "report", "repository", "resume", "review", "roles",
             "roles_conflicts", "status", "task_id", "validation",
             "worktree", "writer_guard"])
        self.assertEqual(p["task_id"], "t-1")
        self.assertEqual(p["status"], "active")
        self.assertEqual(p["next_action"], "await_submit")
        self.assertEqual(sorted(p["repository"].keys()),
                         ["branch", "dirty_at_start_count", "root",
                          "start_head", "worktree"])
        self.assertIsNone(p["worktree"])
        self.assertEqual(p["commits"], [])
        self.assertEqual(p["roles_conflicts"], [])
        # blocks 文件在 start 前已落盘 → 启动基线记为 1 条未提交事实
        self.assertEqual(p["repository"]["dirty_at_start_count"], 1)
        self.assertEqual(p["blocks"], [
            {"id": "impl-a", "status": None, "gate": None},
            {"id": "impl-b", "status": None, "gate": None},
        ])
        self.assertIsNone(p["validation"])
        self.assertIsNone(p["review"])
        self.assertIsNone(p["delivery"])
        self.assertIsNone(p["cancel"])
        self.assertEqual(sorted(p["delivery_now"].keys()),
                         ["branch", "facts", "head", "observed_at"])
        self.assertIsNone(p["writer_guard"])
        self.assertIn("task t-1: status active, next await_submit",
                      p["report"])

    def test_status_json_drops_report(self):
        blocks = self.blocks_file()
        self.run_cli("start", "t-1", "goal", "--blocks", blocks,
                     "--repo", self.repo)
        code, p = self.run_cli("status", "t-1", "--json",
                               "--repo", self.repo)
        self.assertEqual(code, 0)
        self.assertNotIn("report", p)
        self.assertEqual(
            sorted(p.keys()),
            ["batches", "blockers", "blocks", "cancel", "commits",
             "delivery", "delivery_now", "goal", "next_action", "policy",
             "repository", "resume", "review", "roles", "roles_conflicts",
             "status", "task_id", "validation", "worktree",
             "writer_guard"])

    def test_status_blocks_after_result(self):
        blocks = self.blocks_file()
        self.run_cli("start", "t-1", "goal", "--blocks", blocks,
                     "--repo", self.repo)
        self.run_cli("compile", blocks, "--task", "t-1",
                     "--repo", self.repo)
        self.run_cli("reserve", "t-1", "--batch", "1", "--repo", self.repo)
        self.run_cli("launch", "t-1", "run-1", "--batch", "1",
                     "--repo", self.repo)
        self.write_json("src/a/rblocks.json", {
            "impl-a": {"status": "complete", "gate": "passed"},
            "impl-b": {"status": "partial", "gate": "failed"},
        })
        self.run_cli("result", "t-1", "--batch", "1", "--run", "run-1",
                     "--state", "completed", "--source", "workflow_reported",
                     "--blocks", "src/a/rblocks.json", "--repo", self.repo)
        code, p = self.run_cli("status", "t-1", "--repo", self.repo)
        self.assertEqual(p["blocks"], [
            {"id": "impl-a", "status": "complete", "gate": "passed"},
            {"id": "impl-b", "status": "partial", "gate": "failed"},
        ])
        self.assertIn("block impl-b reported partial", p["blockers"])

    def test_status_batches_verbatim(self):
        blocks = self.blocks_file()
        self.run_cli("start", "t-1", "goal", "--blocks", blocks,
                     "--repo", self.repo)
        self.run_cli("compile", blocks, "--task", "t-1",
                     "--repo", self.repo)
        code, p = self.run_cli("status", "t-1", "--repo", self.repo)
        loaded = state.load_state(self.repo, "t-1")
        self.assertEqual(p["batches"], loaded["batches"])
        self.assertIn("reservation none", p["report"])

    def test_status_report_completed_run_has_no_stop_segment(self):
        # 已完成的 run：report 批次行只有 run <id> state completed，
        # 不再打印误导的 stop 段
        blocks = self.blocks_file()
        self.run_cli("start", "t-stop1", "goal", "--blocks", blocks,
                     "--repo", self.repo)
        self.run_cli("compile", blocks, "--task", "t-stop1",
                     "--repo", self.repo)
        self.run_cli("reserve", "t-stop1", "--batch", "1",
                     "--repo", self.repo)
        self.run_cli("launch", "t-stop1", "run-1", "--batch", "1",
                     "--repo", self.repo)
        rb = self.write_json("src/a/rb-stop1.json", {
            "impl-a": {"status": "complete", "gate": "passed"},
            "impl-b": {"status": "complete", "gate": "passed"}})
        self.run_cli("result", "t-stop1", "--batch", "1", "--run", "run-1",
                     "--state", "completed", "--source", "workflow_reported",
                     "--blocks", rb, "--repo", self.repo)
        code, p = self.run_cli("status", "t-stop1", "--repo", self.repo)
        self.assertEqual(code, 0, p)
        batch_lines = [line for line in p["report"].split("\n")
                       if "#1 " in line]
        self.assertEqual(len(batch_lines), 1)
        self.assertIn("run run-1 state completed", batch_lines[0])
        self.assertNotIn("stop", batch_lines[0])

    def test_status_report_stopped_run_keeps_stop_segment(self):
        # run 终止于 stopped：批次行尾追加 stop <reason>（stop_reason
        # 缺失时才渲染成 unknown——record_result 本就要求 stopped 带
        # 理由，此分支只防异常账面）
        blocks = self.blocks_file()
        self.run_cli("start", "t-stop2", "goal", "--blocks", blocks,
                     "--repo", self.repo)
        self.run_cli("compile", blocks, "--task", "t-stop2",
                     "--repo", self.repo)
        self.run_cli("reserve", "t-stop2", "--batch", "1",
                     "--repo", self.repo)
        self.run_cli("launch", "t-stop2", "run-1", "--batch", "1",
                     "--repo", self.repo)
        rb = self.write_json("src/a/rb-stop2.json", {
            "impl-a": {"status": "partial", "gate": "failed"},
            "impl-b": {"status": "partial", "gate": "failed"}})
        self.run_cli("result", "t-stop2", "--batch", "1", "--run", "run-1",
                     "--state", "stopped", "--stop-reason", "user",
                     "--source", "host_observed", "--blocks", rb,
                     "--repo", self.repo)
        code, p = self.run_cli("status", "t-stop2", "--repo", self.repo)
        self.assertEqual(code, 0, p)
        batch_lines = [line for line in p["report"].split("\n")
                       if "#1 " in line]
        self.assertEqual(len(batch_lines), 1)
        self.assertIn("run run-1 state stopped stop user", batch_lines[0])

    def test_batch_report_line_stop_segment_rules(self):
        # 直调呈现助手：仅 stopped 追加 stop 段；stopped 且 stop_reason
        # 缺失 → stop unknown；其余状态不输出 stop 段
        base = {"batch": 1, "kind": "implement", "reservation": "none",
                "submit": "not_submitted"}
        run = lambda state_value, stop=None: dict(
            base, run={"run_id": "r1", "state": state_value,
                       "stop_reason": stop})
        completed = cli._batch_report_line(run("completed"))
        self.assertIn("state completed", completed)
        self.assertNotIn("stop", completed)
        self.assertIn("stop user",
                      cli._batch_report_line(run("stopped", "user")))
        self.assertIn("stop unknown",
                      cli._batch_report_line(run("stopped", None)))
        self.assertNotIn("stop", cli._batch_report_line(run("running")))

    def test_status_needs_migration_readonly(self):
        # pre-3.2 旧账本：退出码 0 的只读呈现
        task_dir = Path(self.repo) / ".glm-conductor" / "tasks" / "t-old"
        task_dir.mkdir(parents=True)
        legacy = {
            "task_id": "t-old", "goal": "legacy", "status": "active",
            "workflow_runs": [],
        }
        (task_dir / "state.json").write_text(json.dumps(legacy),
                                             encoding="utf-8")
        code, p = self.run_cli("status", "t-old", "--repo", self.repo)
        self.assertEqual(code, 0)
        self.assertEqual(
            sorted(p.keys()),
            ["needs_migration", "report", "status", "task_id"])
        self.assertIs(p["needs_migration"], True)
        self.assertEqual(p["status"], "active")
        self.assertIn("read-only", p["report"])

    def test_status_missing_task(self):
        code, p = self.run_cli("status", "ghost", "--repo", self.repo)
        self.assertEqual(code, 2)
        self.assertIn("does not exist", p["error"])

    def test_status_overview_shape(self):
        blocks = self.blocks_file()
        self.run_cli("start", "t-2", "goal two", "--blocks", blocks,
                     "--repo", self.repo)
        self.run_cli("start", "t-1", "goal one", "--blocks", blocks,
                     "--repo", self.repo)
        code, p = self.run_cli("status", "--repo", self.repo)
        self.assertEqual(code, 0)
        self.assertEqual(
            sorted(p.keys()),
            ["config", "config_sources", "corrupt", "needs_migration",
             "orphaned", "report", "tasks", "writer_guard"])
        self.assertEqual([t["task_id"] for t in p["tasks"]],
                         ["t-1", "t-2"])
        entry = p["tasks"][0]
        self.assertEqual(entry["next_action"], "await_submit")
        self.assertEqual(sorted(p["config_sources"].keys()),
                         sorted(config.DEFAULTS))
        self.assertEqual(p["config"], config.load_config(self.repo))
        self.assertIsNone(p["writer_guard"])
        self.assertIn("tasks: 2", p["report"])

    def test_status_overview_json_drops_report(self):
        blocks = self.blocks_file()
        self.run_cli("start", "t-1", "goal", "--blocks", blocks,
                     "--repo", self.repo)
        code, p = self.run_cli("status", "--json", "--repo", self.repo)
        self.assertEqual(code, 0)
        self.assertNotIn("report", p)
        self.assertEqual(
            sorted(p.keys()),
            ["config", "config_sources", "corrupt", "needs_migration",
             "orphaned", "tasks", "writer_guard"])

    def test_status_overview_buckets(self):
        blocks = self.blocks_file()
        self.run_cli("start", "t-1", "goal", "--blocks", blocks,
                     "--repo", self.repo)
        corrupt_dir = (Path(self.repo) / ".glm-conductor" / "tasks"
                       / "zzz-broken")
        corrupt_dir.mkdir(parents=True)
        (corrupt_dir / "state.json").write_text("{ broken",
                                                encoding="utf-8")
        orphan_dir = (Path(self.repo) / ".glm-conductor" / "tasks"
                      / "yyy-orphan")
        orphan_dir.mkdir(parents=True)
        legacy_dir = (Path(self.repo) / ".glm-conductor" / "tasks"
                      / "mmm-legacy")
        legacy_dir.mkdir(parents=True)
        (legacy_dir / "state.json").write_text(
            json.dumps({"task_id": "mmm-legacy", "goal": "g",
                        "status": "active"}), encoding="utf-8")
        code, p = self.run_cli("status", "--repo", self.repo)
        self.assertEqual(code, 0)
        self.assertEqual(p["corrupt"], ["zzz-broken"])
        self.assertEqual(p["orphaned"], ["yyy-orphan"])
        self.assertEqual(p["needs_migration"], ["mmm-legacy"])

    def test_status_overview_config_error_tasks_kept(self):
        # config 失败时 config 为 {"error": ...}、不带 config_sources，
        # 任务条目仍在（恢复摘要独立于配置解析）
        blocks = self.blocks_file()
        self.run_cli("start", "t-1", "goal", "--blocks", blocks,
                     "--repo", self.repo)
        config_path = Path(self.repo) / ".glm-conductor" / "config.json"
        config_path.parent.mkdir(parents=True, exist_ok=True)
        config_path.write_text("{ broken", encoding="utf-8")
        code, p = self.run_cli("status", "--repo", self.repo)
        self.assertEqual(code, 0)
        self.assertIn("error", p["config"])
        self.assertNotIn("config_sources", p)
        self.assertEqual([t["task_id"] for t in p["tasks"]], ["t-1"])


class TestWake(CliCase):

    def test_wake_readonly_decision_leaves_task_state_unchanged(self):
        # 只读判定：不改动任务状态（任务 state.json 字节不变）；输出带
        # next_action；rearm 为 background 载体
        blocks = self.blocks_file()
        self.run_cli("start", "t-1", "goal", "--blocks", blocks,
                     "--repo", self.repo)
        before = self.state_bytes("t-1")
        code, p = self.run_cli("wake", "t-1", "--repo", self.repo)
        self.assertEqual(code, 0)
        self.assertEqual(
            sorted(p.keys()),
            ["action", "next_action", "rearm", "resume", "status",
             "task_id"])
        self.assertEqual(p["action"], "resume_candidate")
        self.assertEqual(p["status"], "active")
        self.assertEqual(p["next_action"], "await_submit")
        self.assertEqual(p["rearm"]["action"], "background")
        self.assertEqual(p["rearm"]["wake_at"], EXPECTED_WAKE_AT)
        self.assertTrue(p["rearm"]["command"].startswith("sleep "))
        self.assertEqual(self.state_bytes("t-1"), before)

    def test_wake_readonly_manual_noop(self):
        blocks = self.blocks_file()
        self.run_cli("start", "t-1", "goal", "--blocks", blocks,
                     "--no-resume", "--repo", self.repo)
        before = self.state_bytes("t-1")
        code, p = self.run_cli("wake", "t-1", "--repo", self.repo)
        self.assertEqual(code, 0)
        self.assertEqual(p["action"], "noop")
        self.assertEqual(p["rearm"], {"action": "none", "reason": "manual"})
        self.assertEqual(self.state_bytes("t-1"), before)

    def test_wake_readonly_terminal_noop(self):
        blocks = self.blocks_file()
        self.run_cli("start", "t-1", "goal", "--blocks", blocks,
                     "--repo", self.repo)
        self.run_cli("finish", "t-1", "fail", "--repo", self.repo)
        before = self.state_bytes("t-1")
        code, p = self.run_cli("wake", "t-1", "--repo", self.repo)
        self.assertEqual(code, 0)
        self.assertEqual(p["action"], "noop")
        self.assertEqual(p["rearm"],
                         {"action": "none", "reason": "terminal"})
        self.assertEqual(p["next_action"], "terminal")
        self.assertEqual(self.state_bytes("t-1"), before)

    def test_wake_readonly_waiting_user_no_timer(self):
        blocks = self.blocks_file()
        self.run_cli("start", "t-1", "goal", "--blocks", blocks,
                     "--repo", self.repo)
        self.run_cli("wake", "t-1", "--wait", "--repo", self.repo)
        before = self.state_bytes("t-1")
        code, p = self.run_cli("wake", "t-1", "--repo", self.repo)
        self.assertEqual(code, 0)
        self.assertEqual(p["action"], "waiting_user")
        self.assertEqual(p["rearm"],
                         {"action": "none", "reason": "waiting_user"})
        self.assertEqual(self.state_bytes("t-1"), before)

    def test_wake_readonly_rearm_budget_exhausted(self):
        blocks = self.blocks_file()
        self.run_cli("start", "t-1", "goal", "--blocks", blocks,
                     "--repo", self.repo)
        for _ in range(3):
            self.run_cli("wake", "t-1", "--resume", "--repo", self.repo)
        before = self.state_bytes("t-1")
        code, p = self.run_cli("wake", "t-1", "--repo", self.repo)
        self.assertEqual(code, 0)
        self.assertEqual(p["action"], "budget_exhausted")
        self.assertEqual(p["rearm"], {"action": "none",
                                      "reason": "budget_exhausted"})
        self.assertEqual(self.state_bytes("t-1"), before)

    def test_wake_armed_registers_block(self):
        blocks = self.blocks_file()
        self.run_cli("start", "t-1", "goal", "--blocks", blocks,
                     "--repo", self.repo)
        code, p = self.run_cli("wake", "t-1", "--armed", "bg-task-1",
                               "--wake-at", EXPECTED_WAKE_AT,
                               "--repo", self.repo)
        self.assertEqual(code, 0)
        self.assertEqual(sorted(p.keys()),
                         ["liveness", "resume", "task_id"])
        self.assertEqual(p["liveness"], "unknown")
        block = p["resume"]
        self.assertEqual(block["carrier_id"], "bg-task-1")
        self.assertEqual(block["wake_state"], "armed")

    def test_wake_armed_waiting_user_rejected(self):
        blocks = self.blocks_file()
        self.run_cli("start", "t-1", "goal", "--blocks", blocks,
                     "--repo", self.repo)
        self.run_cli("wake", "t-1", "--wait", "--repo", self.repo)
        before = self.state_bytes("t-1")
        code, p = self.run_cli("wake", "t-1", "--armed", "bg-task-1",
                               "--wake-at", EXPECTED_WAKE_AT,
                               "--repo", self.repo)
        self.assertEqual(code, 2)
        self.assertIn("waiting_user", p["error"])
        self.assertIn("--resume", p["error"])
        self.assertEqual(self.state_bytes("t-1"), before)

    def test_wake_armed_without_wake_at(self):
        blocks = self.blocks_file()
        self.run_cli("start", "t-1", "goal", "--blocks", blocks,
                     "--repo", self.repo)
        code, p = self.run_cli("wake", "t-1", "--armed", "auto-1",
                               "--repo", self.repo)
        self.assertEqual(code, 2)
        self.assertIn("--wake-at", p["error"])

    def test_wake_only_wake_at(self):
        blocks = self.blocks_file()
        self.run_cli("start", "t-1", "goal", "--blocks", blocks,
                     "--repo", self.repo)
        code, p = self.run_cli("wake", "t-1", "--wake-at",
                               "2027-06-01T00:05:00Z", "--repo", self.repo)
        self.assertEqual(code, 2)
        self.assertIn("--armed", p["error"])

    def test_wake_wait_and_idempotent(self):
        blocks = self.blocks_file()
        self.run_cli("start", "t-1", "goal", "--blocks", blocks,
                     "--repo", self.repo)
        code, p = self.run_cli("wake", "t-1", "--wait", "--repo", self.repo)
        self.assertEqual(code, 0)
        self.assertEqual(p, {"task_id": "t-1", "status": "waiting_user",
                             "wake": {"action": "none"}})
        code, p = self.run_cli("wake", "t-1", "--wait", "--repo", self.repo)
        self.assertEqual(code, 0)
        self.assertEqual(p["status"], "waiting_user")
        events = [e.get("event") for e in
                  journal.read_events(self.repo, "t-1")]
        self.assertEqual(events.count("waiting_user"), 1)

    def test_wake_wait_clears_armed_timer_reports_stop(self):
        blocks = self.blocks_file()
        self.run_cli("start", "t-1", "goal", "--blocks", blocks,
                     "--repo", self.repo)
        self.run_cli("wake", "t-1", "--armed", "bg-task-77",
                     "--wake-at", EXPECTED_WAKE_AT, "--repo", self.repo)
        code, p = self.run_cli("wake", "t-1", "--wait", "--repo", self.repo)
        self.assertEqual(code, 0)
        self.assertEqual(p, {"task_id": "t-1", "status": "waiting_user",
                             "wake": {"action": "stop",
                                      "carrier_id": "bg-task-77"}})
        loaded = state.load_state(self.repo, "t-1")
        self.assertEqual(loaded["resume"]["wake_state"], "none")
        self.assertEqual(loaded["resume"]["carrier_id"], "bg-task-77")

    def test_wake_resume_counts_and_rearm(self):
        blocks = self.blocks_file()
        self.run_cli("start", "t-1", "goal", "--blocks", blocks,
                     "--repo", self.repo)
        code, p = self.run_cli("wake", "t-1", "--resume",
                               "--repo", self.repo)
        self.assertEqual(code, 0)
        self.assertEqual(sorted(p.keys()),
                         ["action", "count", "max", "next_action",
                          "rearm", "status", "task_id"])
        self.assertEqual(p["action"], "resume")
        self.assertEqual(p["count"], 1)
        self.assertEqual(p["max"], 3)
        self.assertEqual(p["status"], "active")
        self.assertEqual(p["rearm"]["action"], "background")
        self.assertEqual(p["rearm"]["wake_at"], EXPECTED_WAKE_AT)
        # 唤醒消息带载体标识：主会话照它执行 --resume --carrier，CLI
        # 块据一致性计数
        self.assertIn("wake t-1 --resume --carrier", p["rearm"]["message"])
        self.assertIn("--repo", p["rearm"]["message"])
        self.assertIn("carrier_id", p["rearm"])
        events = journal.read_events(self.repo, "t-1")
        resumed = [e for e in events if e.get("event") == "wake_resumed"]
        self.assertEqual(len(resumed), 1)
        self.assertIn("carrier_id", resumed[0])

    def test_wake_resume_carrier_mismatch_zero_count(self):
        # 带载体只有与当前武装的载体一致才计数：不一致 → 退出码 2、
        # 计数不变、wake_state 保持 armed
        blocks = self.blocks_file()
        self.run_cli("start", "t-1", "goal", "--blocks", blocks,
                     "--repo", self.repo)
        self.run_cli("wake", "t-1", "--armed", "bg-1",
                     "--wake-at", EXPECTED_WAKE_AT, "--repo", self.repo)
        code, p = self.run_cli("wake", "t-1", "--resume",
                               "--carrier", "bg-wrong",
                               "--repo", self.repo)
        self.assertEqual(code, 2)
        self.assertIn("carrier", p["error"])
        loaded = state.load_state(self.repo, "t-1")
        self.assertEqual(loaded["resume"]["count"], 0)
        self.assertEqual(loaded["resume"]["wake_state"], "armed")
        self.assertEqual(loaded["resume"]["carrier_id"], "bg-1")
        # 一致 → 计数加一，wake_state 置 fired
        code, p = self.run_cli("wake", "t-1", "--resume",
                               "--carrier", "bg-1", "--repo", self.repo)
        self.assertEqual(code, 0, p)
        self.assertEqual(p["count"], 1)
        self.assertEqual(p["status"], "active")
        loaded = state.load_state(self.repo, "t-1")
        self.assertEqual(loaded["resume"]["count"], 1)
        self.assertEqual(loaded["resume"]["wake_state"], "fired")

    def test_wake_resume_carrier_without_resume_rejected(self):
        blocks = self.blocks_file()
        self.run_cli("start", "t-1", "goal", "--blocks", blocks,
                     "--repo", self.repo)
        code, p = self.run_cli("wake", "t-1", "--carrier", "bg-1",
                               "--repo", self.repo)
        self.assertEqual(code, 2)
        self.assertIn("--resume", p["error"])
        code, p = self.run_cli("wake", "t-1", "--wait", "--carrier",
                               "bg-1", "--repo", self.repo)
        self.assertEqual(code, 2)
        self.assertIn("--resume", p["error"])

    def test_wake_resume_budget_exhausted(self):
        blocks = self.blocks_file()
        self.run_cli("start", "t-1", "goal", "--blocks", blocks,
                     "--repo", self.repo)
        for expected_count in (1, 2, 3):
            code, p = self.run_cli("wake", "t-1", "--resume",
                                   "--repo", self.repo)
            self.assertEqual(code, 0)
            self.assertEqual(p["action"], "resume")
            self.assertEqual(p["count"], expected_count)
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
        blocks = self.blocks_file()
        self.run_cli("start", "t-1", "goal", "--blocks", blocks,
                     "--repo", self.repo)
        for _ in range(3):
            self.run_cli("wake", "t-1", "--resume", "--repo", self.repo)
        self.run_cli("wake", "t-1", "--armed", "bg-task-77",
                     "--wake-at", EXPECTED_WAKE_AT, "--repo", self.repo)
        code, p = self.run_cli("wake", "t-1", "--resume",
                               "--repo", self.repo)
        self.assertEqual(code, 0)
        self.assertEqual(p["action"], "budget_exhausted")
        self.assertEqual(p["status"], "waiting_user")
        self.assertEqual(p["wake"],
                         {"action": "stop", "carrier_id": "bg-task-77"})

    def test_wake_resume_waiting_user_back_to_active(self):
        # waiting_user 的「继续」不消耗自动预算：count 不变、状态回 active
        blocks = self.blocks_file()
        self.run_cli("start", "t-1", "goal", "--blocks", blocks,
                     "--repo", self.repo)
        self.run_cli("wake", "t-1", "--wait", "--repo", self.repo)
        code, p = self.run_cli("wake", "t-1", "--resume",
                               "--repo", self.repo)
        self.assertEqual(code, 0)
        self.assertEqual(p["status"], "active")
        self.assertEqual(p["count"], 0)
        self.assertEqual(p["max"], 3)
        self.assertEqual(p["rearm"]["action"], "background")
        loaded = state.load_state(self.repo, "t-1")
        self.assertEqual(loaded["resume"]["count"], 0)

    def test_wake_resume_manual_no_count(self):
        blocks = self.blocks_file()
        self.run_cli("start", "t-1", "goal", "--blocks", blocks,
                     "--no-resume", "--repo", self.repo)
        code, p = self.run_cli("wake", "t-1", "--resume",
                               "--repo", self.repo)
        self.assertEqual(code, 0)
        self.assertEqual(p["count"], 0)
        self.assertEqual(p["rearm"],
                         {"action": "none", "reason": "manual"})

    def test_wake_resume_terminal_rejected(self):
        blocks = self.blocks_file()
        self.run_cli("start", "t-1", "goal", "--blocks", blocks,
                     "--repo", self.repo)
        self.run_cli("finish", "t-1", "fail", "--repo", self.repo)
        code, p = self.run_cli("wake", "t-1", "--resume",
                               "--repo", self.repo)
        self.assertEqual(code, 2)
        self.assertIn("terminal", p["error"])

    def test_wake_resume_broken_config_exit_2_no_count(self):
        # 配置加载先于一切写盘：ConfigError → 退出码 2 且零落盘
        blocks = self.blocks_file()
        self.run_cli("start", "t-1", "goal", "--blocks", blocks,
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

    def test_wake_readonly_rearm_skips_peak_window(self):
        # 冻结时钟跳峰用例：只读 wake 的再武装在默认跳峰配
        # 置下落在窗口内时推迟到窗口结束之后，并带 skipped_peak
        blocks = self.blocks_file()
        self.run_cli("start", "t-1", "goal", "--blocks", blocks,
                     "--repo", self.repo)
        before = self.state_bytes("t-1")
        with mock.patch.object(cli, "_utc_now", return_value=PEAK_NOW), \
                mock.patch("runtime.quota.resolver.resolve_window",
                           return_value=dict(PEAK_WINDOW)):
            code, p = self.run_cli("wake", "t-1", "--repo", self.repo)
        self.assertEqual(code, 0, p)
        self.assertEqual(p["action"], "resume_candidate")
        rearm = p["rearm"]
        self.assertEqual(rearm["action"], "background")
        self.assertIs(rearm["skipped_peak"], True)
        self.assertEqual(rearm["wake_at"], EXPECTED_PEAK_WAKE_AT)
        self.assertEqual(rearm["delay_seconds"], 11100)
        self.assertTrue(rearm["command"].startswith("sleep 11100; echo "))
        self.assertEqual(self.state_bytes("t-1"), before)

    def test_wake_resume_rearm_skips_peak_window(self):
        # wake --resume 的再武装同样跳峰：计数加一后推迟到窗口结束之后
        blocks = self.blocks_file()
        self.run_cli("start", "t-1", "goal", "--blocks", blocks,
                     "--repo", self.repo)
        with mock.patch.object(cli, "_utc_now", return_value=PEAK_NOW), \
                mock.patch("runtime.quota.resolver.resolve_window",
                           return_value=dict(PEAK_WINDOW)):
            code, p = self.run_cli("wake", "t-1", "--resume",
                                   "--repo", self.repo)
        self.assertEqual(code, 0, p)
        self.assertEqual(p["action"], "resume")
        self.assertEqual(p["count"], 1)
        rearm = p["rearm"]
        self.assertEqual(rearm["action"], "background")
        self.assertIs(rearm["skipped_peak"], True)
        self.assertEqual(rearm["wake_at"], EXPECTED_PEAK_WAKE_AT)
        # 推迟后的 wake_at 严格晚于所在窗口的结束时刻（18:00 UTC+8）
        wake_moment = datetime.strptime(
            rearm["wake_at"], "%Y-%m-%dT%H:%M:%S.%fZ").replace(
            tzinfo=timezone.utc)
        self.assertGreater(
            wake_moment, datetime(2026, 9, 1, 10, 0, tzinfo=timezone.utc))


class TestWakeResumeBudgetGuard(CliCase):
    """resume 预算字段损坏的拒绝面（p1-fix-wake-budget）：wake --resume
    （带与不带 --carrier）在任何写盘之前核实 resume.count / resume.max
    是普通 int——坏值（str / null / bool / 浮点）一律退出码 2、error
    点名坏键与任务、账本字节不变、零 journal 事件。"""

    def damage_resume(self, task_id, **overrides):
        """手改账本 resume 块的 count / max（不经任何写入口的直写）。"""
        path = (Path(self.repo) / ".glm-conductor" / "tasks" / task_id
                / "state.json")
        data = json.loads(path.read_text(encoding="utf-8"))
        data["resume"].update(overrides)
        path.write_text(json.dumps(data), encoding="utf-8")

    def assert_wake_refused(self, task_id, *keys, extra_args=()):
        """wake --resume 拒绝面：退出码 2、error 点名每个坏键与任务、
        账本字节不变、journal 事件零增。"""
        before_bytes = self.state_bytes(task_id)
        before_events = journal.read_events(self.repo, task_id)
        code, p = self.run_cli("wake", task_id, "--resume", *extra_args,
                               "--repo", self.repo)
        self.assertEqual(code, 2)
        self.assertIn("error", p)
        for key in keys:
            self.assertIn(key, p["error"])
        self.assertIn(task_id, p["error"])
        self.assertEqual(self.state_bytes(task_id), before_bytes)
        self.assertEqual(journal.read_events(self.repo, task_id),
                         before_events)
        return p

    def test_wake_resume_damaged_count_refused_without_carrier(self):
        # count 坏值（"2" / null / true / 1.5）不带载体 → 退出码 2，
        # error 点名 resume.count 与任务，账本与 journal 原样
        blocks = self.blocks_file()
        self.run_cli("start", "t-1", "goal", "--blocks", blocks,
                     "--repo", self.repo)
        for bad_count in ("2", None, True, 1.5):
            self.damage_resume("t-1", count=bad_count)
            self.assert_wake_refused("t-1", "resume.count")

    def test_wake_resume_damaged_max_refused_without_carrier(self):
        # max 坏值（"3" / null / false）不带载体 → 同一拒绝面，error
        # 点名 resume.max
        blocks = self.blocks_file()
        self.run_cli("start", "t-1", "goal", "--blocks", blocks,
                     "--repo", self.repo)
        for bad_max in ("3", None, False):
            self.damage_resume("t-1", max=bad_max)
            self.assert_wake_refused("t-1", "resume.max")

    def test_wake_resume_damaged_count_refused_with_carrier(self):
        # 带载体（--resume --carrier <id>）的应答同样拒绝：坏值在任何
        # 记账（record_wake_fired）之前被拦下，wake_state 保持 armed
        blocks = self.blocks_file()
        self.run_cli("start", "t-1", "goal", "--blocks", blocks,
                     "--repo", self.repo)
        self.run_cli("wake", "t-1", "--armed", "bg-1",
                     "--wake-at", EXPECTED_WAKE_AT, "--repo", self.repo)
        for bad_count in ("2", None, True, 1.5):
            self.damage_resume("t-1", count=bad_count)
            self.assert_wake_refused(
                "t-1", "resume.count", extra_args=("--carrier", "bg-1"))
            loaded = state.load_state(self.repo, "t-1")
            self.assertEqual(loaded["resume"]["wake_state"], "armed")

    def test_wake_resume_both_keys_damaged_named_together(self):
        # 两键同坏 → 同一 error 内点名 resume.count, resume.max
        blocks = self.blocks_file()
        self.run_cli("start", "t-1", "goal", "--blocks", blocks,
                     "--repo", self.repo)
        self.damage_resume("t-1", count="2", max="3")
        code, p = self.run_cli("wake", "t-1", "--resume",
                               "--repo", self.repo)
        self.assertEqual(code, 2)
        self.assertIn("resume.count, resume.max", p["error"])
        self.assertIn("t-1", p["error"])

    def test_wake_resume_damaged_refusal_spans_no_write_entry(self):
        # 拒绝零落盘的 journal 侧写：拒绝前后事件清单逐条一致（无
        # wake_resumed / wake_fired / status 类事件混入）
        blocks = self.blocks_file()
        self.run_cli("start", "t-1", "goal", "--blocks", blocks,
                     "--repo", self.repo)
        self.damage_resume("t-1", count="2")
        before = [e.get("event") for e in
                  journal.read_events(self.repo, "t-1")]
        code, p = self.run_cli("wake", "t-1", "--resume",
                               "--repo", self.repo)
        self.assertEqual(code, 2)
        self.assertIn("resume.count", p["error"])
        after = [e.get("event") for e in
                 journal.read_events(self.repo, "t-1")]
        self.assertEqual(after, before)


class TestContinuityGate(CliCase):
    """延续性闸的 CLI 面（wake --armed 核实、reserve 拒绝、pre-task 三
    形态、patrol / counted、doctor 的 timer_probe 自检）。

    每测试先 real_gate() 放行真闸，再按需 patch runtime.timer_probe.
    running 给出探针答案；legacy 夹具旁路在 real_gate 后失效。"""

    ABSENT = {"state": "absent", "method": "cim", "pids": []}
    RUNNING = {"state": "running", "method": "cim", "pids": [4242]}
    UNKNOWN = {"state": "unknown", "method": "none", "pids": []}

    def test_gate_refuses_unarmed_reserve_and_carries_plan(self):
        # 1) 无计时器的自动任务：reserve 拒绝（退出码 2），拒绝行带判
        #    定与现成的后台计时器计划；盘面零变更
        self.real_gate()
        self.probe(self.ABSENT)
        blocks = self.blocks_file()
        self.run_cli("start", "t-1", "goal", "--blocks", blocks,
                     "--repo", self.repo)
        self.run_cli("compile", blocks, "--task", "t-1",
                     "--repo", self.repo)
        code, p = self.run_cli("reserve", "t-1", "--batch", "1",
                               "--repo", self.repo)
        self.assertEqual(code, 2, p)
        self.assertEqual(sorted(p.keys()),
                         ["batch", "continuity", "error", "reservation",
                          "task_id", "wake"])
        self.assertEqual(p["reservation"], "none")
        self.assertEqual(p["batch"], 1)
        self.assertEqual(p["continuity"]["state"], "unarmed")
        self.assertEqual(p["continuity"]["reason"], "not_armed")
        wake = p["wake"]
        self.assertEqual(wake["action"], "background")
        self.assertIn(wake["carrier_id"], wake["command"])
        loaded = state.load_state(self.repo, "t-1")
        self.assertEqual(loaded["batches"][0]["reservation"], "none")
        self.assertIsNone(writer_guard.inspect(self.canonical()))

    def test_arm_from_refusal_plan_then_reserve_armed(self):
        # 2) 照拒绝行里的计划武装（探针 running）：登记成功带 liveness
        #    running；随后 reserve 放行且判定 armed / liveness running
        self.real_gate()
        blocks = self.blocks_file()
        self.probe(self.ABSENT)
        self.run_cli("start", "t-1", "goal", "--blocks", blocks,
                     "--repo", self.repo)
        self.run_cli("compile", blocks, "--task", "t-1",
                     "--repo", self.repo)
        _code, p = self.run_cli("reserve", "t-1", "--batch", "1",
                                "--repo", self.repo)
        plan = p["wake"]
        self.probe(self.RUNNING)
        code, p = self.run_cli("wake", "t-1", "--armed",
                               plan["carrier_id"], "--wake-at",
                               plan["wake_at"], "--repo", self.repo)
        self.assertEqual(code, 0, p)
        self.assertEqual(p["liveness"], "running")
        code, p = self.run_cli("reserve", "t-1", "--batch", "1",
                               "--repo", self.repo)
        self.assertEqual(code, 0, p)
        self.assertEqual(p["continuity"]["state"], "armed")
        self.assertEqual(p["continuity"]["liveness"], "running")

    def test_reserve_armed_but_carrier_absent(self):
        # 3) 武装了但载体进程不在：reserve 仍拒绝（carrier_not_running），
        #    wake 是新鲜的后台计划（载体 id 与武装的不一样）
        self.real_gate()
        blocks = self.blocks_file()
        self.probe(self.ABSENT)
        self.run_cli("start", "t-1", "goal", "--blocks", blocks,
                     "--repo", self.repo)
        self.run_cli("compile", blocks, "--task", "t-1",
                     "--repo", self.repo)
        _code, p = self.run_cli("reserve", "t-1", "--batch", "1",
                                "--repo", self.repo)
        plan = p["wake"]
        self.probe(self.RUNNING)
        self.run_cli("wake", "t-1", "--armed", plan["carrier_id"],
                     "--wake-at", plan["wake_at"], "--repo", self.repo)
        self.probe(self.ABSENT)
        code, p = self.run_cli("reserve", "t-1", "--batch", "1",
                               "--repo", self.repo)
        self.assertEqual(code, 2, p)
        self.assertEqual(p["continuity"]["reason"], "carrier_not_running")
        self.assertEqual(p["wake"]["action"], "background")
        self.assertNotEqual(p["wake"]["carrier_id"],
                            plan["carrier_id"])
        loaded = state.load_state(self.repo, "t-1")
        self.assertEqual(loaded["batches"][0]["reservation"], "none")

    def test_verify_carrier_off_skips_probe(self):
        # 4) verify_carrier 关闭：wake --armed 不探针（liveness None），
        #    reserve 照常放行（探针缺席也放行——配置声明了不核实）
        self.real_gate()
        self.write_json(Path(".glm-conductor") / "config.json",
                        {"verify_carrier": False})
        probe_mock = self.probe(self.ABSENT)
        blocks = self.blocks_file()
        self.run_cli("start", "t-1", "goal", "--blocks", blocks,
                     "--repo", self.repo)
        self.run_cli("compile", blocks, "--task", "t-1",
                     "--repo", self.repo)
        code, p = self.run_cli("wake", "t-1", "--armed", "bg-x",
                               "--wake-at", EXPECTED_WAKE_AT,
                               "--repo", self.repo)
        self.assertEqual(code, 0, p)
        self.assertIsNone(p["liveness"])
        probe_mock.assert_not_called()
        code, p = self.run_cli("reserve", "t-1", "--batch", "1",
                               "--repo", self.repo)
        self.assertEqual(code, 0, p)
        self.assertEqual(p["continuity"]["state"], "armed")
        probe_mock.assert_not_called()

    def test_reserve_waived_no_reset_at(self):
        # 5) 规划不出计时器（reset_at None）：reserve 放行，判定
        #    waived / no_reset_at（插件自己给不出计时器，闸门不拦）
        self.real_gate()
        self.probe(self.ABSENT)
        blocks = self.blocks_file()
        self.run_cli("start", "t-1", "goal", "--blocks", blocks,
                     "--repo", self.repo)
        self.run_cli("compile", blocks, "--task", "t-1",
                     "--repo", self.repo)
        with patch_window(dict(FIXED_WINDOW, reset_at=None)):
            code, p = self.run_cli("reserve", "t-1", "--batch", "1",
                                   "--repo", self.repo)
        self.assertEqual(code, 0, p)
        self.assertEqual(p["continuity"]["state"], "waived")
        self.assertEqual(p["continuity"]["reason"], "no_reset_at")

    def test_wake_armed_carrier_absent_refused(self):
        # 6) wake --armed 探针缺席 → 退出码 2，错误点名载体与 process；
        #    任务块保持未武装
        self.real_gate()
        self.probe(self.ABSENT)
        blocks = self.blocks_file()
        self.run_cli("start", "t-1", "goal", "--blocks", blocks,
                     "--repo", self.repo)
        code, p = self.run_cli("wake", "t-1", "--armed", "bg-42",
                               "--wake-at", EXPECTED_WAKE_AT,
                               "--repo", self.repo)
        self.assertEqual(code, 2, p)
        self.assertIn("bg-42", p["error"])
        self.assertIn("process", p["error"])
        loaded = state.load_state(self.repo, "t-1")
        self.assertEqual(loaded["resume"]["wake_state"], "none")

    def test_wake_pre_task_plan(self):
        # 7) plan 形态：scope pre_task + 后台计划；message 自带载体命
        #    令；auto_resume 关闭 → none / manual
        self.real_gate()
        code, p = self.run_cli("wake", "--pre-task", "--repo", self.repo)
        self.assertEqual(code, 0, p)
        self.assertEqual(p["scope"], "pre_task")
        self.assertEqual(p["action"], "background")
        self.assertEqual(p["delay_seconds"], 3900)
        self.assertTrue(p["message"].startswith(
            "[glm-conductor wake] pre-task timer: run python3"))
        self.assertIn(" --carrier %s " % p["carrier_id"], p["message"])
        self.assertEqual(p["command"],
                         "sleep %d; echo '%s'" % (p["delay_seconds"],
                                                  p["message"]))
        self.write_json(Path(".glm-conductor") / "config.json",
                        {"auto_resume": False})
        code, p = self.run_cli("wake", "--pre-task", "--repo", self.repo)
        self.assertEqual(code, 0, p)
        self.assertEqual(p["action"], "none")
        self.assertEqual(p["reason"], "manual")

    def test_pre_task_register_then_start_adopts(self):
        # 8) register（探针 running）→ start 收编：文件摘除、任务块带
        #    收编的载体武装、wake == adopted、任务卡点名收编
        self.real_gate()
        self.probe(self.RUNNING)
        code, p = self.run_cli("wake", "--pre-task", "--armed", "pre-c1",
                               "--wake-at", EXPECTED_WAKE_AT,
                               "--repo", self.repo)
        self.assertEqual(code, 0, p)
        self.assertEqual(p, {"scope": "pre_task", "action": "armed",
                             "carrier_id": "pre-c1",
                             "wake_at": EXPECTED_WAKE_AT,
                             "liveness": "running"})
        timer_path = Path(self.repo, ".glm-conductor",
                          continuity.PRE_TASK_FILE_NAME)
        self.assertTrue(timer_path.exists())
        code, p = self.run_cli("start", "t-1", "goal", "--blocks",
                               self.blocks_file(), "--repo", self.repo)
        self.assertEqual(code, 0, p)
        self.assertEqual(
            p["wake"],
            {"action": "adopted", "carrier_id": "pre-c1",
             "wake_at": EXPECTED_WAKE_AT})
        self.assertFalse(timer_path.exists())
        self.assertEqual(p["resume"]["carrier_id"], "pre-c1")
        self.assertEqual(p["resume"]["wake_state"], "armed")
        self.assertIn("pre-task timer taken over", p["task_card"])

    def test_pre_task_expired_timer_not_adopted(self):
        # 9) 已到点的任务前计时器：start 不收编——照旧规划新计时器
        #    （载体 id 不同），记录摘除
        self.real_gate()
        self.probe(self.RUNNING)
        code, p = self.run_cli("wake", "--pre-task", "--armed", "pre-old",
                               "--wake-at", "2026-08-01T00:00:00.000Z",
                               "--repo", self.repo)
        self.assertEqual(code, 0, p)
        timer_path = Path(self.repo, ".glm-conductor",
                          continuity.PRE_TASK_FILE_NAME)
        self.assertTrue(timer_path.exists())
        code, p = self.run_cli("start", "t-1", "goal", "--blocks",
                               self.blocks_file(), "--repo", self.repo)
        self.assertEqual(code, 0, p)
        self.assertEqual(p["wake"]["action"], "background")
        self.assertNotEqual(p["wake"]["carrier_id"], "pre-old")
        self.assertFalse(timer_path.exists())

    def test_wake_pre_task_fired_and_stale(self):
        # 10) fired 形态：记录与给定 id 一致 → stale False、记录摘除、
        #     tasks 空时提示「还没有任务」；未知 id → stale True、记录
        #     不摘除
        self.real_gate()
        self.probe(self.RUNNING)
        code, p = self.run_cli("wake", "--pre-task", "--armed", "pre-c2",
                               "--wake-at", EXPECTED_WAKE_AT,
                               "--repo", self.repo)
        self.assertEqual(code, 0, p)
        timer_path = Path(self.repo, ".glm-conductor",
                          continuity.PRE_TASK_FILE_NAME)
        code, p = self.run_cli("wake", "--pre-task", "--carrier",
                               "pre-c2", "--repo", self.repo)
        self.assertEqual(code, 0, p)
        self.assertEqual(p, {"scope": "pre_task", "action": "fired",
                             "carrier_id": "pre-c2", "stale": False,
                             "tasks": [],
                             "hint": messages.CLI_WAKE_PRE_TASK_HINT_NONE})
        self.assertFalse(timer_path.exists())
        # 未知 id：stale True，记录保留在盘上
        self.run_cli("wake", "--pre-task", "--armed", "pre-c3",
                     "--wake-at", EXPECTED_WAKE_AT, "--repo", self.repo)
        code, p = self.run_cli("wake", "--pre-task", "--carrier",
                               "other-id", "--repo", self.repo)
        self.assertEqual(code, 0, p)
        self.assertIs(p["stale"], True)
        self.assertTrue(timer_path.exists())

    def test_wake_patrol_when_run_in_flight(self):
        # 11) run 在途（next_action running）→ 到点唤醒走巡视档：零计
        #     数、照常给再武装计划、journal 末事件 wake_patrol
        self.real_gate()
        blocks = self.blocks_file()
        self.probe(self.ABSENT)
        self.run_cli("start", "t-1", "goal", "--blocks", blocks,
                     "--repo", self.repo)
        self.run_cli("compile", blocks, "--task", "t-1",
                     "--repo", self.repo)
        _code, p = self.run_cli("reserve", "t-1", "--batch", "1",
                                "--repo", self.repo)
        plan = p["wake"]
        self.probe(self.RUNNING)
        self.run_cli("wake", "t-1", "--armed", plan["carrier_id"],
                     "--wake-at", plan["wake_at"], "--repo", self.repo)
        self.run_cli("reserve", "t-1", "--batch", "1", "--repo", self.repo)
        self.run_cli("launch", "t-1", "run-1", "--batch", "1",
                     "--repo", self.repo)
        code, p = self.run_cli("wake", "t-1", "--resume",
                               "--carrier", plan["carrier_id"],
                               "--repo", self.repo)
        self.assertEqual(code, 0, p)
        self.assertEqual(p["action"], "patrol")
        self.assertEqual(p["count"], 0)
        self.assertEqual(p["max"], 3)
        self.assertEqual(p["rearm"]["action"], "background")
        self.assertEqual(p["next_action"], "running")
        events = journal.read_events(self.repo, "t-1")
        self.assertEqual(events[-1]["event"], "wake_patrol")

    def test_wake_counted_when_await_submit(self):
        # 12) 唤醒到点任务在 await_submit（无批次、有活要派）→ 计数档
        #     resume：count 1
        self.real_gate()
        self.probe(self.RUNNING)
        self.run_cli("start", "t-1", "goal", "--blocks",
                     self.blocks_file(), "--repo", self.repo)
        self.run_cli("wake", "t-1", "--armed", "c-1", "--wake-at",
                     EXPECTED_WAKE_AT, "--repo", self.repo)
        code, p = self.run_cli("wake", "t-1", "--resume", "--carrier",
                               "c-1", "--repo", self.repo)
        self.assertEqual(code, 0, p)
        self.assertEqual(p["action"], "resume")
        self.assertEqual(p["count"], 1)

    def test_wake_pre_task_usage_refusals(self):
        # 13) --pre-task 与位置参数 / --resume / --wait / 裸 --wake-at /
        #     --carrier+--armed 同给 → 一律用法拒绝（退出码 2）
        self.real_gate()
        for args in (
                ("wake", "--pre-task", "t-1"),
                ("wake", "--pre-task", "--resume"),
                ("wake", "--pre-task", "--wait"),
                ("wake", "--pre-task", "--wake-at", EXPECTED_WAKE_AT),
                ("wake", "--pre-task", "--carrier", "a", "--armed", "b",
                 "--wake-at", EXPECTED_WAKE_AT),
        ):
            code, p = self.run_cli(*args, "--repo", self.repo)
            self.assertEqual(code, 2, (args, p))
            self.assertIn("error", p)

    def test_doctor_timer_probe_check_names(self):
        # 14) doctor 检查名清单恰含 timer_probe（quota 之后）
        self.real_gate()
        self.probe(self.UNKNOWN)
        code, p = self.run_cli("doctor", "--repo", self.repo)
        self.assertEqual(code, 0, p)
        self.assertTrue(p["ok"])
        names = [c["name"] for c in p["checks"]]
        self.assertEqual(names, ["python", "plugin_root", "hooks_manifest",
                                 "config", "auto_approve", "ledger",
                                 "writer_guard", "quota", "timer_probe",
                                 "agent_overrides", "roles"])
        probe_check = [c for c in p["checks"]
                       if c["name"] == "timer_probe"][0]
        self.assertEqual(probe_check["status"], "warn")

    def test_wake_patrol_ready_to_finish_no_rearm(self):
        # 15) ready_to_finish 的任务（验收通过 + 终审 ship 交付一致）到
        #     点唤醒：巡视档、rearm 换成 none / task_finishing
        self.real_gate()
        self.probe(self.ABSENT)
        nodes = [{"id": "impl-a", "objective": "Implement",
                  "depends_on": [], "ownership": ["src/a/**"]}]
        blocks = self.write_json("src/a/blocks.json", {"nodes": nodes})
        self.run_cli("start", "t-1", "goal", "--blocks", blocks,
                     "--repo", self.repo)
        self.run_cli("compile", blocks, "--task", "t-1",
                     "--repo", self.repo)
        _code, p = self.run_cli("reserve", "t-1", "--batch", "1",
                                "--repo", self.repo)
        plan = p["wake"]
        self.probe(self.RUNNING)
        self.run_cli("wake", "t-1", "--armed", plan["carrier_id"],
                     "--wake-at", plan["wake_at"], "--repo", self.repo)
        self.run_cli("reserve", "t-1", "--batch", "1", "--repo", self.repo)
        self.run_cli("launch", "t-1", "run-1", "--batch", "1",
                     "--repo", self.repo)
        result_blocks = self.write_json(
            "src/a/result-blocks.json",
            {"impl-a": {"status": "complete", "gate": "passed"}})
        self.run_cli("result", "t-1", "--batch", "1", "--run", "run-1",
                     "--state", "completed", "--source", "host_observed",
                     "--blocks", result_blocks, "--repo", self.repo)
        self.run_cli("validate", "t-1", "passed", "--summary", "ok",
                     "--repo", self.repo)
        self.run_cli("review", "t-1", "glm-reviewer", "ship",
                     "--repo", self.repo)
        code, p = self.run_cli("wake", "t-1", "--resume",
                               "--carrier", plan["carrier_id"],
                               "--repo", self.repo)
        self.assertEqual(code, 0, p)
        self.assertEqual(p["action"], "patrol")
        self.assertEqual(p["next_action"], "ready_to_finish")
        self.assertEqual(p["rearm"],
                         {"action": "none", "reason": "task_finishing"})

    def test_doctor_probe_absent_with_verify_carrier_off_ok(self):
        # 16) 探针 absent + 项目配置 verify_carrier 假：声明不核实不是
        #     待办——检查 ok，detail 点名 verify_carrier is off
        self.real_gate()
        self.probe(self.ABSENT)
        self.write_json(Path(".glm-conductor") / "config.json",
                        {"verify_carrier": False})
        code, p = self.run_cli("doctor", "--repo", self.repo)
        self.assertEqual(code, 0, p)
        self.assertTrue(p["ok"])
        check = [c for c in p["checks"] if c["name"] == "timer_probe"][0]
        self.assertEqual(check["status"], "ok")
        self.assertIn("verify_carrier is off", check["detail"])

    def test_doctor_popen_typeerror_stays_warn(self):
        # 17) 子进程起不出（Popen 以参数原因抛 TypeError，如
        #     sys.executable 报不出的解释器）：doctor 不炸——退出 0、
        #     顶层 ok 真；探针答 unknown + 默认配置仍是 warn。
        #     writer_guard 的 git 规范化与探针共用 subprocess.Popen，
        #     令 effective_git_timeout 归零（预算耗尽的合法回退：跳过
        #     spawn、realpath 兜底），doctor 路径上便只剩探针子进程这
        #     一处 Popen 调用
        self.real_gate()
        self.probe(self.UNKNOWN)
        popen_patch = mock.patch("subprocess.Popen", side_effect=TypeError)
        popen_patch.start()
        self.addCleanup(popen_patch.stop)
        git_patch = mock.patch("runtime.delivery.effective_git_timeout",
                               return_value=0)
        git_patch.start()
        self.addCleanup(git_patch.stop)
        code, p = self.run_cli("doctor", "--repo", self.repo)
        self.assertEqual(code, 0, p)
        self.assertTrue(p["ok"])
        check = [c for c in p["checks"] if c["name"] == "timer_probe"][0]
        self.assertEqual(check["status"], "warn")

    def test_doctor_popen_typeerror_with_verify_carrier_off_ok(self):
        # 18) 子进程起不出（Popen 抛 TypeError）+ verify_carrier 假：
        #     探针 absent 也无需处理——检查 ok，detail 点名
        #     verify_carrier is off（git 规范化的隔离同 17）
        self.real_gate()
        self.probe(self.ABSENT)
        popen_patch = mock.patch("subprocess.Popen", side_effect=TypeError)
        popen_patch.start()
        self.addCleanup(popen_patch.stop)
        git_patch = mock.patch("runtime.delivery.effective_git_timeout",
                               return_value=0)
        git_patch.start()
        self.addCleanup(git_patch.stop)
        self.write_json(Path(".glm-conductor") / "config.json",
                        {"verify_carrier": False})
        code, p = self.run_cli("doctor", "--repo", self.repo)
        self.assertEqual(code, 0, p)
        self.assertTrue(p["ok"])
        check = [c for c in p["checks"] if c["name"] == "timer_probe"][0]
        self.assertEqual(check["status"], "ok")
        self.assertIn("verify_carrier is off", check["detail"])

    def test_pre_task_line_taken_over_answers_as_task_wake(self):
        # 19) 必修路径：start 收编任务前计时器后，后台命令里的唤醒行到
        #     点应答 wake --pre-task --carrier <id> 找不到记录——载体被
        #     某未完成任务收编 → 按该任务的 wake <task_id> --resume
        #     --carrier <id> 应答（记账 + rearm），输出多带 line:
        #     "pre_task"；任务 wake_state 置 fired，journal 恰一条
        #     wake_resumed
        self.real_gate()
        self.probe(self.RUNNING)
        code, p = self.run_cli("wake", "--pre-task", "--armed", "pre-c1",
                               "--wake-at", EXPECTED_WAKE_AT,
                               "--repo", self.repo)
        self.assertEqual(code, 0, p)
        blocks = self.blocks_file()
        code, p = self.run_cli("start", "t-1", "goal", "--blocks", blocks,
                               "--repo", self.repo)
        self.assertEqual(code, 0, p)
        self.assertEqual(p["wake"]["action"], "adopted")
        self.run_cli("compile", blocks, "--task", "t-1", "--repo", self.repo)
        code, p = self.run_cli("reserve", "t-1", "--batch", "1",
                               "--repo", self.repo)
        self.assertEqual(code, 0, p)
        code, p = self.run_cli("wake", "--pre-task", "--carrier", "pre-c1",
                               "--repo", self.repo)
        self.assertEqual(code, 0, p)
        self.assertEqual(p["task_id"], "t-1")
        self.assertEqual(p["line"], "pre_task")
        self.assertEqual(p["action"], "resume")
        self.assertEqual(p["count"], 1)
        self.assertEqual(p["max"], 3)
        self.assertIsInstance(p["rearm"], dict)
        self.assertEqual(p["rearm"]["action"], "background")
        loaded = state.load_state(self.repo, "t-1")
        self.assertEqual(loaded["resume"]["wake_state"], "fired")
        events = journal.read_events(self.repo, "t-1")
        self.assertEqual(
            [e.get("event") for e in events].count("wake_resumed"), 1)

    def test_pre_task_line_taken_over_patrols_when_run_in_flight(self):
        # 20) 同必修路径，但唤醒行到点时 run 已绑定且在途：巡视档——
        #     action patrol、count 0、journal 恰一条 wake_patrol、
        #     rearm 照常给后台计划、输出带 line: "pre_task"
        self.real_gate()
        self.probe(self.RUNNING)
        code, p = self.run_cli("wake", "--pre-task", "--armed", "pre-c2",
                               "--wake-at", EXPECTED_WAKE_AT,
                               "--repo", self.repo)
        self.assertEqual(code, 0, p)
        blocks = self.blocks_file()
        code, p = self.run_cli("start", "t-1", "goal", "--blocks", blocks,
                               "--repo", self.repo)
        self.assertEqual(code, 0, p)
        self.run_cli("compile", blocks, "--task", "t-1", "--repo", self.repo)
        code, p = self.run_cli("reserve", "t-1", "--batch", "1",
                               "--repo", self.repo)
        self.assertEqual(code, 0, p)
        self.run_cli("launch", "t-1", "run-1", "--batch", "1",
                     "--repo", self.repo)
        code, p = self.run_cli("wake", "--pre-task", "--carrier", "pre-c2",
                               "--repo", self.repo)
        self.assertEqual(code, 0, p)
        self.assertEqual(p["task_id"], "t-1")
        self.assertEqual(p["line"], "pre_task")
        self.assertEqual(p["action"], "patrol")
        self.assertEqual(p["count"], 0)
        self.assertIsInstance(p["rearm"], dict)
        self.assertEqual(p["rearm"]["action"], "background")
        events = journal.read_events(self.repo, "t-1")
        self.assertEqual(
            [e.get("event") for e in events].count("wake_patrol"), 1)

    def test_pre_task_line_unknown_carrier_stays_stale_without_keys(self):
        # 21) 既不在记录里也不被任何任务收编的载体 id：stale 的到点答
        #     案保持原键集（不带 line / task_id 键），退出码 0，零记账
        self.real_gate()
        self.probe(self.RUNNING)
        blocks = self.blocks_file()
        self.run_cli("start", "t-1", "goal", "--blocks", blocks,
                     "--repo", self.repo)
        code, p = self.run_cli("wake", "--pre-task", "--carrier", "no-such",
                               "--repo", self.repo)
        self.assertEqual(code, 0, p)
        self.assertIs(p["stale"], True)
        self.assertNotIn("line", p)
        self.assertNotIn("task_id", p)
        self.assertTrue(p["tasks"])
        loaded = state.load_state(self.repo, "t-1")
        self.assertEqual(loaded["resume"]["count"], 0)
        self.assertEqual(loaded["resume"]["wake_state"], "none")
        events = journal.read_events(self.repo, "t-1")
        self.assertEqual(
            [e.get("event") for e in events
             if e.get("event") in ("wake_resumed", "wake_patrol")], [])

    def test_pre_task_stale_hint_by_task_list(self):
        # 22) stale 答案的 hint：账本没有任务 → CLI_WAKE_PRE_TASK_HINT_
        #     NONE；有未完成任务 → CLI_WAKE_PRE_TASK_HINT_TASKS
        self.real_gate()
        self.probe(self.RUNNING)
        code, p = self.run_cli("wake", "--pre-task", "--carrier", "no-such",
                               "--repo", self.repo)
        self.assertEqual(code, 0, p)
        self.assertIs(p["stale"], True)
        self.assertEqual(p["hint"],
                         messages.CLI_WAKE_PRE_TASK_HINT_NONE)
        self.run_cli("start", "t-1", "goal", "--blocks", self.blocks_file(),
                     "--repo", self.repo)
        code, p = self.run_cli("wake", "--pre-task", "--carrier", "no-such",
                               "--repo", self.repo)
        self.assertEqual(code, 0, p)
        self.assertIs(p["stale"], True)
        self.assertEqual(p["hint"],
                         messages.CLI_WAKE_PRE_TASK_HINT_TASKS)
        self.assertTrue(p["tasks"])

    def test_wake_armed_checks_task_before_probe(self):
        # 23) --armed 先看任务再探针：缺任务 → 缺任务消息、探针未发起；
        #     手动模式任务（--no-resume 起）→ manual 错误、探针未发起
        self.real_gate()
        probe_mock = self.probe(self.RUNNING)
        code, p = self.run_cli("wake", "ghost", "--armed", "bg-1",
                               "--wake-at", EXPECTED_WAKE_AT,
                               "--repo", self.repo)
        self.assertEqual(code, 2, p)
        self.assertIn("does not exist", p["error"])
        probe_mock.assert_not_called()
        self.run_cli("start", "t-1", "goal", "--blocks", self.blocks_file(),
                     "--no-resume", "--repo", self.repo)
        code, p = self.run_cli("wake", "t-1", "--armed", "bg-2",
                               "--wake-at", EXPECTED_WAKE_AT,
                               "--repo", self.repo)
        self.assertEqual(code, 2, p)
        self.assertIn("manual", p["error"])
        probe_mock.assert_not_called()

    def test_wake_resume_without_carrier_counts_only_work(self):
        # 24) 不带载体的 --resume：run 在途 → 巡视档（action patrol、
        #     count 不动、零记账）；run 完成未验收（await_accept）→
        #     计数档 resume、count 加一（夹具旁路面：闸门判定不在本
        #     用例范围，预约无需计时器）
        blocks = self.blocks_file()
        self.run_cli("start", "t-1", "goal", "--blocks", blocks,
                     "--repo", self.repo)
        self.run_cli("compile", blocks, "--task", "t-1", "--repo", self.repo)
        self.run_cli("reserve", "t-1", "--batch", "1", "--repo", self.repo)
        self.run_cli("launch", "t-1", "run-1", "--batch", "1",
                     "--repo", self.repo)
        code, p = self.run_cli("wake", "t-1", "--resume", "--repo",
                               self.repo)
        self.assertEqual(code, 0, p)
        self.assertEqual(p["action"], "patrol")
        self.assertEqual(p["count"], 0)
        loaded = state.load_state(self.repo, "t-1")
        self.assertEqual(loaded["resume"]["count"], 0)
        events = journal.read_events(self.repo, "t-1")
        self.assertEqual(
            [e.get("event") for e in events
             if e.get("event") in ("wake_resumed", "wake_patrol")], [])
        # run 完成未验收：await_accept 是派活动作 → 计数档
        self.run_cli("start", "t-2", "goal", "--blocks", blocks,
                     "--repo", self.repo)
        self.run_cli("compile", blocks, "--task", "t-2", "--repo", self.repo)
        self.run_cli("reserve", "t-2", "--batch", "1", "--repo", self.repo)
        self.run_cli("launch", "t-2", "run-2", "--batch", "1",
                     "--repo", self.repo)
        result_blocks = self.write_json(
            "src/a/result-blocks.json",
            {"impl-a": {"status": "complete", "gate": "passed"}})
        self.run_cli("result", "t-2", "--batch", "1", "--run", "run-2",
                     "--state", "completed", "--source", "host_observed",
                     "--blocks", result_blocks, "--repo", self.repo)
        code, p = self.run_cli("wake", "t-2", "--resume", "--repo",
                               self.repo)
        self.assertEqual(code, 0, p)
        self.assertEqual(p["action"], "resume")
        self.assertEqual(p["count"], 1)
        events = journal.read_events(self.repo, "t-2")
        self.assertEqual(
            [e.get("event") for e in events].count("wake_resumed"), 1)

    def test_reserve_resolves_window_online_only_when_planning_timer(self):
        # 25) reserve 的额度窗口只在需要规划计时器时在线解析：已武装
        #     （探针 running）→ 零 resolve_window 调用、预约成功；未
        #     武装 → 恰一次 resolve_window、拒绝行带 wake 后台计划
        self.real_gate()
        self.probe(self.RUNNING)
        blocks = self.blocks_file()
        self.run_cli("start", "t-1", "goal", "--blocks", blocks,
                     "--repo", self.repo)
        self.run_cli("compile", blocks, "--task", "t-1", "--repo", self.repo)
        code, p = self.run_cli("wake", "t-1", "--armed", "c-7",
                               "--wake-at", EXPECTED_WAKE_AT,
                               "--repo", self.repo)
        self.assertEqual(code, 0, p)
        with mock.patch("runtime.quota.resolver.resolve_window",
                        return_value=dict(FIXED_WINDOW)) as resolve_mock:
            code, p = self.run_cli("reserve", "t-1", "--batch", "1",
                                   "--repo", self.repo)
        resolve_mock.assert_not_called()
        self.assertEqual(code, 0, p)
        self.assertEqual(p["reservation"], "reserved")
        self.assertEqual(p["continuity"]["state"], "armed")
        # 未武装的任务：恰一次在线解析；拒绝行带现成的后台计划
        self.run_cli("start", "t-2", "goal", "--blocks", blocks,
                     "--repo", self.repo)
        self.run_cli("compile", blocks, "--task", "t-2", "--repo", self.repo)
        with mock.patch("runtime.quota.resolver.resolve_window",
                        return_value=dict(FIXED_WINDOW)) as resolve_mock:
            code, p = self.run_cli("reserve", "t-2", "--batch", "1",
                                   "--repo", self.repo)
        resolve_mock.assert_called_once()
        self.assertEqual(code, 2, p)
        self.assertEqual(p["reservation"], "none")
        self.assertEqual(p["continuity"]["state"], "unarmed")
        self.assertEqual(p["wake"]["action"], "background")

    def test_task_arm_carrier_not_running_names_verify_carrier_off(self):
        # 26) 载体缺席的登记拒绝消息带逃生通道：结尾点名 set verify_carrier
        #     to false（doctor 报本机进程表不带命令行时的开关）
        self.assertIn("set verify_carrier to false",
                      messages.TASK_ARM_CARRIER_NOT_RUNNING)

    def test_wake_armed_waiting_task_skips_probe(self):
        # 27) --armed 对等用户的任务不发起探针：--wait 置 waiting_user 后
        #     登记 → 直接交给 task.arm_wake 报等用户的原因（退出码 2），
        #     探针未发起（等用户期间计时器已被清掉，探针只会白跑）
        self.real_gate()
        probe_mock = self.probe(self.RUNNING)
        blocks = self.blocks_file()
        self.run_cli("start", "t-1", "goal", "--blocks", blocks,
                     "--repo", self.repo)
        code, p = self.run_cli("wake", "t-1", "--wait", "--repo", self.repo)
        self.assertEqual(code, 0, p)
        code, p = self.run_cli("wake", "t-1", "--armed", "bg-x",
                               "--wake-at", EXPECTED_WAKE_AT,
                               "--repo", self.repo)
        self.assertEqual(code, 2, p)
        self.assertEqual(p["error"], messages.TASK_ARM_WAITING_USER % "t-1")
        probe_mock.assert_not_called()

    def test_wake_armed_terminal_task_skips_probe(self):
        # 28) --armed 对终态任务不发起探针：finish cancel 收尾任务（无
        #     在途批次 → 直接进 cancelled）后登记 → 直接交给
        #     task.arm_wake 报终态冻结的原因（退出码 2），探针未发起
        #     （终态不再登记，探针只会白跑）
        self.real_gate()
        probe_mock = self.probe(self.RUNNING)
        blocks = self.blocks_file()
        self.run_cli("start", "t-1", "goal", "--blocks", blocks,
                     "--repo", self.repo)
        code, p = self.run_cli("finish", "t-1", "cancel", "--repo",
                               self.repo)
        self.assertEqual(code, 0, p)
        code, p = self.run_cli("wake", "t-1", "--armed", "bg-x",
                               "--wake-at", EXPECTED_WAKE_AT,
                               "--repo", self.repo)
        self.assertEqual(code, 2, p)
        st = state.load_state(self.repo, "t-1")
        self.assertEqual(
            p["error"],
            messages.TASK_TERMINAL_FROZEN
            % ("arm_wake", "t-1", st.get("status")))
        probe_mock.assert_not_called()


class TestConfig(CliCase):

    def test_config_list_without_file(self):
        code, p = self.run_cli("config", "list", "--repo", self.repo)
        self.assertEqual(code, 0)
        self.assertEqual(
            sorted(p.keys()), ["config", "file", "path", "scope",
                               "sources"])
        self.assertEqual(p["scope"], "project")
        self.assertEqual(p["file"], None)
        self.assertEqual(p["config"], config.load_config(self.repo))
        self.assertEqual(sorted(p["sources"].keys()),
                         sorted(config.DEFAULTS))
        self.assertTrue(
            all(value == "default" for value in p["sources"].values()))

    def test_config_list_with_existing_file(self):
        self.write_json(Path(".glm-conductor") / "config.json",
                        {"max_resumes": 4})
        code, p = self.run_cli("config", "list", "--repo", self.repo)
        self.assertEqual(code, 0)
        self.assertEqual(p["file"], {"max_resumes": 4})
        self.assertEqual(p["config"]["max_resumes"], 4)
        self.assertEqual(p["sources"]["max_resumes"], "project")

    def test_config_get_value_and_unknown_key(self):
        code, p = self.run_cli("config", "get", "worker_model",
                               "--repo", self.repo)
        self.assertEqual(code, 0)
        self.assertEqual(sorted(p.keys()),
                         ["exists", "key", "path", "scope", "source",
                          "value"])
        self.assertEqual(p["value"], config.DEFAULTS["worker_model"])
        # 无项目配置文件：exists 为假；两级都没写 → source == "default"
        self.assertIs(p["exists"], False)
        self.assertEqual(p["source"], "default")
        code, p = self.run_cli("config", "get", "bogus_key",
                               "--repo", self.repo)
        self.assertEqual(code, 2)
        self.assertIn("not editable", p["error"])

    def test_config_get_source_user_only_value(self):
        # 只有用户级值（无项目文件）→ source == "user"、exists 为假；
        # --user 作用于用户级文件（存在 → exists 为真）且 source 仍取
        # 生效值的真实来源
        self.run_cli("config", "set", "max_resumes", "5", "--user",
                     "--repo", self.repo)
        code, p = self.run_cli("config", "get", "max_resumes",
                               "--repo", self.repo)
        self.assertEqual(code, 0, p)
        self.assertEqual(p["scope"], "project")
        self.assertIs(p["exists"], False)
        self.assertEqual(p["source"], "user")
        self.assertEqual(p["value"], 5)
        code, p = self.run_cli("config", "get", "max_resumes", "--user",
                               "--repo", self.repo)
        self.assertEqual(code, 0, p)
        self.assertEqual(p["scope"], "user")
        self.assertIs(p["exists"], True)
        self.assertEqual(p["source"], "user")

    def test_config_get_source_project_override(self):
        # 项目文件覆盖 → source == "project"、exists 为真；--user 给出
        # 时 path 仍指用户级文件（不存在 → exists 为假），但 source
        # 如实报告生效值来自 project
        self.run_cli("config", "set", "max_resumes", "7", "--repo",
                     self.repo)
        code, p = self.run_cli("config", "get", "max_resumes",
                               "--repo", self.repo)
        self.assertEqual(code, 0, p)
        self.assertIs(p["exists"], True)
        self.assertEqual(p["source"], "project")
        self.assertEqual(p["value"], 7)
        code, p = self.run_cli("config", "get", "max_resumes", "--user",
                               "--repo", self.repo)
        self.assertEqual(code, 0, p)
        self.assertEqual(p["scope"], "user")
        self.assertIs(p["exists"], False)
        self.assertEqual(p["source"], "project")

    def test_config_get_source_default_when_neither_level_sets(self):
        # 两级都没写 → source == "default"、exists 为假（两个文件都不存在）
        code, p = self.run_cli("config", "get", "auto_resume",
                               "--repo", self.repo)
        self.assertEqual(code, 0, p)
        self.assertIs(p["exists"], False)
        self.assertEqual(p["source"], "default")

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

    def test_config_set_deep_copy_protects_defaults(self):
        # 深拷贝防线：改 config set 返回值里的嵌套清单不污染 DEFAULTS
        code, p = self.run_cli("config", "set", "trusted_workspaces",
                               json.dumps([self.repo]), "--user",
                               "--repo", self.repo)
        self.assertEqual(code, 0, p)
        returned = p["config"]
        self.assertEqual(returned["trusted_workspaces"], [self.repo])
        returned["trusted_workspaces"].append("polluted")
        returned["peak_days"].append(9)
        self.assertEqual(config.DEFAULTS["trusted_workspaces"], [])
        self.assertEqual(config.DEFAULTS["peak_days"], [1, 2, 3, 4, 5])
        # 后续读取也干净（未发生共享可变对象泄漏）
        code, p = self.run_cli("config", "get", "trusted_workspaces",
                               "--repo", self.repo)
        self.assertEqual(code, 0)
        self.assertEqual(p["value"], [self.repo])

    def test_config_set_user_only_key_rejected_at_project_level(self):
        # trusted_workspaces 只认用户级文件：项目级 set → 请求拒绝
        code, p = self.run_cli("config", "set", "trusted_workspaces",
                               json.dumps([self.repo]), "--repo", self.repo)
        self.assertEqual(code, 2)
        self.assertIn("user-level", p["error"])
        self.assertIn("--user", p["error"])
        self.assertFalse(os.path.isfile(
            os.path.join(self.repo, ".glm-conductor", "config.json")))

    def test_config_set_auto_approve_null_rejected(self):
        # L1 前置核对：conductor config set 从不写 null —— null 经
        # validate_config 被拒（退出码 2）、零写盘
        code, p = self.run_cli("config", "set", "auto_approve_workflow",
                               "null", "--repo", self.repo)
        self.assertEqual(code, 2)
        self.assertIn("auto_approve_workflow", p["error"])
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
        self.assertTrue(os.path.isfile(os.path.join(home, "config.json")))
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
        code, p = self.run_cli("config", "trust", "--repo", self.repo)
        self.assertEqual(code, 2)
        code, p = self.run_cli("config", "trust", "bogus", "--repo",
                               self.repo)
        self.assertEqual(code, 2)

    def test_config_trust_on_off_list_roundtrip(self):
        home = os.environ[config.ENV_HOME]
        # on：把规范根加入用户级清单；输出键集合恰六键
        code, p = self.run_cli("config", "trust", "on", "--repo", self.repo)
        self.assertEqual(code, 0, p)
        self.assertEqual(sorted(p.keys()),
                         ["already", "path", "scope", "trusted",
                          "trusted_workspaces", "workspace"])
        self.assertEqual(p["scope"], "user")
        self.assertEqual(p["path"], str(config.user_config_path()))
        self.assertIs(p["trusted"], True)
        self.assertIs(p["already"], False)
        self.assertEqual(p["trusted_workspaces"],
                         [config.canonical_workspace(self.repo)])
        # 用户级文件已创建，项目级文件不被创建（只动用户级文件）
        self.assertTrue(os.path.isfile(os.path.join(home, "config.json")))
        self.assertFalse(os.path.isfile(
            os.path.join(self.repo, ".glm-conductor", "config.json")))
        # 重复 on：已在清单 → 不写盘（文件字节不变）、already: true
        before = Path(home, "config.json").read_bytes()
        code, p = self.run_cli("config", "trust", "on", "--repo",
                               self.repo)
        self.assertEqual(code, 0, p)
        self.assertIs(p["already"], True)
        self.assertEqual(p["trusted_workspaces"],
                         [config.canonical_workspace(self.repo)])
        self.assertEqual(Path(home, "config.json").read_bytes(), before)
        # list：输出键集合恰四键；逐条给原文 / 规范 / 是否存在
        code, p = self.run_cli("config", "trust", "list", "--repo",
                               self.repo)
        self.assertEqual(code, 0, p)
        self.assertEqual(sorted(p.keys()),
                         ["path", "scope", "trusted_workspaces",
                          "workspaces"])
        self.assertEqual(p["scope"], "user")
        self.assertEqual(p["trusted_workspaces"],
                         [config.canonical_workspace(self.repo)])
        self.assertEqual(p["workspaces"], [{
            "path": config.canonical_workspace(self.repo),
            "canonical": config.canonical_workspace(self.repo),
            "exists": True,
        }])
        # off：删除与该工作区规范相等的条目 → 删到空
        code, p = self.run_cli("config", "trust", "off", "--repo",
                               self.repo)
        self.assertEqual(code, 0, p)
        self.assertEqual(sorted(p.keys()),
                         ["path", "removed", "scope", "trusted",
                          "trusted_workspaces", "workspace"])
        self.assertIs(p["trusted"], False)
        self.assertEqual(p["removed"], 1)
        self.assertEqual(p["trusted_workspaces"], [])
        # 删到空后再 off：零条目可删 → 不写盘（removed 0）
        before = Path(home, "config.json").read_bytes()
        code, p = self.run_cli("config", "trust", "off", "--repo",
                               self.repo)
        self.assertEqual(code, 0, p)
        self.assertEqual(p["removed"], 0)
        self.assertEqual(Path(home, "config.json").read_bytes(), before)
        # get 侧可见信任清单（用户级键）
        code, p = self.run_cli("config", "get", "trusted_workspaces",
                               "--repo", self.repo)
        self.assertEqual(code, 0)
        self.assertEqual(p["value"], [])

    def test_config_trust_user_flag_and_multi_entries(self):
        home = os.environ[config.ENV_HOME]
        # --user 给出即用法错误（trust 恒操作用户级文件）
        for extra in (["--user"], ["--user", "on"], ["on", "--user"]):
            code, p = self.run_cli("config", "trust", *extra, "on",
                                   "--repo", self.repo)
            self.assertEqual(code, 2, p)
            self.assertIn("trust", p["error"])
        # 清单已有别的条目 → on 保留既有条目；off 只删本工作区条目
        elsewhere = os.path.abspath(os.path.join("elsewhere", "repo"))
        with open(os.path.join(home, "config.json"), "w",
                  encoding="utf-8") as handle:
            json.dump({"trusted_workspaces": [elsewhere]}, handle)
        code, p = self.run_cli("config", "trust", "on", "--repo",
                               self.repo)
        self.assertEqual(code, 0, p)
        self.assertIs(p["already"], False)
        self.assertEqual(p["trusted_workspaces"],
                         [elsewhere,
                          config.canonical_workspace(self.repo)])
        # 项目级配置文件不被创建
        self.assertFalse(os.path.isfile(
            os.path.join(self.repo, ".glm-conductor", "config.json")))
        code, p = self.run_cli("config", "trust", "off", "--repo",
                               self.repo)
        self.assertEqual(code, 0, p)
        self.assertEqual(p["removed"], 1)
        self.assertEqual(p["trusted_workspaces"], [elsewhere])

    def test_config_set_peak_keys(self):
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
        # 非法形状被 validate_config 拒绝、零写盘
        cfg_path = config.project_config_path(self.repo)
        before = cfg_path.read_bytes()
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
                                 "writer_guard", "quota", "timer_probe",
                                 "agent_overrides", "roles"])
        ledger_check = [c for c in p["checks"] if c["name"] == "ledger"][0]
        self.assertEqual(ledger_check["status"], "ok")
        self.assertEqual(
            ledger_check["detail"],
            "0 non-terminal task(s); 0 corrupt ledger(s);"
            " 0 needs migration")
        self.assertEqual(p["quota"], FIXED_WINDOW)
        self.assertEqual(p["agent_overrides"], [])

    def test_doctor_config_capped_warn_names_keys(self):
        # 项目文件要求 git_push: true（用户级未设置）→ config 检查记
        # warn 并点名 git_push；warn 不是 fail（顶层 ok 不变），
        # auto_approve 检查不受影响
        self.write_json(Path(".glm-conductor") / "config.json",
                        {"git_push": True})
        code, p = self.run_cli("doctor", "--repo", self.repo)
        self.assertEqual(code, 0)
        self.assertTrue(p["ok"])
        config_check = [c for c in p["checks"] if c["name"] == "config"][0]
        self.assertEqual(config_check["status"], "warn")
        self.assertIn("git_push", config_check["detail"])
        self.assertIn("the user level is the ceiling",
                      config_check["detail"])
        auto_check = [c for c in p["checks"]
                      if c["name"] == "auto_approve"][0]
        self.assertEqual(auto_check["status"], "ok")
        self.assertEqual(auto_check["detail"], "conductor")

    def test_doctor_auto_approve_path_tier_warns(self):
        # M10：用户级 auto_approve_workflow = "path"（不查账本与信任清
        # 单的宽档）→ auto_approve 检查记 warn 并点名档位；warn 不是
        # fail（顶层 ok 不变），检查清单（名称与顺序）一字不动
        with open(os.path.join(self.home, "config.json"), "w",
                  encoding="utf-8") as handle:
            json.dump({"auto_approve_workflow": "path"}, handle)
        code, p = self.run_cli("doctor", "--repo", self.repo)
        self.assertEqual(code, 0)
        self.assertTrue(p["ok"])
        auto_check = [c for c in p["checks"]
                      if c["name"] == "auto_approve"][0]
        self.assertEqual(auto_check["status"], "warn")
        self.assertEqual(
            auto_check["detail"],
            "path approves any script file inside the repository"
            " without consulting the ledger or the user's trust list")
        names = [c["name"] for c in p["checks"]]
        self.assertEqual(names, ["python", "plugin_root",
                                 "hooks_manifest", "config", "auto_approve",
                                 "ledger", "writer_guard", "quota",
                                 "timer_probe", "agent_overrides", "roles"])

    def test_doctor_auto_approve_all_tier_warns(self):
        # M10：用户级 all → 同口径 warn，detail 点名档位
        with open(os.path.join(self.home, "config.json"), "w",
                  encoding="utf-8") as handle:
            json.dump({"auto_approve_workflow": "all"}, handle)
        code, p = self.run_cli("doctor", "--repo", self.repo)
        self.assertEqual(code, 0)
        self.assertTrue(p["ok"])
        auto_check = [c for c in p["checks"]
                      if c["name"] == "auto_approve"][0]
        self.assertEqual(auto_check["status"], "warn")
        self.assertEqual(
            auto_check["detail"],
            "all approves every submission without consulting the"
            " ledger or the user's trust list")

    def test_doctor_auto_approve_conductor_and_off_still_ok(self):
        # conductor / off 不是宽档 → auto_approve 检查保持今天的 ok
        for mode in ("conductor", "off"):
            with open(os.path.join(self.home, "config.json"), "w",
                      encoding="utf-8") as handle:
                json.dump({"auto_approve_workflow": mode}, handle)
            code, p = self.run_cli("doctor", "--repo", self.repo)
            self.assertEqual(code, 0)
            self.assertTrue(p["ok"])
            auto_check = [c for c in p["checks"]
                          if c["name"] == "auto_approve"][0]
            self.assertEqual(auto_check["status"], "ok")
            self.assertEqual(auto_check["detail"], mode)

    def test_doctor_config_ok_detail_without_project_file(self):
        # 无项目文件（capped 为空）→ config 检查保持今天的 ok 与 detail
        code, p = self.run_cli("doctor", "--repo", self.repo)
        self.assertEqual(code, 0)
        config_check = [c for c in p["checks"] if c["name"] == "config"][0]
        self.assertEqual(config_check["status"], "ok")
        self.assertEqual(config_check["detail"],
                         "merged config loaded (user + project layers)")

    def test_doctor_ledger_migration_hint(self):
        # needs_migration 非 0 → ledger 检查 warn 并点名目录（≤5 个）
        for name in ("t-old-1", "t-old-2"):
            task_dir = (Path(self.repo) / ".glm-conductor" / "tasks"
                        / name)
            task_dir.mkdir(parents=True)
            (task_dir / "state.json").write_text(
                json.dumps({"task_id": name, "goal": "g",
                            "status": "active"}), encoding="utf-8")
        code, p = self.run_cli("doctor", "--repo", self.repo)
        self.assertEqual(code, 0)
        self.assertTrue(p["ok"])  # warn 不是 fail
        ledger_check = [c for c in p["checks"] if c["name"] == "ledger"][0]
        self.assertEqual(ledger_check["status"], "warn")
        self.assertIn("2 needs migration", ledger_check["detail"])
        self.assertIn("t-old-1", ledger_check["detail"])
        self.assertIn("t-old-2", ledger_check["detail"])

    def test_doctor_ledger_migration_hint_truncates_at_five(self):
        for index in range(7):
            name = "t-old-%d" % index
            task_dir = (Path(self.repo) / ".glm-conductor" / "tasks"
                        / name)
            task_dir.mkdir(parents=True)
            (task_dir / "state.json").write_text(
                json.dumps({"task_id": name, "goal": "g",
                            "status": "active"}), encoding="utf-8")
        code, p = self.run_cli("doctor", "--repo", self.repo)
        self.assertEqual(code, 0)
        ledger_check = [c for c in p["checks"] if c["name"] == "ledger"][0]
        self.assertEqual(ledger_check["status"], "warn")
        self.assertIn("7 needs migration", ledger_check["detail"])
        self.assertIn("+2 more", ledger_check["detail"])

    def test_doctor_writer_guard_held_detail_has_no_run_id(self):
        blocks = self.blocks_file()
        self.run_cli("start", "t-1", "goal", "--blocks", blocks,
                     "--repo", self.repo)
        self.run_cli("compile", blocks, "--task", "t-1",
                     "--repo", self.repo)
        self.run_cli("reserve", "t-1", "--batch", "1", "--repo", self.repo)
        code, p = self.run_cli("doctor", "--repo", self.repo)
        self.assertEqual(code, 0)
        guard_check = [c for c in p["checks"]
                       if c["name"] == "writer_guard"][0]
        self.assertEqual(guard_check["detail"], "held by task t-1")
        self.assertNotIn("workflow_run_id", guard_check["detail"])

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
        # 高峰内（星期二 07:00Z = 15:00 UTC+8）quota detail 末尾追加
        # peak 提示（时钟经 cli._utc_now 注入固定）
        with mock.patch.object(cli, "_utc_now", return_value=PEAK_NOW):
            code, p = self.run_cli("doctor", "--repo", self.repo)
        self.assertEqual(code, 0)
        quota_check = [c for c in p["checks"]
                       if c["name"] == "quota"][0]
        self.assertEqual(quota_check["status"], "ok")
        self.assertTrue(quota_check["detail"].endswith(
            "; peak hours until 18:00 (UTC+8), automatic resumes wait"))

    def test_doctor_quota_no_peak_note_outside_window(self):
        outside_now = datetime(2026, 9, 1, 10, 0, tzinfo=timezone.utc)
        with mock.patch.object(cli, "_utc_now", return_value=outside_now):
            code, p = self.run_cli("doctor", "--repo", self.repo)
        self.assertEqual(code, 0)
        quota_check = [c for c in p["checks"]
                       if c["name"] == "quota"][0]
        self.assertNotIn("peak hours", quota_check["detail"])
        self.assertEqual(
            quota_check["detail"],
            "quota window status 'AVAILABLE' (remaining_percent 90.0,"
            " family zai)")


class TestHandoff(CliCase):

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

    def test_handoff_overview_shape(self):
        blocks = self.blocks_file()
        self.run_cli("start", "t-1", "goal", "--blocks", blocks,
                     "--repo", self.repo)
        code, p = self.run_cli("handoff", "--repo", self.repo)
        self.assertEqual(code, 0, p)
        self.assertEqual(sorted(p.keys()), ["markdown", "task_id"])
        self.assertIsNone(p["task_id"])
        self.assertIn("# Conductor handoff", p["markdown"])
        self.assertIn("Tasks: 1", p["markdown"])
        self.assertIn("- t-1: status active", p["markdown"])

    def test_handoff_markdown_sections_exactly(self):
        self.setup_full("t-1")
        code, p = self.run_cli("handoff", "t-1", "--repo", self.repo)
        self.assertEqual(code, 0, p)
        self.assertEqual(sorted(p.keys()), ["markdown", "task_id"])
        md = p["markdown"]
        headings = [line for line in md.split("\n")
                    if line.startswith("#")]
        self.assertEqual(headings, self.EXPECTED_SECTIONS)
        self.assertIn("# Conductor handoff: t-1", md)
        self.assertIn("start head:", md)
        self.assertIn("worktree: none", md)
        # Policy 小节逐键列出十四键；Roles 小节含 effective 与来源
        for key in state.POLICY_KEYS:
            self.assertIn("- %s: " % key, md)
        self.assertIn("- effective worker: ", md)
        self.assertIn("- source worker: ", md)
        # Batches 一行一批（号 / 类型 / 预约 / 提交 / run / 状态 / 停止原因）
        self.assertRegex(
            md, r"- #1 implement reservation=reserved submit=accepted")
        # Uncommitted evidence：三层计数 + 免责句
        self.assertIn("- index layer:", md)
        self.assertIn("- worktree layer:", md)
        self.assertIn("- untracked layer:", md)
        self.assertIn("not in Git history", md)
        self.assertIn("must not be treated as still valid", md)

    def test_handoff_out_writes_markdown_file(self):
        self.setup_full("t-1")
        out = os.path.join(self.repo, "handoff.md")
        code, p = self.run_cli("handoff", "t-1", "--out", out,
                               "--repo", self.repo)
        self.assertEqual(code, 0, p)
        self.assertEqual(sorted(p.keys()), ["format", "out", "task_id"])
        self.assertEqual(p["format"], "markdown")
        self.assertEqual(p["task_id"], "t-1")
        self.assertTrue(os.path.isabs(p["out"]))
        self.assertNotIn("\\", p["out"])
        written = Path(out).read_text(encoding="utf-8")
        self.assertTrue(written.endswith("\n"))
        self.assertIn("# Conductor handoff: t-1", written)

    def test_handoff_json_object(self):
        self.setup_full("t-1")
        code, p = self.run_cli("handoff", "t-1", "--json",
                               "--repo", self.repo)
        self.assertEqual(code, 0, p)
        self.assertEqual(sorted(p.keys()), ["handoff", "task_id"])
        obj = p["handoff"]
        for key in ("task_id", "goal", "repository", "policy", "roles",
                    "blocks", "batches", "validation", "review", "cancel",
                    "resume", "next_action", "uncommitted_evidence",
                    "spec", "commits", "conflicts"):
            self.assertIn(key, obj)
        self.assertEqual(obj["task_id"], "t-1")
        self.assertEqual(obj["next_action"], "await_review")
        self.assertEqual(sorted(obj["uncommitted_evidence"].keys()),
                         ["index", "untracked", "worktree"])

    def test_handoff_json_out_writes_json_file(self):
        self.setup_full("t-1")
        out = os.path.join(self.repo, "handoff.json")
        code, p = self.run_cli("handoff", "t-1", "--json", "--out", out,
                               "--repo", self.repo)
        self.assertEqual(code, 0, p)
        self.assertEqual(sorted(p.keys()), ["format", "out", "task_id"])
        self.assertEqual(p["format"], "json")
        with open(out, "r", encoding="utf-8") as handle:
            written = json.load(handle)
        self.assertEqual(written["task_id"], "t-1")
        self.assertIn("policy", written)

    def test_handoff_no_credentials_in_output(self):
        # 用户目录里的假凭据文件内容绝不出现在 handoff 输出里
        self.setup_full("t-1")
        secret = "super-secret-token-xyz-never-leak"
        with open(os.path.join(self.home, "credentials.json"), "w",
                  encoding="utf-8") as handle:
            json.dump({"api_key": secret}, handle)
        code, p = self.run_cli("handoff", "t-1", "--repo", self.repo)
        self.assertEqual(code, 0, p)
        self.assertNotIn(secret, p["markdown"])
        code, p = self.run_cli("handoff", "t-1", "--json",
                               "--repo", self.repo)
        self.assertEqual(code, 0)
        self.assertNotIn(secret, json.dumps(p["handoff"]))
        code, p = self.run_cli("handoff", "--repo", self.repo)
        self.assertEqual(code, 0)
        self.assertNotIn(secret, p["markdown"])

    def test_handoff_missing_task(self):
        code, p = self.run_cli("handoff", "ghost", "--repo", self.repo)
        self.assertEqual(code, 2)
        self.assertIn("does not exist", p["error"])

    def test_handoff_needs_migration_rejected(self):
        task_dir = Path(self.repo) / ".glm-conductor" / "tasks" / "t-old"
        task_dir.mkdir(parents=True)
        (task_dir / "state.json").write_text(
            json.dumps({"task_id": "t-old", "goal": "g",
                        "status": "active"}), encoding="utf-8")
        code, p = self.run_cli("handoff", "t-old", "--repo", self.repo)
        self.assertEqual(code, 2)
        self.assertIn("pre-3.2", p["error"])


class TestCommandsContract(CliCase):

    def test_unknown_command_exits_2_with_usage_on_stderr(self):
        code, p, err = self.run_cli_stderr("nope", "--repo", self.repo)
        self.assertEqual(code, 2)
        self.assertIn("error", p)
        self.assertIn("Usage:", err)
        self.assertIn("start <task_id>", err)
        self.assertIn("handoff", err)

    def test_no_args_exits_2_with_usage_on_stderr(self):
        code, p, err = self.run_cli_stderr("--repo", self.repo)
        self.assertEqual(code, 2)
        self.assertIn("Usage:", err)

    def test_commands_tuple_exactly_thirteen_sorted(self):
        self.assertEqual(
            cli.COMMANDS,
            ("compile", "config", "doctor", "finish", "handoff", "launch",
             "reserve", "result", "review", "start", "status", "validate",
             "wake"))
        self.assertEqual(len(cli.COMMANDS), 13)


class TestCliRobustness(CliCase):
    """p2-cli-robustness（M15 / L14 / M8 的 CLI 半边）：命令行在写盘
    之前拒绝坏输入，四个命令观察同一套角色定义。"""

    # 入口闸的坏任务 id 词汇（M8 的 CLI 半边）：穿越、路径拆裂、含
    # 空白、空串、隐藏文件样、下划线开头 / 内部下划线
    # （v3.3.0 清理：尾随换行 - 模式锚点 $ 曾匹配尾换行之前）
    BAD_TASK_IDS = ("../x", "a/b", "a b", "", ".hidden", "_x", "a_b", "a\n")

    def corrupt_resume(self, task_id, value):
        """把账本的 resume 块改写成任意 JSON 值（损坏形状夹具）。"""
        path = state.state_path(self.repo, task_id)
        payload = json.loads(path.read_text(encoding="utf-8"))
        payload["resume"] = value
        path.write_text(json.dumps(payload), encoding="utf-8")

    # —— L14：_parse_checks 的退出码前缀 ——
    def test_parse_checks_ascii_exit_code_prefix(self):
        # Unicode 上标数字不再被误判为退出码（原来 int("²") 会炸）；
        # 负退出码被识别；ASCII 十进制数字照常；阿拉伯-印度数字不是
        # ASCII 数字 → 不是退出码前缀
        checks = cli._parse_checks(
            ["² ls", "-1 ls", "12 ls", "٣ ls", "0 python3 -m unittest"])
        self.assertEqual(checks, [
            {"command": "² ls", "exit_code": None, "note": None},
            {"command": "ls", "exit_code": -1, "note": None},
            {"command": "ls", "exit_code": 12, "note": None},
            {"command": "٣ ls", "exit_code": None, "note": None},
            {"command": "python3 -m unittest",
             "exit_code": 0, "note": None},
        ])

    def test_parse_checks_no_code_forms_parse_as_today(self):
        # 接口红线：无前缀与 "0 " 前缀的既有形态不变
        self.assertEqual(
            cli._parse_checks(["echo one"]),
            [{"command": "echo one", "exit_code": None, "note": None}])
        self.assertEqual(
            cli._parse_checks(["0 python3 -m unittest tests.test_x"]),
            [{"command": "python3 -m unittest tests.test_x",
              "exit_code": 0, "note": None}])

    # —— L14：_parse_args 的 -- 终结符 ——
    def test_parse_args_double_dash_terminator(self):
        # 单独的 -- 结束旗标区：其后全部按位置参数收集，-- 本身不返回；
        # 作为值旗标取值的 -- 先被该旗标消费，到不了终结分支
        positions, flags, multi = cli._parse_args(
            "wake", ["a", "--", "--b", "c"])
        self.assertEqual(positions, ["a", "--b", "c"])
        self.assertEqual(flags, {})
        self.assertEqual(multi, {})
        positions, flags, multi = cli._parse_args(
            "validate", ["--findings", "--", "x"],
            value_flags=("--findings",))
        self.assertEqual(positions, ["x"])
        self.assertEqual(flags, {"--findings": "--"})
        self.assertEqual(multi, {})

    def test_parse_args_without_terminator_unchanged(self):
        # 接口红线：不带 -- 的既有解析逐位不变
        positions, flags, multi = cli._parse_args(
            "status", ["t-1", "--json"],
            value_flags=("--repo",), boolean_flags=("--json",))
        self.assertEqual(positions, ["t-1"])
        self.assertEqual(flags, {"--json": True})
        self.assertEqual(multi, {})
        positions, flags, multi = cli._parse_args(
            "validate", ["t-1", "passed",
                         "--commands", "0 python3 -m unittest",
                         "--commands", "echo one"],
            value_flags=("--repo", "--commands"), repeatable=("--commands",))
        self.assertEqual(positions, ["t-1", "passed"])
        self.assertEqual(flags, {"--commands": "echo one"})
        self.assertEqual(multi, {"--commands": [
            "0 python3 -m unittest", "echo one"]})

    # —— M15：wake --wait 的非 dict resume 块 ——
    def test_wake_wait_non_dict_resume_is_no_armed_carrier(self):
        blocks = self.blocks_file()
        code, p = self.run_cli("start", "t-wait", "goal", "--blocks",
                               blocks, "--repo", self.repo)
        self.assertEqual(code, 0, p)
        for bad in (None, []):
            self.corrupt_resume("t-wait", bad)
            # 领域层写入口按它自己的口径拒绝损坏账本（resume 必须是
            # JSON 对象——update_task_state 提交前的全量校验），本块
            # 只拥有 CLI 面：mock 写入，验证 CLI 对损坏形状不再崩溃
            # （退出码 0 + 无计时中载体）
            with mock.patch("runtime.task.set_status",
                            return_value={"status": "waiting_user"}):
                code, p = self.run_cli("wake", "t-wait", "--wait",
                                       "--repo", self.repo)
            self.assertEqual(code, 0, p)
            self.assertEqual(p["status"], "waiting_user")
            self.assertEqual(p["wake"], {"action": "none"})
            # 账本未被触碰（CLI 面零写盘；领域层拒绝是它自己的口径）
            self.assertEqual(state.load_state(self.repo, "t-wait")["resume"],
                             bad)
        # 不 mock 写入：领域层的干净拒绝（退出码 2、error 是校验消息）
        # ——M15 修的是 CLI 面的 AttributeError 退出码 1 崩溃
        self.corrupt_resume("t-wait", None)
        code, p = self.run_cli("wake", "t-wait", "--wait", "--repo",
                               self.repo)
        self.assertEqual(code, 2)
        self.assertIn("resume must be a JSON object", p["error"])

    # —— L14：_cmd_review 的错误路径 ——
    def test_review_reload_failure_keeps_original_refusal(self):
        blocks = self.blocks_file()
        self.run_cli("start", "t-rv", "goal", "--blocks", blocks,
                     "--repo", self.repo)
        self.run_cli("compile", blocks, "--task", "t-rv",
                     "--repo", self.repo)
        # record_review 抛 ValueError（原始拒绝），紧随的补充载入抛
        # OSError——原拒绝必须原样浮出（退出码 2），不被 reload 顶替
        real_load = state.load_state
        calls = []

        def flaky_load(repo, task_id):
            calls.append(task_id)
            if len(calls) == 1:
                return real_load(repo, task_id)
            raise OSError("simulated reload failure")

        with mock.patch("runtime.task.record_review",
                        side_effect=ValueError("refusal message")), \
                mock.patch("runtime.state.load_state",
                           side_effect=flaky_load):
            code, p = self.run_cli("review", "t-rv", "glm-reviewer",
                                   "ship", "--repo", self.repo)
        self.assertEqual(code, 2)
        self.assertEqual(p["error"], "refusal message")
        self.assertEqual(len(calls), 2)  # st_pre 读取 + 受保护的补充载入

    # —— M15：四个命令同一套角色观察路径 ——
    def test_role_paths_shared_by_start_status_doctor_handoff(self):
        # 工作区级 agent 文件钉了没有理由档的模型：start 卡（本就传全
        # 三个路径）不变，status / doctor / handoff（本块起补齐路径）
        # 带上同一条说明。env 注入：ZCODE_WORKSPACE_AGENTS 置空串（=
        # 缺省目录解析，测试不依赖机器环境），ZCODE_AGENTS_STATE 已由
        # 夹具钉进临时目录
        env_patch = mock.patch.dict(os.environ,
                                    {cli.WORKSPACE_AGENTS_ENV: ""})
        env_patch.start()
        self.addCleanup(env_patch.stop)
        self.write_text(Path(".zcode") / "agents" / "glm-reviewer.md",
                        "---\nname: glm-reviewer\ndescription: workspace"
                        " fixture\nmodel: \"account:team-x/model-x\"\n"
                        "---\n\nbody\n")
        blocks = self.blocks_file()
        code, p = self.run_cli("start", "t-rp", "goal", "--blocks", blocks,
                               "--no-resume", "--repo", self.repo)
        self.assertEqual(code, 0, p)
        note = "without a reasoning level"
        self.assertIn(note, p["task_card"])
        code, p = self.run_cli("status", "t-rp", "--repo", self.repo)
        self.assertEqual(code, 0, p)
        self.assertTrue(
            any(note in item for item in p["roles_conflicts"]),
            p["roles_conflicts"])
        code, p = self.run_cli("doctor", "--repo", self.repo)
        self.assertEqual(code, 0, p)
        roles_check = [c for c in p["checks"]
                       if c["name"] == "roles"][0]
        self.assertEqual(roles_check["status"], "warn")
        self.assertIn(note, roles_check["detail"])
        code, p = self.run_cli("handoff", "t-rp", "--json",
                               "--repo", self.repo)
        self.assertEqual(code, 0, p)
        self.assertTrue(
            any(note in item for item in p["handoff"]["conflicts"]),
            p["handoff"]["conflicts"])

    # —— M15：worktree 任务的角色观察穿过 start 观察的同一根 ——
    def test_worktree_task_observes_roles_where_start_did(self):
        # 主检出钉了没有理由档的工作区级 reviewer 定义：start 的任务卡
        # 带说明；worktree 从 HEAD 建立、没有主检出的未跟踪副本，任务
        # 绑定的 repository.root 是 worktree——status / doctor / handoff
        # 此前从绑定根观察，看不到该文件（M15 的「一人看见、三人错过」
        # 残留）；现在三命令经 _role_observation_root 重新观察，与卡一
        # 致。env 注入：ZCODE_WORKSPACE_AGENTS 置空串（= 缺省目录解
        # 析，测试不依赖机器环境），宿主状态文件已由夹具钉进临时目录
        env_patch = mock.patch.dict(os.environ,
                                    {cli.WORKSPACE_AGENTS_ENV: ""})
        env_patch.start()
        self.addCleanup(env_patch.stop)
        self.write_text(Path(".zcode") / "agents" / "glm-reviewer.md",
                        "---\nname: glm-reviewer\ndescription: workspace"
                        " fixture\nmodel: \"account:team-x/model-x\"\n"
                        "---\n\nbody\n")
        blocks = self.blocks_file()
        code, p = self.run_cli("start", "t-wtr", "goal", "--blocks", blocks,
                               "--worktree", "--no-resume",
                               "--repo", self.repo)
        self.assertEqual(code, 0, p)
        st = state.load_state(self.repo, "t-wtr")
        wt_root = st["repository"]["root"]
        self.addCleanup(self.drop_worktree, wt_root)
        note = "without a reasoning level"
        # 前提：卡带说明；冻结来源是工作区级文件；绑定根是 worktree
        # （与命令拿到的仓库不同）且其中没有该未跟踪文件的副本
        self.assertIn(note, p["task_card"], p["task_card"])
        self.assertEqual(st["roles"]["sources"]["reviewer"],
                         "workspace_agent")
        self.assertNotEqual(os.path.realpath(wt_root),
                            os.path.realpath(
                                writer_guard.canonical_root(self.repo)))
        self.assertFalse(os.path.isfile(
            os.path.join(wt_root, ".zcode", "agents", "glm-reviewer.md")))
        # 三命令经同一根重新观察：说明处处都在
        code, p = self.run_cli("status", "t-wtr", "--repo", self.repo)
        self.assertEqual(code, 0, p)
        self.assertTrue(
            any(note in item for item in p["roles_conflicts"]),
            p["roles_conflicts"])
        code, p = self.run_cli("doctor", "--repo", self.repo)
        self.assertEqual(code, 0, p)
        roles_check = [c for c in p["checks"]
                       if c["name"] == "roles"][0]
        self.assertEqual(roles_check["status"], "warn")
        self.assertIn(note, roles_check["detail"], roles_check["detail"])
        code, p = self.run_cli("handoff", "t-wtr", "--json",
                               "--repo", self.repo)
        self.assertEqual(code, 0, p)
        self.assertTrue(
            any(note in item for item in p["handoff"]["conflicts"]),
            p["handoff"]["conflicts"])
        # 反例：同一文件只留在 worktree（主检出的副本删掉）之后再启
        # 动第二个 worktree 任务——start 从主检出观察不到，新任务卡
        # 无说明；三命令经同一根观察也无说明
        os.remove(str(Path(self.repo) / ".zcode" / "agents"
                      / "glm-reviewer.md"))
        wt_copy = Path(wt_root) / ".zcode" / "agents" / "glm-reviewer.md"
        wt_copy.parent.mkdir(parents=True, exist_ok=True)
        wt_copy.write_text("---\nmodel: \"account:team-x/model-x\"\n---\n\n"
                           "body\n", encoding="utf-8")
        code, p = self.run_cli("start", "t-wtr2", "goal", "--blocks", blocks,
                               "--worktree", "--no-resume",
                               "--repo", self.repo)
        self.assertEqual(code, 0, p)
        wt_root2 = state.load_state(
            self.repo, "t-wtr2")["repository"]["root"]
        self.addCleanup(self.drop_worktree, wt_root2)
        self.assertNotIn(note, p["task_card"])
        code, p = self.run_cli("status", "t-wtr2", "--repo", self.repo)
        self.assertEqual(code, 0, p)
        self.assertEqual(
            [item for item in p["roles_conflicts"] if note in item], [])
        code, p = self.run_cli("doctor", "--repo", self.repo)
        self.assertEqual(code, 0, p)
        roles_check = [c for c in p["checks"]
                       if c["name"] == "roles"][0]
        self.assertNotIn(note, roles_check["detail"], roles_check["detail"])
        code, p = self.run_cli("handoff", "t-wtr2", "--json",
                               "--repo", self.repo)
        self.assertEqual(code, 0, p)
        self.assertEqual(
            [item for item in p["handoff"]["conflicts"] if note in item],
            [])

    # —— release-330 清理：从 git 根的子目录启动，四处观察同一规范根 ——
    def test_task_started_from_subdirectory_of_git_root(self):
        # 角色观察的规范根是 git 根，不是 --repo 给的目录：账本落在
        # <git根>/work/.glm-conductor（命令拿到的目录），工作区级
        # reviewer 定义钉在 <git根>/.zcode/agents——start 的卡与
        # status / doctor / handoff 重观察都要看见同一份定义（若
        # _role_observation_root 返回给定目录本身而不是 git 根，
        # status / doctor / handoff 就错过该文件，四处不再一致）
        env_patch = mock.patch.dict(os.environ,
                                    {cli.WORKSPACE_AGENTS_ENV: ""})
        env_patch.start()
        self.addCleanup(env_patch.stop)
        self.write_text(Path(".zcode") / "agents" / "glm-reviewer.md",
                        "---\nmodel: \"account:team-x/model-x\"\n---\n\n"
                        "body\n")
        work_dir = os.path.join(self.repo, "work")
        os.makedirs(work_dir)
        blocks = self.blocks_file()
        code, p = self.run_cli("start", "t-sub", "goal", "--blocks", blocks,
                               "--no-resume", "--repo", work_dir)
        self.assertEqual(code, 0, p)
        note = "without a reasoning level"
        st = state.load_state(work_dir, "t-sub")
        self.assertIn(note, p["task_card"], p["task_card"])
        self.assertEqual(st["roles"]["sources"]["reviewer"],
                         "workspace_agent")
        # 账本在命令拿到的目录下，不在 git 根
        self.assertTrue(state.state_path(work_dir, "t-sub").is_file())
        self.assertFalse(state.state_path(self.repo, "t-sub").is_file())
        # 三命令经规范根重观察：说明处处都在
        code, p = self.run_cli("status", "t-sub", "--repo", work_dir)
        self.assertEqual(code, 0, p)
        self.assertTrue(
            any(note in item for item in p["roles_conflicts"]),
            p["roles_conflicts"])
        code, p = self.run_cli("doctor", "--repo", work_dir)
        self.assertEqual(code, 0, p)
        roles_check = [c for c in p["checks"]
                       if c["name"] == "roles"][0]
        self.assertEqual(roles_check["status"], "warn")
        self.assertIn(note, roles_check["detail"], roles_check["detail"])
        code, p = self.run_cli("handoff", "t-sub", "--json",
                               "--repo", work_dir)
        self.assertEqual(code, 0, p)
        self.assertTrue(
            any(note in item for item in p["handoff"]["conflicts"]),
            p["handoff"]["conflicts"])

    # —— M15 修复面：handoff 不再丢弃 agents_dir ——
    def test_handoff_role_paths_keep_the_plugin_agents_dir(self):
        # 插件 agents 目录钉到临时目录（内含一份钉了无理由档模型的
        # glm-reviewer.md）后：start 冻结的 reviewer 来源是 frontmatter
        # （ZCODE_WORKSPACE_AGENTS 钉空串 = 缺省目录解析，测试不依赖
        # 机器环境；宿主状态文件已由夹具钉进不存在的临时路径），
        # handoff --json 带上恰一条缺理由档说明——此前 _cmd_handoff
        # 丢弃 agents_dir，handoff 缺这条说明
        tmp_agents = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, tmp_agents, True)
        (Path(tmp_agents) / "glm-reviewer.md").write_text(
            "---\nmodel: acme/reviewer-x\n---\nreviewer body\n",
            encoding="utf-8")
        env_patch = mock.patch.dict(os.environ,
                                    {cli.WORKSPACE_AGENTS_ENV: ""})
        env_patch.start()
        self.addCleanup(env_patch.stop)
        plugin_patch = mock.patch.object(cli, "_plugin_agents_dir",
                                         return_value=tmp_agents)
        plugin_patch.start()
        self.addCleanup(plugin_patch.stop)
        blocks = self.blocks_file()
        code, p = self.run_cli("start", "t-hp", "goal", "--blocks", blocks,
                               "--no-resume", "--repo", self.repo)
        self.assertEqual(code, 0, p)
        st = state.load_state(self.repo, "t-hp")
        self.assertEqual(st["roles"]["sources"]["reviewer"], "frontmatter")
        code, p = self.run_cli("handoff", "t-hp", "--json",
                               "--repo", self.repo)
        self.assertEqual(code, 0, p)
        notes = [note for note in p["handoff"]["conflicts"]
                 if "without a reasoning level" in note]
        self.assertEqual(len(notes), 1)

    # —— M15：handoff --out 的父目录 ——
    def test_handoff_out_creates_parent_directory(self):
        self.setup_full("t-1")
        out = os.path.join(self.repo, "new-dir", "handoff.md")
        code, p = self.run_cli("handoff", "t-1", "--out", out,
                               "--repo", self.repo)
        self.assertEqual(code, 0, p)
        self.assertTrue(os.path.isfile(out))
        out2 = os.path.join(self.repo, "new-json-dir", "handoff.json")
        code, p = self.run_cli("handoff", "t-1", "--json", "--out", out2,
                               "--repo", self.repo)
        self.assertEqual(code, 0, p)
        self.assertTrue(os.path.isfile(out2))

    # —— M8 的 CLI 半边：入口 task_id 闸 ——
    def test_bad_task_ids_refused_before_the_ledger(self):
        blocks = self.blocks_file()
        forbidden = mock.patch(
            "runtime.state.load_state",
            side_effect=AssertionError("load_state must not be called"))
        forbidden.start()
        self.addCleanup(forbidden.stop)
        cases = [
            ("start", ("goal", "--blocks", blocks)),
            ("reserve", ("--batch", "1")),
            ("launch", ("run-1", "--batch", "1")),
            ("result", ("--batch", "1", "--run", "r-1",
                        "--state", "completed",
                        "--source", "host_observed")),
            ("validate", ("passed",)),
            ("review", ("glm-reviewer", "ship")),
            ("finish", ("complete",)),
            ("status", ()),
            ("wake", ()),
            ("handoff", ()),
        ]
        for command, rest in cases:
            for bad in self.BAD_TASK_IDS:
                argv = [command, bad] + list(rest)
                code, p = self.run_cli(*argv)
                self.assertEqual(code, 2,
                                 (command, bad, p))
                self.assertIn("must be letters, digits and hyphens",
                              p["error"], (command, bad))
                self.assertTrue(
                    p["error"].startswith("%s: <task_id> must be"
                                          % command),
                    (command, bad, p["error"][:60]))

    # —— M8 修复面：compile 的任务 id 在触碰账本之前过闸 ——
    def test_compile_gates_its_task_id_before_the_ledger(self):
        # compile 的任务 id 走 --task 旗标，此前只闸位置形态：坏 id 会
        # 一路摸到 state.load_state。现在入口闸（与位置形态同一条消息、
        # 同为退出码 2）在零读账本零登记的前提下拒绝；合法 id 的同一
        # 条 compile 照常退出码 0 并登记批次
        blocks = self.blocks_file()
        code, p = self.run_cli("start", "t-ctg", "goal", "--blocks", blocks,
                               "--repo", self.repo)
        self.assertEqual(code, 0, p)
        with mock.patch("runtime.state.load_state",
                        side_effect=AssertionError(
                            "load_state must not be called")):
            for bad in self.BAD_TASK_IDS:
                code, p = self.run_cli("compile", blocks, "--task", bad,
                                       "--repo", self.repo)
                self.assertEqual(code, 2, (bad, p))
                self.assertIn("must be letters, digits and hyphens",
                              p["error"], (bad,))
                self.assertTrue(
                    p["error"].startswith("compile: <task_id> must be"),
                    (bad, p["error"][:60]))
        # 零登记：坏 id 的 compile 没有在账本留下批次
        st = state.load_state(self.repo, "t-ctg")
        self.assertEqual(st["batches"], [])
        # 合法任务 id 不受影响：同一条 compile 退出码 0，登记批次 1
        code, p = self.run_cli("compile", blocks, "--task", "t-ctg",
                               "--repo", self.repo)
        self.assertEqual(code, 0, p)
        self.assertEqual(p["batch"], 1)

    def test_task_id_gate_leaves_no_id_forms_alone(self):
        # 无任务 id 的形态不受影响：status / handoff 总览、wake --pre-task
        code, p = self.run_cli("status", "--repo", self.repo)
        self.assertEqual(code, 0, p)
        code, p = self.run_cli("handoff", "--repo", self.repo)
        self.assertEqual(code, 0, p)
        code, p = self.run_cli("wake", "--pre-task", "--repo", self.repo)
        self.assertEqual(code, 0, p)

    def test_hyphen_forms_of_task_id(self):
        # `a--b` 合法（模式约束首字符为字母数字，连字符可在内部）：
        # 闸放行 → 错误是「任务不存在」而非用法错误。单个 `-`：仓内
        # 模式 _TASK_ID_RE 要求首字符为字母数字，故拒绝——规格括注
        # 「-` alone ... valid」与仓内模式不一致，按仓内口径实现
        code, p = self.run_cli("status", "a--b", "--repo", self.repo)
        self.assertEqual(code, 2)
        self.assertIn("does not exist", p["error"])
        code, p = self.run_cli("status", "-", "--repo", self.repo)
        self.assertEqual(code, 2)
        self.assertIn("must be letters, digits and hyphens", p["error"])


if __name__ == "__main__":
    unittest.main()
