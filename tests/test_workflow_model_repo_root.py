#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""CLI --repo 账本根解耦测试（v3.2 改写：模型与仓库根的解析不依赖进
程 cwd）。

--repo <path>：任务账本按显式根解析——调用 cwd 不再必须钉在目标仓库根
（十三个动词命令都接受 --repo，缺省当前工作目录）。

覆盖：
  1. cwd 在别处 + --repo 绝对路径 → start 在显式根下创建任务（
     --models 清单对账通过，exit 0；worker 模型落进冻结 roles）；
  2. 不带 --repo 时账本仍按 cwd 解析（兼容不变）：外乡 cwd 下任务
     缺失 → exit 2（v3 口径：任务不存在是请求拒绝类）；
  3. --models / --blocks / --repo 全绝对路径：完全 cwd 无关形态；
  4. 清单对账拒绝（worker_model 不在 --models 清单内 → exit 2）与
     --repo 用法闸（缺取值 / 重复 / 位置参数超长 → exit 2）。

零网络：models 清单、blocks 文件与账本都在 tempfile 临时目录；
start 一律 --no-resume（唤醒规划归 test_cli 的 mock 面）；真实子进程
调用（cwd 可钉任意目录），仅 Python 3 标准库。

运行：
    cd <repo_root> && PYTHONUTF8=1 python3 -m unittest tests.test_workflow_model_repo_root -v
