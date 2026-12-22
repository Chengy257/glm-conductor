#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""runtime.delivery 单元测试（v3.2 交付身份观测）。

运行：
    cd <repo_root> && PYTHONUTF8=1 python3 -m unittest tests.test_delivery -v

覆盖（规格逐项）：干净仓库 / committed 层（base_head 给出与否）/
同文件 unstaged→staged→再修改的分层对象号 / untracked 与 .gitignore /
worktree 删除 / mode 变化（POSIX）/ 符号链接（含 committed 层删除、
双向 typechange、target ⟺ symlink 不变量遍历）/ detached 与 unborn /
compare（observed_at 忽略）/ 未合并冲突阻塞 / `.glm-conductor/` 豁
免 / 只读性（.git/objects 文件数不变）/ 观测共享（两次 observe 恰
一次子进程）/ base_head 必须是完整 git 对象号（H4：非对象号在任何
git 调用之前 DeliveryError、注入目标文件不存在；None 与 40/64 hex
对象号放行）/ 修订参数以 "--" 结尾（committed 层 diff 与
commit_summary 的 log）/ _hash_paths 分流（名字含换行 / 回车的路径
逐个 `git hash-object -- <path>`，普通名字保持一次 --stdin-paths
批；单路径调用空输出 → DeliveryError）/ commit_summary 的
`-n <limit>` 截断、空主题提交保留为 subject==""、limit=0 无 git 调
用、limit=None 无 -n。

全部离线：git fixture 在 tempfile.TemporaryDirectory 内（git init +
config + 初始提交，subprocess 调 git），绝不触碰仓库内真实账本；
OS / 文件原语零 mock（共享用例仅包一层计数包装）。环境无 git 可执
行时 git fixture 用例自动 skipTest（CI 有 git，正常执行）。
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
from runtime import delivery

# 事实记录的十二键（合同形状：每条记录恰含这些键）
FACT_KEYS = ("path", "layer", "status", "orig_path", "head_mode", "head_oid",
             "index_mode", "index_oid", "worktree_mode", "worktree_oid",
             "type", "target")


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
    """提供临时目录 self.repo 与 Windows 安全清理的测试基类。"""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._force_cleanup)
        self.repo = Path(self._tmp.name)

    def _force_cleanup(self):
        """解除 git 只读对象后清理临时目录（Windows 只读位会导致
        TemporaryDirectory.cleanup() PermissionError）。"""
        git_dir = os.path.join(self._tmp.name, ".git")
        if os.path.isdir(git_dir):
            for dirpath, _dirnames, filenames in os.walk(git_dir):
                for name in filenames:
                    try:
                        os.chmod(os.path.join(dirpath, name), stat.S_IWRITE)
                    except OSError:
                        pass
        self._tmp.cleanup()

    def write(self, rel, data):
        """写入仓库相对路径文件（bytes 内容），父目录自动创建。"""
        target = self.repo / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)

    def facts_of(self, observation):
        return dict(((fact["path"], fact["layer"]), fact)
                    for fact in observation["facts"])


# —— git 仓库 fixture：init + 配置 + 初始提交（含 base.txt） ——

