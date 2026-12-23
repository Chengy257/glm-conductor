#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""runtime.worktree 单元测试（v3.2 可选独立工作区，create-only）。

运行：
    cd <repo_root> && PYTHONUTF8=1 python3 -m unittest tests.test_worktree -v

覆盖（p0-oid-paths / M8）：
    - create 的后缀词汇：task_id / name 非空 str、字母数字开头、仅含
      字母数字、点、下划线与连字符且不含 ".."；非法（路径分隔符 /
      ".." / 空串 / 首字符非字母数字等）在任何 git 调用之前
      ValueError（消息点名参数，delivery.spawn_git 不被调用）；
    - 正例：真实 git init 临时仓库上
      create(repo, "task-1", name="sprint_1.2") 返回 {"path",
      "branch"}，路径落在主检出父目录、分支 conductor/sprint_1.2，
      新工作区含初始提交内容；addCleanup 里 git worktree remove
      --force + 删分支（自建自清，不触碰真实仓库）。
"""

import os
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "plugins" / "glm-conductor"))
from runtime import delivery, worktree  # noqa: E402


def run_git(repo, *args):
    """在 fixture 仓库里执行 git 子命令（测试装置专用，失败即断言错误）。"""
    proc = subprocess.run(
        ["git"] + list(args), cwd=str(repo),
        stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    if proc.returncode != 0:
        raise AssertionError(
            "git fixture %s failed (returncode=%d): %s"
            % (" ".join(args), proc.returncode,
               proc.stderr.decode("utf-8", errors="replace")))
    return proc.stdout.decode("utf-8", errors="replace")


class TempDirCase(unittest.TestCase):
    """提供临时目录与主检出 <tmp>/repo 的测试基类。"""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._force_cleanup)
        self.repo = Path(self._tmp.name) / "repo"
        self.repo.mkdir(parents=True, exist_ok=True)

    def _force_cleanup(self, *_args):
        """解除 git 只读对象位后清理临时目录（Windows 只读位会导致
        TemporaryDirectory.cleanup() PermissionError）。"""
        git_dir = os.path.join(str(self.repo), ".git")
        if os.path.isdir(git_dir):
            for dirpath, _dirnames, filenames in os.walk(git_dir):
                for name in filenames:
                    try:
                        os.chmod(os.path.join(dirpath, name), stat.S_IWRITE)
                    except OSError:
                        pass
        self._tmp.cleanup()


class TestCreateSuffixVocabulary(TempDirCase):
    """后缀词汇在任何 git 调用之前拒绝；ValueError 点名参数。"""

    def test_bad_names_refused_before_any_git_call(self):
        for bad in ("../x", "a/b", "a\\b", "..", "a..b", "", "-x", "a b",
                    "a\n", 7):
            with self.subTest(name=bad):
                with mock.patch.object(delivery, "spawn_git",
                                       side_effect=AssertionError(
                                           "spawn_git must not be called")):
                    with self.assertRaises(ValueError) as cm:
                        worktree.create(self.repo, "task-1", name=bad)
                self.assertIn("name", str(cm.exception))

    def test_bad_task_ids_refused_before_any_git_call(self):
        for bad in ("../x", "", "a\n"):
            with self.subTest(task_id=bad):
                with mock.patch.object(delivery, "spawn_git",
                                       side_effect=AssertionError(
                                           "spawn_git must not be called")):
                    with self.assertRaises(ValueError) as cm:
                        worktree.create(self.repo, bad)
                self.assertIn("task_id", str(cm.exception))


@unittest.skipUnless(shutil.which("git"),
                     "no git executable; skip git fixture tests")
class TestCreatePositiveCase(TempDirCase):
    """真实 git init 临时仓库上的创建正例（自建自清）。"""

    def setUp(self):
        TempDirCase.setUp(self)
        run_git(self.repo, "init")
        for key, value in (("user.email", "worktree@example.com"),
                           ("user.name", "Worktree Gate"),
                           ("core.autocrlf", "false")):
            run_git(self.repo, "config", key, value)
        self.write("base.txt", b"base content\n")
        run_git(self.repo, "add", ".")
        run_git(self.repo, "commit", "-qm", "init")

    def write(self, rel, data):
        """写入仓库相对路径文件（bytes 内容），父目录自动创建。"""
        target = self.repo / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)

    def test_create_returns_path_and_branch(self):
        result = worktree.create(self.repo, "task-1", name="sprint_1.2")
        self.addCleanup(self._cleanup_worktree, result)
        self.assertEqual(sorted(result.keys()), ["branch", "path"])
        self.assertEqual(result["branch"], "conductor/sprint_1.2")
        worktree_path = Path(result["path"])
        # 路径 = <主检出父目录>/<主检出目录名>-conductor-<name>，且落
        # 在本测试的临时目录之内
        self.assertEqual(
            os.path.normcase(worktree_path.name),
            os.path.normcase("repo-conductor-sprint_1.2"))
        tmp_real = os.path.realpath(self._tmp.name)
        self.assertTrue(
            os.path.normcase(str(worktree_path))
            .startswith(os.path.normcase(tmp_real)))
        self.assertTrue(worktree_path.is_dir())
        self.assertTrue((worktree_path / "base.txt").is_file())

    def _cleanup_worktree(self, result):
        run_git(self.repo, "worktree", "remove", "--force", result["path"])
        run_git(self.repo, "branch", "-D", result["branch"])


if __name__ == "__main__":
    unittest.main()