"""

import json
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

CLI_PATH = (Path(__file__).resolve().parents[1] / "plugins" /
            "glm-conductor" / "runtime" / "cli.py")

# runtime import（tests/test_cli.py 同款 sys.path 引导）
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "plugins" / "glm-conductor"))
from runtime import messages  # noqa: E402

# 测试用模型 id（假账户段，绝不指向任何真实账户；v3.2 --model 直值 +
# --models 清单对账冻结进 roles）
FLASH_A = "account:team-a/GLM-5.3-Flash"
FLASH_B = "account:team-b/GLM-5.3-Flash"

TID = "reporoot-ut-9f3b1d"

NODES = [
    {"id": "impl-a", "objective": "Implement A", "depends_on": [],
     "ownership": ["src/a/**"]},
]


class RepoRootDecoupleCliTest(unittest.TestCase):
    """--repo：账本根显式解析，cwd 解耦。"""

    def setUp(self):
        # 账本根（任务）与调用 cwd 分居两个临时目录；GLM_CONDUCTOR_HOME
        # 注入临时目录，绝不读真实用户配置。v3.2 的 start 经
        # task.start_task 观测启动交付基线（Git 事实清单），账本根必须
        # 是 git 仓库：git init + 身份配置 + 首次提交（无 git 可执行时
        # skipTest；Windows 清理前解除 .git 只读属性）
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._force_cleanup)
        self.repo = self._tmp.name
        if shutil.which("git") is None:
            self.skipTest("no git executable; skip git fixture tests")
        subprocess.run(["git", "init", "-q"], cwd=self.repo, check=True)
        for key, value in (("user.email", "support@example.com"),
                           ("user.name", "Support Fixture"),
                           ("core.autocrlf", "false")):
            subprocess.run(["git", "config", key, value],
                           cwd=self.repo, check=True)
        (Path(self.repo) / "base.txt").write_text("base content\n",
                                                  encoding="utf-8")
        subprocess.run(["git", "add", "."], cwd=self.repo, check=True)
        subprocess.run(["git", "commit", "-q", "-m", "init"],
                       cwd=self.repo, check=True)
        self._cwd_tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._cwd_tmp.cleanup)
        self.foreign_cwd = self._cwd_tmp.name
        self._home_tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._home_tmp.cleanup)
        self.isolated_home = self._home_tmp.name

    def _force_cleanup(self):
        """解除 .git 目录内文件的只读属性后清理临时目录（Windows 只读
        位会让 TemporaryDirectory.cleanup() PermissionError）。"""
        tmp_root = self._tmp.name
        for dirpath, dirnames, _filenames in os.walk(tmp_root):
            if os.path.basename(dirpath) == ".git":
                for current, _subdirs, filenames in os.walk(dirpath):
                    for name in filenames:
                        try:
                            os.chmod(os.path.join(current, name),
                                     stat.S_IWRITE)
                        except OSError:
                            pass
        self._tmp.cleanup()

    def run_cli_cwd(self, cwd, *args):
        """cwd 可钉任意目录的真实子进程调用，返回 (退出码, stdout)。

        env 注入 GLM_CONDUCTOR_HOME（用户配置隔离）与 PYTHONUTF8=1。
        """
        env = dict(os.environ)
        env["GLM_CONDUCTOR_HOME"] = self.isolated_home
        env["PYTHONUTF8"] = "1"
        proc = subprocess.run(
            [sys.executable, str(CLI_PATH)] + list(args),
            cwd=cwd, text=True, capture_output=True,
            encoding="utf-8", errors="replace", env=env)
        return proc.returncode, proc.stdout

    def write_json(self, directory, payload, name):
        """把 JSON 值写到指定临时目录，返回文件绝对路径。"""
        path = Path(directory) / name
        path.write_text(json.dumps(payload, ensure_ascii=False),
                        encoding="utf-8")
        return str(path)

    def make_blocks(self):
        return self.write_json(self.repo, NODES, "blocks.json")

    def test_repo_root_resolves_start_from_foreign_cwd(self):
        """cwd 在别处 + --repo 绝对路径 → start 在显式根下创建任务。"""
        blocks_path = self.make_blocks()
        models_path = self.write_json(self.foreign_cwd,
                                      [FLASH_A, FLASH_B], "models.json")
        code, stdout = self.run_cli_cwd(
            self.foreign_cwd, "start", TID, "repo-root 解析测试",
            "--blocks", blocks_path, "--no-resume",
            "--model", FLASH_B, "--models", models_path,
            "--repo", self.repo)
        self.assertEqual(code, 0, stdout)
        payload = json.loads(stdout)
        # 模型解析落进冻结 roles（worker 来源记 task）
        self.assertEqual(payload["roles"]["worker_model"], FLASH_B)
        self.assertEqual(payload["roles"]["sources"]["worker"], "task")
        self.assertEqual(payload["task_id"], TID)
        # 任务账本落在显式根下（cwd 无关）
        self.assertTrue(
            (Path(self.repo) / ".glm-conductor" / "tasks" / TID
             / "state.json").exists())

    def test_without_repo_root_foreign_cwd_missing_task_exit_2(self):
        """不带 --repo 时账本仍按 cwd 解析（兼容不变）：外乡 cwd 下任务
        缺失 → 退出码 2。"""
        blocks_path = self.make_blocks()
        # 先在显式根下创建任务，证明外乡 cwd 不带 --repo 找不到它
        code, stdout = self.run_cli_cwd(
            self.foreign_cwd, "start", TID, "repo-root 解析测试",
            "--blocks", blocks_path, "--no-resume",
            "--repo", self.repo)
        self.assertEqual(code, 0, stdout)
        code, stdout = self.run_cli_cwd(
            self.foreign_cwd, "status", TID)
        self.assertEqual(code, 2)
        error = json.loads(stdout)["error"]
        self.assertIn(TID, error)
        self.assertIn(self.foreign_cwd, error)

    def test_absolute_paths_fully_cwd_independent(self):
        """blocks / models / --repo 全绝对路径：完全 cwd 无关形态。"""
        blocks_path = self.make_blocks()
        models_path = self.write_json(self.repo, [FLASH_A], "models.json")
        code, stdout = self.run_cli_cwd(
            self.foreign_cwd, "start", TID, "repo-root 解析测试",
            "--blocks", blocks_path, "--no-resume",
            "--model", FLASH_A, "--models", models_path,
            "--repo", self.repo)
        self.assertEqual(code, 0, stdout)
        payload = json.loads(stdout)
        self.assertEqual(payload["roles"]["worker_model"], FLASH_A)

    def test_manifest_reconciliation_rejects_unknown_model_exit_2(self):
        """--model 不在 --models 清单内 → 清单对账拒绝（exit 2）。"""
        blocks_path = self.make_blocks()
        models_path = self.write_json(self.repo, [FLASH_A], "models.json")
        code, stdout = self.run_cli_cwd(
            self.foreign_cwd, "start", TID, "repo-root 解析测试",
            "--blocks", blocks_path, "--no-resume",
            "--model", FLASH_B, "--models", models_path,
            "--repo", self.repo)
        self.assertEqual(code, 2)
        error = json.loads(stdout)["error"]
        self.assertIn(
            messages.CLI_START_WORKER_MODEL_NOT_IN_MANIFEST
            % (FLASH_B, FLASH_B, FLASH_A), error)

    def test_repo_root_flag_usage_gates_exit_2(self):
        """--repo 缺取值 / 重复 / 位置参数超长 → 用法口径 2。"""
        blocks_path = self.make_blocks()
        code, _stdout = self.run_cli_cwd(
            self.repo, "start", TID, "goal", "--blocks", blocks_path,
            "--repo")
        self.assertEqual(code, 2)
        code, _stdout = self.run_cli_cwd(
            self.repo, "start", TID, "goal", "--blocks", blocks_path,
            "--repo", self.repo, "--repo", self.repo)
        self.assertEqual(code, 2)
        code, _stdout = self.run_cli_cwd(
            self.repo, "status", TID, "extra", "--repo", self.repo)
        self.assertEqual(code, 2)


if __name__ == "__main__":
    unittest.main()