@unittest.skipUnless(shutil.which("git"), "no git executable; skip git fixture tests")
class GitRepoFixture(TempDirCase):
    """git init + 身份配置 + core.autocrlf=false + 初始提交（含 base.txt）。"""

    def setUp(self):
        TempDirCase.setUp(self)
        run_git(self.repo, "init")
        for key, value in (("user.email", "delivery@example.com"),
                           ("user.name", "Delivery Gate"),
                           ("core.autocrlf", "false")):
            run_git(self.repo, "config", key, value)
        self.write("base.txt", b"base content\n")
        run_git(self.repo, "add", ".")
        run_git(self.repo, "commit", "-m", "init")

    def head(self):
        """当前 HEAD 修订号（测试装置自取，不经被测模块）。"""
        return run_git(self.repo, "rev-parse", "HEAD").strip()

    def blob(self, rel):
        """工作区文件的对象号（测试装置自取：git hash-object，无 -w）。"""
        proc = subprocess.run(
            ["git", "hash-object", str(self.repo / rel)],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        if proc.returncode != 0:
            raise AssertionError("fixture hash-object failed")
        return proc.stdout.decode("utf-8", errors="replace").strip()

    def rev(self, spec):
        """任意修订号的提交号（测试装置自取，不经被测模块）。"""
        return run_git(self.repo, "rev-parse", spec).strip()

    def _object_file_count(self):
        """统计 .git/objects 下的文件数（只读性断言用；含松散对象与
        信息文件）。"""
        total = 0
        objects_dir = os.path.join(str(self.repo), ".git", "objects")
        for _dirpath, _dirnames, filenames in os.walk(objects_dir):
            total += len(filenames)
        return total

    def facts_of(self, observation):
        """按 (path, layer) 取 facts 里的记录。"""
        return dict(((fact["path"], fact["layer"]), fact)
                    for fact in observation["facts"])


# —— 1. 干净仓库：facts 为空，head / branch 有值 ——

class TestCleanRepo(GitRepoFixture):

    def test_clean_repo_empty_facts_with_head_and_branch(self):
        observation = delivery.observe(self.repo)
        self.assertEqual(observation["facts"], [])
        self.assertTrue(observation["head"])
        self.assertTrue(observation["branch"])
        self.assertTrue(observation["observed_at"])
        # 每条事实记录恰含十二键（空清单时以装置记录校验形状口径，
        # 有事实的用例逐条断言）
        for record in observation["facts"]:
            self.assertEqual(tuple(sorted(record.keys())),
                             tuple(sorted(FACT_KEYS)))

    def test_fact_records_have_exactly_twelve_keys(self):
        self.write("a.txt", b"a\n")
        observation = delivery.observe(self.repo)
        self.assertEqual(len(observation["facts"]), 1)
        record = observation["facts"][0]
        self.assertEqual(tuple(sorted(record.keys())),
                         tuple(sorted(FACT_KEYS)))
        self.assertEqual(record["path"], "a.txt")
        self.assertEqual(record["layer"], "untracked")
        self.assertEqual(record["status"], "?")

    def test_sorting_by_path_then_layer(self):
        # 同路径多层记录相邻；不同路径按 path 排序（layer 字典序）
        self.write("a.txt", b"v1\n")
        run_git(self.repo, "add", "a.txt")
        self.write("a.txt", b"v2\n")
        self.write("z.txt", b"z\n")
        observation = delivery.observe(self.repo)
        self.assertEqual(
            [(f["path"], f["layer"]) for f in observation["facts"]],
            [("a.txt", "index"), ("a.txt", "worktree"),
             ("z.txt", "untracked")])



# —— 2. committed 层：base_head 给出时四种变化各成记录；不给出时无 committed 记录 ——

@unittest.skipUnless(shutil.which("git"), "no git executable; skip git fixture tests")
class TestCommittedLayer(GitRepoFixture):

    def setUp(self):
        GitRepoFixture.setUp(self)
        # 基线前 seed 提交：删除目标与重命名源先入库（rename 检出需要
        # base 与 HEAD 两侧都有可配对的条目）
        self.write("del-me.txt", b"going-away-content")
        self.write("mv-old.txt", b"rename-me-content")
        run_git(self.repo, "add", ".")
        run_git(self.repo, "commit", "-qm", "seed")
        self.base = self.head()
        # 基线后提交：修改 base.txt、新增 added.txt、删除 del-me.txt、
        # 重命名 mv-old.txt → mv-new.txt
        self.write("base.txt", b"base-content-v2")
        self.write("added.txt", b"added-content")
        run_git(self.repo, "rm", "-q", "del-me.txt")
        run_git(self.repo, "mv", "mv-old.txt", "mv-new.txt")
        run_git(self.repo, "add", ".")
        run_git(self.repo, "commit", "-qm", "second")

    def rev(self, spec):
        return run_git(self.repo, "rev-parse", spec).strip()

    def test_four_change_kinds_each_one_record(self):
        observation = delivery.observe(self.repo, base_head=self.base)
        facts = self.facts_of(observation)
        self.assertEqual(facts[("base.txt", "committed")]["status"], "M")
        self.assertEqual(facts[("mv-new.txt", "committed")]["status"], "R")
        self.assertEqual(
            facts[("mv-new.txt", "committed")]["orig_path"], "mv-old.txt")
        self.assertEqual(facts[("del-me.txt", "committed")]["status"], "D")
        self.assertEqual(facts[("added.txt", "committed")]["status"], "A")
        self.assertIsNone(facts[("added.txt", "committed")]["head_oid"])
        self.assertIsNotNone(facts[("added.txt", "committed")]["index_oid"])

    def test_without_base_head_no_committed_records(self):
        observation = delivery.observe(self.repo)
        committed = [f for f in observation["facts"]
                     if f["layer"] == "committed"]
        self.assertEqual(committed, [])

    def test_committed_layer_side_assignment(self):
        # head_* 记 base 侧、index_* 记当前 HEAD 侧；D 条目当前侧不适用
        observation = delivery.observe(self.repo, base_head=self.base)
        facts = self.facts_of(observation)
        modified = facts[("base.txt", "committed")]
        self.assertEqual(modified["head_oid"], self.rev(self.base + ":base.txt"))
        self.assertEqual(modified["index_oid"], self.rev("HEAD:base.txt"))
        self.assertNotEqual(modified["head_oid"], modified["index_oid"])
        deleted = facts[("del-me.txt", "committed")]
        self.assertEqual(deleted["head_oid"], self.rev(self.base + ":del-me.txt"))
        self.assertIsNone(deleted["index_mode"])
        self.assertIsNone(deleted["index_oid"])
        self.assertEqual(deleted["head_mode"], "100644")
class TestThreeStatesOneFile(GitRepoFixture):

    def test_layer_records_with_pairwise_distinct_oids(self):
        self.write("f.txt", b"v0\n")
        run_git(self.repo, "add", ".")
        run_git(self.repo, "commit", "-qm", "v0")
        v0 = run_git(self.repo, "rev-parse", "HEAD:f.txt").strip()
        self.write("f.txt", b"v1\n")
        run_git(self.repo, "add", "f.txt")   # staged
        self.write("f.txt", b"v2\n")          # 再修改（unstaged）
        observation = delivery.observe(self.repo)
        facts = self.facts_of(observation)
        index_record = facts[("f.txt", "index")]
        worktree_record = facts[("f.txt", "worktree")]
        self.assertEqual(index_record["status"], "M")
        self.assertEqual(worktree_record["status"], "M")
        # index 层：HEAD 侧 = v0，index 侧 = v1
        self.assertEqual(index_record["head_oid"], v0)
        v1 = index_record["index_oid"]
        v2 = worktree_record["worktree_oid"]
        self.assertEqual(worktree_record["index_oid"], v1)
        # 三个对象号两两不同
        self.assertNotEqual(v0, v1)
        self.assertNotEqual(v1, v2)
        self.assertNotEqual(v0, v2)


# —— 4. 未跟踪文件成记录且对象号可由 git hash-object 复核；忽略文件不出现 ——

@unittest.skipUnless(shutil.which("git"), "no git executable; skip git fixture tests")
class TestUntrackedAndIgnored(GitRepoFixture):

    def test_untracked_oid_matches_hash_object(self):
        self.write("dir/新文件.txt", b"unicode content\n")
        self.write("with space.txt", b"s\n")
        observation = delivery.observe(self.repo)
        facts = self.facts_of(observation)
        u1 = facts[("dir/新文件.txt", "untracked")]
        u2 = facts[("with space.txt", "untracked")]
        self.assertEqual(u1["status"], "?")
        self.assertEqual(u1["worktree_oid"],
                         run_git(self.repo, "hash-object", "dir/新文件.txt").strip())
        self.assertEqual(u2["worktree_oid"],
                         run_git(self.repo, "hash-object", "with space.txt").strip())

    def test_gitignored_file_absent(self):
        self.write(".gitignore", b"ignored.txt\n")
        self.write("ignored.txt", b"secret\n")
        self.write("kept.txt", b"k\n")
        run_git(self.repo, "add", ".gitignore")
        observation = delivery.observe(self.repo)
        paths = {f["path"] for f in observation["facts"]}
        self.assertNotIn("ignored.txt", paths)
        self.assertIn("kept.txt", paths)
        self.assertIn(".gitignore", paths)  # 已暂存 → index 层记录


# —— 5. worktree 层删除：D 记录、工作区侧不适用 ——

@unittest.skipUnless(shutil.which("git"), "no git executable; skip git fixture tests")
class TestWorktreeDeletion(GitRepoFixture):

    def test_deletion_record_with_none_worktree_side(self):
        self.write("gone.txt", b"delete me\n")
        run_git(self.repo, "add", ".")
        run_git(self.repo, "commit", "-qm", "add gone")
        oid = run_git(self.repo, "rev-parse", "HEAD:gone.txt").strip()
        (self.repo / "gone.txt").unlink()
        observation = delivery.observe(self.repo)
        facts = self.facts_of(observation)
        record = facts[("gone.txt", "worktree")]
        self.assertEqual(record["status"], "D")
        self.assertEqual(record["index_oid"], oid)
        self.assertEqual(record["index_mode"], "100644")
        self.assertIsNone(record["worktree_mode"])
        self.assertIsNone(record["worktree_oid"])
        self.assertEqual(record["type"], "file")


# —— 6. mode 变化（仅 POSIX）；7. 符号链接（无法创建则跳过）；
#    committed 层 symlink 删除、双向 typechange 与不变量遍历 ——

@unittest.skipUnless(shutil.which("git") and os.name != "nt",
                     "needs git and POSIX mode bits; skip elsewhere")
class TestModeChange(GitRepoFixture):

    def test_exec_bit_change_is_worktree_record(self):
        self.write("script.sh", b"#!/bin/sh\n")
        run_git(self.repo, "add", ".")
        run_git(self.repo, "commit", "-qm", "add script")
        (self.repo / "script.sh").chmod(0o755)
        observation = delivery.observe(self.repo)
        record = self.facts_of(observation)[("script.sh", "worktree")]
        self.assertEqual(record["status"], "M")
        self.assertEqual(record["index_mode"], "100644")
        self.assertEqual(record["worktree_mode"], "100755")
        # 内容未变 → 工作区对象号与 index 侧相同
        self.assertEqual(record["worktree_oid"], record["index_oid"])


@unittest.skipUnless(shutil.which("git"), "no git executable; skip git fixture tests")
class TestSymlink(GitRepoFixture):

    def setUp(self):
        GitRepoFixture.setUp(self)
        try:
            os.symlink("base.txt", str(self.repo / "link.txt"))
        except (OSError, NotImplementedError):
            self.skipTest("symlink not supported on this filesystem")

    def test_untracked_symlink_record(self):
        observation = delivery.observe(self.repo)
        record = self.facts_of(observation)[("link.txt", "untracked")]
        self.assertEqual(record["type"], "symlink")
        self.assertEqual(record["target"], "base.txt")
        self.assertEqual(record["worktree_mode"], "120000")
        self.assertIsNone(record["worktree_oid"])

    def test_no_symlink_facts_without_support(self):
        # 对照：符号链接创建成功时，普通文件不会误判为 symlink
        self.write("plain.txt", b"p\n")
        observation = delivery.observe(self.repo)
        plain = self.facts_of(observation)[("plain.txt", "untracked")]
        self.assertEqual(plain["type"], "file")
        self.assertIsNone(plain["target"])

    def test_staged_symlink_deleted_in_worktree_reads_index_blob(self):
        # 暂存 symlink 后工作区删除（AD）：观测不阻塞；index / worktree
        # 层的 type=symlink、target 取自 index 侧对象号的 blob 内容；
        # 观测前后 .git/objects 文件数不变（只读）
        run_git(self.repo, "add", "link.txt")
        stored = run_git(self.repo, "ls-files", "-s", "link.txt").strip()
        if not stored.startswith("120000"):
            self.skipTest("git does not record symlinks on this filesystem")
        (self.repo / "link.txt").unlink()
        before = self._object_file_count()
        observation = delivery.observe(self.repo)
        after = self._object_file_count()
        self.assertEqual(before, after)
        facts = self.facts_of(observation)
        index_record = facts[("link.txt", "index")]
        self.assertEqual(index_record["status"], "A")
        self.assertEqual(index_record["index_mode"], "120000")
        self.assertEqual(index_record["type"], "symlink")
        self.assertEqual(index_record["target"], "base.txt")
        worktree_record = facts[("link.txt", "worktree")]
        self.assertEqual(worktree_record["status"], "D")
        self.assertEqual(worktree_record["type"], "symlink")
        self.assertEqual(worktree_record["target"], "base.txt")
        self.assertIsNone(worktree_record["worktree_mode"])

    def test_committed_symlink_deleted_in_worktree_reads_blob(self):
        # 提交 symlink 后工作区删除，以提交前的提交为 base：committed
        # 层 A 记录 type=symlink、target 取自当前 HEAD 侧对象号的 blob；
        # worktree 层 D 记录 target 取自 index 侧对象号的 blob；观测
        # 前后 .git/objects 文件数不变（只读）
        run_git(self.repo, "add", "link.txt")
        stored = run_git(self.repo, "ls-files", "-s", "link.txt").strip()
        if not stored.startswith("120000"):
            self.skipTest("git does not record symlinks on this filesystem")
        run_git(self.repo, "commit", "-qm", "add link")
        base = self.rev("HEAD~1")
        (self.repo / "link.txt").unlink()
        before = self._object_file_count()
        observation = delivery.observe(self.repo, base_head=base)
        after = self._object_file_count()
        self.assertEqual(before, after)
        facts = self.facts_of(observation)
        committed = facts[("link.txt", "committed")]
        self.assertEqual(committed["status"], "A")
        self.assertEqual(committed["type"], "symlink")
        self.assertEqual(committed["target"], "base.txt")
        worktree = facts[("link.txt", "worktree")]
        self.assertEqual(worktree["status"], "D")
        self.assertEqual(worktree["type"], "symlink")
        self.assertEqual(worktree["target"], "base.txt")

    def test_committed_symlink_then_committed_deletion(self):
        # 提交 symlink，再提交删除它（以删除前的提交为 base）：committed
        # 层 D 记录 type=symlink、target 取自 base 侧（删除前）blob
        run_git(self.repo, "add", "link.txt")
        stored = run_git(self.repo, "ls-files", "-s", "link.txt").strip()
        if not stored.startswith("120000"):
            self.skipTest("git does not record symlinks on this filesystem")
        run_git(self.repo, "commit", "-qm", "add link")
        base = self.head()
        run_git(self.repo, "rm", "-q", "link.txt")
        run_git(self.repo, "commit", "-qm", "remove link")
        observation = delivery.observe(self.repo, base_head=base)
        record = self.facts_of(observation)[("link.txt", "committed")]
        self.assertEqual(record["status"], "D")
        self.assertEqual(record["head_mode"], "120000")
        self.assertIsNone(record["index_mode"])
        self.assertIsNone(record["index_oid"])
        self.assertEqual(record["type"], "symlink")
        self.assertEqual(record["target"], "base.txt")

    def test_staged_typechange_symlink_to_regular_file(self):
        # 已暂存 typechange：symlink → 普通文件。index 层记录 type=
        # symlink（HEAD 侧 120000 参与 type 判定）、target 取 HEAD 侧
        # blob（原目标）、index_mode 为普通文件 mode
        run_git(self.repo, "add", "link.txt")
        stored = run_git(self.repo, "ls-files", "-s", "link.txt").strip()
        if not stored.startswith("120000"):
            self.skipTest("git does not record symlinks on this filesystem")
        run_git(self.repo, "commit", "-qm", "add link")
        (self.repo / "link.txt").unlink()
        self.write("link.txt", b"regular content\n")
        run_git(self.repo, "add", "link.txt")
        observation = delivery.observe(self.repo)
        record = self.facts_of(observation)[("link.txt", "index")]
        self.assertEqual(record["head_mode"], "120000")
        self.assertEqual(record["index_mode"], "100644")
        self.assertEqual(record["type"], "symlink")
        self.assertEqual(record["target"], "base.txt")

    def test_staged_typechange_regular_file_to_symlink(self):
        # 反向 typechange：普通文件 → symlink（已暂存）。index 层记录
        # type=symlink、target 取 index 侧（新目标）blob
        self.write("plain.txt", b"regular content\n")
        run_git(self.repo, "add", "plain.txt")
        run_git(self.repo, "commit", "-qm", "add plain")
        (self.repo / "plain.txt").unlink()
        os.symlink("base.txt", str(self.repo / "plain.txt"))
        run_git(self.repo, "add", "plain.txt")
        stored = run_git(self.repo, "ls-files", "-s", "plain.txt").strip()
        if not stored.startswith("120000"):
            self.skipTest("git does not record symlinks on this filesystem")
        observation = delivery.observe(self.repo)
        record = self.facts_of(observation)[("plain.txt", "index")]
        self.assertEqual(record["head_mode"], "100644")
        self.assertEqual(record["index_mode"], "120000")
        self.assertEqual(record["type"], "symlink")
        self.assertEqual(record["target"], "base.txt")

    def test_invariant_target_iff_symlink_across_repo_shapes(self):
        # 遍历式不变量：几种仓库形态各观测一次（有无 base 各一次），
        # 全部事实记录满足 target 非空 ⟺ type == "symlink"
        def assert_invariant(observation):
            for fact in observation["facts"]:
                self.assertEqual(
                    fact["target"] is not None,
                    fact["type"] == "symlink",
                    msg="invariant broken: %r" % (fact,))
        # 已提交 symlink（setUp 的 link.txt）+ 已提交普通文件
        run_git(self.repo, "add", "link.txt")
        stored = run_git(self.repo, "ls-files", "-s", "link.txt").strip()
        if not stored.startswith("120000"):
            self.skipTest("git does not record symlinks on this filesystem")
        run_git(self.repo, "commit", "-qm", "add link")
        self.write("plain.txt", b"regular content\n")
        run_git(self.repo, "add", "plain.txt")
        run_git(self.repo, "commit", "-qm", "add plain")
        base = self.head()
        # index 层两个方向的 typechange（均暂存）
        (self.repo / "link.txt").unlink()
        self.write("link.txt", b"was a symlink\n")
        run_git(self.repo, "add", "link.txt")
        (self.repo / "plain.txt").unlink()
        os.symlink("base.txt", str(self.repo / "plain.txt"))
        run_git(self.repo, "add", "plain.txt")
        stored_plain = run_git(self.repo, "ls-files", "-s", "plain.txt").strip()
        if not stored_plain.startswith("120000"):
            self.skipTest("git does not record symlinks on this filesystem")
        # worktree 层：已提交文件未暂存修改
        self.write("base.txt", b"dirty worktree\n")
        # committed 层：base 之后的新提交
        self.write("later.txt", b"later\n")
        run_git(self.repo, "add", "later.txt")
        run_git(self.repo, "commit", "-qm", "add later")
        # untracked 层：未跟踪文件
        self.write("fresh.txt", b"fresh\n")
        assert_invariant(delivery.observe(self.repo))
        assert_invariant(delivery.observe(self.repo, base_head=base))


# —— 8. detached HEAD → branch None；unborn 仓库 → head None ——

@unittest.skipUnless(shutil.which("git"), "no git executable; skip git fixture tests")
class TestHeadAndBranch(GitRepoFixture):

    def test_detached_head_branch_none(self):
        run_git(self.repo, "checkout", "--detach")
        observation = delivery.observe(self.repo)
        self.assertIsNone(observation["branch"])
        self.assertTrue(observation["head"])



@unittest.skipUnless(shutil.which("git"), "no git executable; skip git fixture tests")
class TestUnbornRepo(TempDirCase):
    """git init 后无任何提交：head 为 None，index 层与空树比较。"""

    def setUp(self):
        TempDirCase.setUp(self)
        run_git(self.repo, "init")
        for key, value in (("user.email", "delivery@example.com"),
                           ("user.name", "Delivery Gate"),
                           ("core.autocrlf", "false")):
            run_git(self.repo, "config", key, value)

    def test_unborn_repo_head_none(self):
        observation = delivery.observe(self.repo)
        self.assertIsNone(observation["head"])
        self.assertTrue(observation["branch"])  # symbolic-ref 正常返回分支名
        self.assertEqual(observation["facts"], [])

    def test_unborn_repo_staged_file_index_layer(self):
        # unborn 仓库的 index 层与空树比较：暂存文件 → head 侧不适用
        self.write("staged.txt", b"s\n")
        run_git(self.repo, "add", "staged.txt")
        observation = delivery.observe(self.repo)
        record = self.facts_of(observation)[("staged.txt", "index")]
        self.assertEqual(record["status"], "A")
        self.assertIsNone(record["head_oid"])
        self.assertIsNone(record["head_mode"])
        self.assertIsNotNone(record["index_oid"])


# —— 9. compare：同一交付 True（observed_at 忽略）；字节 / 分支 / HEAD 变化 False ——

@unittest.skipUnless(shutil.which("git"), "no git executable; skip git fixture tests")
class TestCompare(GitRepoFixture):

    def test_same_delivery_equal_ignoring_observed_at(self):
        self.write("a.txt", b"a\n")
        first = delivery.observe(self.repo)
        second = delivery.observe(self.repo)
        second["observed_at"] = "1999-01-01T00:00:00.000+00:00"
        self.assertTrue(delivery.compare(first, second))

    def test_one_byte_change_is_false(self):
        self.write("a.txt", b"a\n")
        first = delivery.observe(self.repo)
        self.write("a.txt", b"b\n")
        second = delivery.observe(self.repo)
        self.assertFalse(delivery.compare(first, second))

    def test_branch_switch_is_false_with_identical_facts(self):
        # facts 全等但分支不同 → 交付身份不同（branch 参与比较）
        self.write("a.txt", b"a\n")
        first = delivery.observe(self.repo)
        run_git(self.repo, "checkout", "-qb", "side")
        second = delivery.observe(self.repo)
        self.assertEqual(first["facts"], second["facts"])
        self.assertFalse(delivery.compare(first, second))

    def test_head_advance_is_false(self):
        self.write("a.txt", b"a\n")
        first = delivery.observe(self.repo)
        run_git(self.repo, "commit", "--allow-empty", "-m", "bump")
        second = delivery.observe(self.repo)
        self.assertFalse(delivery.compare(first, second))

    def test_compare_ignores_extra_keys(self):
        # compare 只看 head/branch/facts；observed_at 变化不影响
        self.write("a.txt", b"a\n")
        first = delivery.observe(self.repo)
        second = delivery.observe(self.repo)
        second["observed_at"] = first["observed_at"] + "x"
        self.assertTrue(delivery.compare(first, second))


# —— 10. 未合并冲突 → DeliveryError（点名路径） ——

@unittest.skipUnless(shutil.which("git"), "no git executable; skip git fixture tests")
class TestConflictRaises(GitRepoFixture):

    def test_merge_conflict_raises_delivery_error(self):
        initial_branch = run_git(
            self.repo, "symbolic-ref", "--short", "HEAD").strip()
        run_git(self.repo, "checkout", "-qb", "side")
        self.write("base.txt", b"side content\n")
        run_git(self.repo, "commit", "-qam", "side")
        run_git(self.repo, "checkout", "-q", initial_branch)
        self.write("base.txt", b"master content\n")
        run_git(self.repo, "commit", "-qam", "master-side")
        merge = subprocess.run(
            ["git", "merge", "side"], cwd=str(self.repo),
            stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        self.assertNotEqual(
            merge.returncode, 0, "测试装置期望冲突合并（非零退出）")
        with self.assertRaises(delivery.DeliveryError) as ctx:
            delivery.observe(self.repo)
        self.assertIn("base.txt", str(ctx.exception))


# —— 10b. 未跟踪嵌套仓库 → DeliveryError（点名路径） ——

@unittest.skipUnless(shutil.which("git"), "no git executable; skip git fixture tests")
class TestUntrackedNestedRepo(GitRepoFixture):
    """未跟踪嵌套 Git 仓库（status 报告带尾斜杠路径）→ DeliveryError。"""

    def test_nested_repo_raises_with_path_named(self):
        nested = self.repo / "nested"
        nested.mkdir()
        run_git(nested, "init")
        with self.assertRaises(delivery.DeliveryError) as ctx:
            delivery.observe(self.repo)
        self.assertIn("nested/", str(ctx.exception))


# —— 11. `.glm-conductor/` 下的路径一律不出现在 facts ——

@unittest.skipUnless(shutil.which("git"), "no git executable; skip git fixture tests")
class TestBookkeepingExempt(GitRepoFixture):

    def test_bookkeeping_paths_absent_from_facts(self):
        # 未跟踪 + 已跟踪改写两种形态都不出现
        self.write(".glm-conductor/state.json", b"{}\n")
        self.write(".glm-conductor/seed.txt", b"seed\n")
        run_git(self.repo, "add", ".glm-conductor/seed.txt")
        run_git(self.repo, "commit", "-qm", "seed")
        self.write(".glm-conductor/seed.txt", b"rewritten\n")
        self.write(".glm-conductor/tasks/t-1/events.jsonl", b"\n")
        observation = delivery.observe(self.repo)
        self.assertEqual(observation["facts"], [])


# —— 12. 只读性：观测前后 .git/objects 下文件数不变 ——

@unittest.skipUnless(shutil.which("git"), "no git executable; skip git fixture tests")
class TestReadOnlyObservation(GitRepoFixture):

    def test_object_count_unchanged_by_observation(self):
        self.write("base.txt", b"changed\n")
        run_git(self.repo, "add", "base.txt")
        self.write("fresh.txt", b"fresh\n")
        base = self.head()
        before = self._object_file_count()
        observation = delivery.observe(self.repo, base_head=base)
        after = self._object_file_count()
        self.assertEqual(before, after)
        self.assertTrue(observation["facts"])

    def test_object_count_unchanged_on_repeated_observation(self):
        self.write("fresh.txt", b"fresh\n")
        delivery.observe(self.repo)
        before = self._object_file_count()
        delivery.observe(self.repo)
        after = self._object_file_count()
        self.assertEqual(before, after)


@unittest.skipUnless(shutil.which("git"), "no git executable; skip git fixture tests")
class TestSharing(GitRepoFixture):

    def test_sharing_reuses_one_observation(self):
        self.write("a.txt", b"a\n")
        with mock.patch.object(delivery.subprocess, "run",
                               wraps=subprocess.run) as fake:
            delivery.begin_status_sharing()
            self.addCleanup(delivery.end_status_sharing)
            first = delivery.observe(self.repo)
            single = fake.call_count  # 一次整段观测的子进程数（缓存已填充）
            second = delivery.observe(self.repo)
            self.assertEqual(fake.call_count, single)
            self.assertTrue(delivery.compare(first, second))
            delivery.end_status_sharing()
            delivery.observe(self.repo)
            self.assertGreater(fake.call_count, single)  # 关闭后重新发起
        self.assertFalse(delivery._STATUS_SHARING)
        self.assertEqual(delivery._SHARED_OBSERVATION, {})


# —— 13. 观测共享缓存键含 base_head ——

@unittest.skipUnless(shutil.which("git"), "no git executable; skip git fixture tests")
class TestSharingCacheKey(GitRepoFixture):
    """缓存键 = (仓库根, base_head)：共享开启时无基线调用不得把已提交
    的越界改动对 base 基线观测隐藏（反之亦然）。"""

    def setUp(self):
        GitRepoFixture.setUp(self)
        self.base = self.head()
        # base 之后提交 later.txt（committed 层唯一的净变化）
        self.write("later.txt", b"committed after base\n")
        run_git(self.repo, "add", "later.txt")
        run_git(self.repo, "commit", "-qm", "after base")

    def test_base_aware_call_after_baseless_sees_committed(self):
        # 先无基线、后 base 基线：后者必须含 later.txt 的 committed 层事实
        delivery.begin_status_sharing()
        self.addCleanup(delivery.end_status_sharing)
        baseless = delivery.observe(self.repo)
        committed = [f for f in baseless["facts"]
                     if f["layer"] == "committed"]
        self.assertEqual(committed, [])
        base_aware = delivery.observe(self.repo, base_head=self.base)
        record = self.facts_of(base_aware)[("later.txt", "committed")]
        self.assertEqual(record["status"], "A")

    def test_baseless_call_after_base_aware_stays_baseless(self):
        # 先 base 基线、后无基线：后者必须不含 committed 层事实
        delivery.begin_status_sharing()
        self.addCleanup(delivery.end_status_sharing)
        base_aware = delivery.observe(self.repo, base_head=self.base)
        committed = [f for f in base_aware["facts"]
                     if f["layer"] == "committed"]
        self.assertTrue(committed)
        baseless = delivery.observe(self.repo)
        committed = [f for f in baseless["facts"]
                     if f["layer"] == "committed"]
        self.assertEqual(committed, [])

    def test_same_key_spawns_git_once(self):
        with mock.patch.object(delivery.subprocess, "run",
                               wraps=subprocess.run) as fake:
            delivery.begin_status_sharing()
            self.addCleanup(delivery.end_status_sharing)
            delivery.observe(self.repo)
            single = fake.call_count  # 首次观测的子进程数（缓存已填充）
            delivery.observe(self.repo)  # 相同键：不新增 git 子进程
            self.assertEqual(fake.call_count, single)

    def test_different_base_head_key_spawns_new_git(self):
        with mock.patch.object(delivery.subprocess, "run",
                               wraps=subprocess.run) as fake:
            delivery.begin_status_sharing()
            self.addCleanup(delivery.end_status_sharing)
            delivery.observe(self.repo)
            single = fake.call_count  # 首次观测的子进程数
            delivery.observe(self.repo, base_head=self.base)
            self.assertGreater(fake.call_count, single)  # 不同键：新增


# —— 14. 共享缓存的逐条事实也复制 ——

@unittest.skipUnless(shutil.which("git"), "no git executable; skip git fixture tests")
class TestSharedFactIsolation(GitRepoFixture):
    """_copy_observation 逐条复制事实 dict：修改返回值里的某条事实后，
    共享开启时再次 observe 得到的记录不受影响。"""

    def test_mutated_returned_fact_does_not_leak_into_cache(self):
        self.write("a.txt", b"a\n")
        delivery.begin_status_sharing()
        self.addCleanup(delivery.end_status_sharing)
        first = delivery.observe(self.repo)
        self.assertTrue(first["facts"])
        first["facts"][0]["path"] = "tampered-path"
        first["facts"][0]["target"] = "tampered-target"
        second = delivery.observe(self.repo)
        self.assertNotIn("tampered-path",
                         [f["path"] for f in second["facts"]])
        self.assertNotIn("tampered-target",
                         [f["target"] for f in second["facts"]])


# —— 15. commit summary（基线 → HEAD 的提交摘要；B11 的 Git 摘要） ——

@unittest.skipUnless(shutil.which("git"), "no git executable; skip git fixture tests")
class TestCommitSummary(GitRepoFixture):
    """commit_summary：顺序（新的在前）/ 上限 / 基线缺失与解析失败。"""

    def setUp(self):
        GitRepoFixture.setUp(self)
        self.base = self.head()

    def commits_of(self, repo):
        return delivery.commit_summary(repo, self.base)

    def test_spawn_git_is_public_and_commit_summary_shape(self):
        # spawn_git 改名为公开面（worktree.py 复用同一子进程纪律）
        self.assertTrue(hasattr(delivery, "spawn_git"))
        self.assertFalse(hasattr(delivery, "_spawn_git"))
        self.assertEqual(self.commits_of(self.repo), [])
        (self.repo / "f.txt").write_bytes(b"one\n")
        run_git(self.repo, "add", ".")
        run_git(self.repo, "commit", "-m", "first delivery commit")
        entries = self.commits_of(self.repo)
        self.assertEqual(len(entries), 1)
        self.assertEqual(entries[0]["subject"], "first delivery commit")
        self.assertEqual(entries[0]["oid"], self.head())
        self.assertEqual(sorted(entries[0].keys()), ["oid", "subject"])

    def test_order_newest_first_and_limit(self):
        for subject in ("commit one", "commit two", "commit three"):
            (self.repo / "f.txt").write_bytes(
                (subject + "\n").encode("utf-8"))
            run_git(self.repo, "add", ".")
            run_git(self.repo, "commit", "-m", subject)
        entries = self.commits_of(self.repo)
        self.assertEqual([e["subject"] for e in entries],
                         ["commit three", "commit two", "commit one"])
        limited = delivery.commit_summary(self.repo, self.base, limit=2)
        self.assertEqual([e["subject"] for e in limited],
                         ["commit three", "commit two"])
        # limit 更大时不补条目
        self.assertEqual(
            len(delivery.commit_summary(self.repo, self.base, limit=10)), 3)

    def test_base_none_and_unresolvable_base_give_empty_list(self):
        self.assertEqual(delivery.commit_summary(self.repo, None), [])
        # 语法合法但仓库里不存在的对象号：非零返回码 → 空清单（不变）
        self.assertEqual(
            delivery.commit_summary(
                self.repo, "e" * 40), [])

    def test_log_gets_n_limit_and_ends_with_dash_dash(self):
        for subject in ("commit one", "commit two"):
            (self.repo / "f.txt").write_bytes(
                (subject + "\n").encode("utf-8"))
            run_git(self.repo, "add", ".")
            run_git(self.repo, "commit", "-m", subject)
        calls = []
        original = delivery.spawn_git

        def recording(repo_root, args, purpose, input_bytes=None):
            calls.append(list(args))
            return original(repo_root, args, purpose, input_bytes)

        with mock.patch.object(delivery, "spawn_git", side_effect=recording):
            entries = delivery.commit_summary(self.repo, self.base, limit=2)
        self.assertEqual([e["subject"] for e in entries],
                         ["commit two", "commit one"])
        log_calls = [args for args in calls if args and args[0] == "log"]
        self.assertTrue(log_calls, repr(calls))
        args = log_calls[0]
        self.assertIn("-n", args)
        self.assertEqual(args[args.index("-n") + 1], "2")
        self.assertEqual(args[-1], "--")

    def test_limit_zero_returns_empty_without_git_call(self):
        with mock.patch.object(delivery, "spawn_git",
                               side_effect=AssertionError(
                                   "spawn_git must not be called")):
            self.assertEqual(
                delivery.commit_summary(self.repo, self.base, limit=0), [])

    def test_limit_none_has_no_n_flag(self):
        (self.repo / "f.txt").write_bytes(b"one\n")
        run_git(self.repo, "add", ".")
        run_git(self.repo, "commit", "-qm", "first delivery commit")
        calls = []
        original = delivery.spawn_git

        def recording(repo_root, args, purpose, input_bytes=None):
            calls.append(list(args))
            return original(repo_root, args, purpose, input_bytes)

        with mock.patch.object(delivery, "spawn_git", side_effect=recording):
            entries = delivery.commit_summary(self.repo, self.base, limit=None)
        self.assertEqual([e["subject"] for e in entries],
                         ["first delivery commit"])
        log_calls = [args for args in calls if args and args[0] == "log"]
        self.assertTrue(log_calls, repr(calls))
        self.assertNotIn("-n", log_calls[0])
        self.assertEqual(log_calls[0][-1], "--")

    def test_empty_subject_commit_is_kept(self):
        (self.repo / "f.txt").write_bytes(b"one\n")
        run_git(self.repo, "add", ".")
        run_git(self.repo, "commit", "-qm", "normal")
        # 空主题提交（--allow-empty-message -m ""；无暂存改动故再带
        # --allow-empty 制造空提交）——不再被丢弃，保留为 subject == ""
        run_git(self.repo, "commit", "--allow-empty", "--allow-empty-message",
                "-m", "")
        entries = delivery.commit_summary(self.repo, self.base)
        self.assertEqual([e["subject"] for e in entries], ["", "normal"])
        empty = entries[0]
        self.assertEqual(empty["oid"], self.head())
        self.assertEqual(sorted(empty.keys()), ["oid", "subject"])


# —— 16. base_head 必须是完整 git 对象号（H4）——

class TestBaseHeadMustBeOid(TempDirCase):
    """observe / commit_summary 在任何 git 调用之前拒绝非对象号的
    base_head（DeliveryError）；篡改 state.json 里的
    start_head="--output=..." 不再能把只读观测变成文件覆写。"""

    def test_observe_refuses_non_oid_without_git_call(self):
        evil = "--output=" + str(self.repo / "evil.txt")
        with mock.patch.object(delivery, "spawn_git",
                               side_effect=AssertionError(
                                   "spawn_git must not be called")):
            with self.assertRaises(delivery.DeliveryError) as cm:
                delivery.observe(self.repo, base_head=evil)
        self.assertIn("full git object id", str(cm.exception))
        # 选项注入目标文件不存在（拒绝发生在任何 git 调用之前）
        self.assertFalse((self.repo / "evil.txt").exists())

    def test_commit_summary_refuses_non_oid_without_git_call(self):
        evil = "--output=" + str(self.repo / "evil.txt")
        with mock.patch.object(delivery, "spawn_git",
                               side_effect=AssertionError(
                                   "spawn_git must not be called")):
            with self.assertRaises(delivery.DeliveryError) as cm:
                delivery.commit_summary(self.repo, evil)
        self.assertIn("full git object id", str(cm.exception))
        self.assertFalse((self.repo / "evil.txt").exists())

    def test_none_and_valid_oid_base_heads_pass_validation(self):
        # None 与合法对象号（40 / 64 位、大小写均可）放行——对象号校验
        # 不再是失败来源。本目录不是 git 仓库：observe 失败发生在 git
        # 调用层（DeliveryError 但非对象号错）；commit_summary 返回空
        # 清单（非零返回码 → 空清单，行为不变）。
        oid40 = "0f9e8d7c6b5a4f3e2d1c0b9a8f7e6d5c4b3a2f1e"
        oid64 = ("e3b0c44298fc1c149afbf4c8996fb924"
                 "27ae41e4649b934ca495991b7852b855")
        for value in (None, oid40, oid40.upper(), oid64, oid64.upper()):
            with self.subTest(base_head=value):
                with self.assertRaises(delivery.DeliveryError) as cm:
                    delivery.observe(self.repo, base_head=value)
                self.assertNotIn("full git object id", str(cm.exception))
                self.assertEqual(delivery.commit_summary(self.repo, value),
                                 [])


# —— 17. 修订参数以 "--" 结尾（H4 兜底）——

@unittest.skipUnless(shutil.which("git"), "no git executable; skip git fixture tests")
class TestRevisionTerminator(GitRepoFixture):
    """spawn_git 包装记录参数清单：committed 层 diff 与 commit_summary
    的 log 修订参数恒以 "--" 结尾（选项位置收口）。"""

    def test_committed_diff_ends_with_dash_dash(self):
        base = self.head()
        self.write("later.txt", b"committed after base\n")
        run_git(self.repo, "add", "later.txt")
        run_git(self.repo, "commit", "-qm", "after base")
        calls = []
        original = delivery.spawn_git

        def recording(repo_root, args, purpose, input_bytes=None):
            calls.append(list(args))
            return original(repo_root, args, purpose, input_bytes)

        with mock.patch.object(delivery, "spawn_git", side_effect=recording):
            observation = delivery.observe(self.repo, base_head=base)
        committed = [f for f in observation["facts"]
                     if f["layer"] == "committed"]
        self.assertEqual(
            [(f["path"], f["status"]) for f in committed],
            [("later.txt", "A")])
        diff_calls = [args for args in calls
                      if args and args[0] == "diff" and base in args]
        self.assertTrue(diff_calls, repr(calls))
        self.assertEqual(diff_calls[0][-1], "--")

    def test_commit_summary_log_ends_with_dash_dash(self):
        base = self.head()
        (self.repo / "f.txt").write_bytes(b"one\n")
        run_git(self.repo, "add", ".")
        run_git(self.repo, "commit", "-qm", "first delivery commit")
        calls = []
        original = delivery.spawn_git

        def recording(repo_root, args, purpose, input_bytes=None):
            calls.append(list(args))
            return original(repo_root, args, purpose, input_bytes)

        with mock.patch.object(delivery, "spawn_git", side_effect=recording):
            entries = delivery.commit_summary(self.repo, base)
        self.assertEqual([e["subject"] for e in entries],
                         ["first delivery commit"])
        log_calls = [args for args in calls if args and args[0] == "log"]
        self.assertTrue(log_calls, repr(calls))
        self.assertEqual(log_calls[0][-1], "--")


# —— 18. _hash_paths 分流：名字含换行 / 回车不走批（M6）——

class TestHashPathsSplit(TempDirCase):
    """_hash_paths 分流：普通名字保持一次 --stdin-paths 批（M6 接口
    不变式：无换行名 → 恰一次 git 调用、返回同样的 dict）；名字含
    \\n / \\r 的路径逐个 `git hash-object -- <path>`（--stdin-paths
    以换行分隔路径，名字带换行会破坏逐行配对）。"""

    def test_plain_names_make_one_batch_call_and_same_dict(self):
        records = []

        def fake_run_git(repo_root, args, purpose, input_bytes=None):
            records.append((list(args), input_bytes))
            return b"oid-a\noid-b\n"

        with mock.patch.object(delivery, "_run_git",
                               side_effect=fake_run_git):
            result = delivery._hash_paths("r", ["a.txt", "b.txt"])
        self.assertEqual(len(records), 1)  # 恰一次 git 调用
        self.assertEqual(records[0][0], ["hash-object", "--stdin-paths"])
        self.assertEqual(records[0][1], b"a.txt\nb.txt\n")
        self.assertEqual(result, {"a.txt": "oid-a", "b.txt": "oid-b"})
        self.assertEqual(list(result), ["a.txt", "b.txt"])  # 输入序

    def test_split_batch_and_single_path_calls(self):
        records = []

        def fake_run_git(repo_root, args, purpose, input_bytes=None):
            records.append((list(args), input_bytes))
            if "--stdin-paths" in args:
                return b"oid-a\noid-d\n"
            return b"oid-b\n"

        with mock.patch.object(delivery, "_run_git",
                               side_effect=fake_run_git):
            result = delivery._hash_paths(
                "r", ["a.txt", "b\nc.txt", "d.txt"])
        self.assertEqual(
            list(result), ["a.txt", "b\nc.txt", "d.txt"])  # 输入序
        self.assertEqual(result, {"a.txt": "oid-a", "b\nc.txt": "oid-b",
                                  "d.txt": "oid-d"})
        batch_calls = [r for r in records if "--stdin-paths" in r[0]]
        single_calls = [r for r in records
                        if r[0][:2] == ["hash-object", "--"]]
        self.assertEqual(len(batch_calls), 1)
        self.assertEqual(len(single_calls), 1)
        self.assertEqual(single_calls[0][0],
                         ["hash-object", "--", "b\nc.txt"])
        # 批 payload 只携带普通名字
        self.assertEqual(batch_calls[0][1], b"a.txt\nd.txt\n")

    def test_carriage_return_name_goes_single_path_too(self):
        records = []

        def fake_run_git(repo_root, args, purpose, input_bytes=None):
            records.append((list(args), input_bytes))
            if "--stdin-paths" in args:
                return b"oid-a\n"
            return b"oid-r\n"

        with mock.patch.object(delivery, "_run_git",
                               side_effect=fake_run_git):
            result = delivery._hash_paths("r", ["a.txt", "e\rf.txt"])
        singles = [r for r in records if r[0][:2] == ["hash-object", "--"]]
        self.assertEqual(singles[0][0], ["hash-object", "--", "e\rf.txt"])
        self.assertEqual(result, {"a.txt": "oid-a", "e\rf.txt": "oid-r"})

    def test_single_path_empty_output_raises(self):
        def fake_run_git(repo_root, args, purpose, input_bytes=None):
            if "--stdin-paths" in args:
                return b"oid-a\n"
            return b""  # 单路径调用空输出

        with mock.patch.object(delivery, "_run_git",
                               side_effect=fake_run_git):
            with self.assertRaises(delivery.DeliveryError) as ctx:
                delivery._hash_paths("r", ["a.txt", "x\ny.txt"])
        self.assertIn("no single oid", str(ctx.exception))


# —— 19. _hash_paths 真实 git：换行名字与直连 hash-object 一致（M6）——

@unittest.skipUnless(shutil.which("git") and os.name != "nt",
                     "needs git; Windows refuses a newline in file names")
class TestHashPathsNewlineNameRealGit(GitRepoFixture):

    def test_newline_name_hashed_individually_matches_direct_git(self):
        odd_name = "b\nc.txt"
        try:
            self.write(odd_name, b"odd content\n")
        except OSError:
            self.skipTest("file system refuses a newline in a file name")
        expected = run_git(self.repo, "hash-object", "--", odd_name).strip()
        result = delivery._hash_paths(str(self.repo), ["base.txt", odd_name])
        self.assertEqual(result[odd_name], expected)
        # 普通名字同批、键序 = 输入序
        self.assertEqual(list(result), ["base.txt", "b\nc.txt"])
        self.assertTrue(result["base.txt"])


if __name__ == "__main__":
    unittest.main()
