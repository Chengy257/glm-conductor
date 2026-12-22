#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""runtime.ownership 单元测试（v2 工作块 B2.1）。

运行：
    python3 -m unittest tests.test_ownership -v

git_touched_files 的用例需要真实 git 仓库 fixture（tempdir 内
git init + config + add/commit，subprocess 调 git）；环境无 git
可执行时自动 skipTest（CI 有 git，正常执行）。

scope_report 的用例为纯装置构造（无 git）：`.glm-conductor/` 下的
候选（路径自身或 rename 的 orig_path）不进任何桶（M5）；Windows 上
scope 匹配大小写不敏感、报告路径保持 git 原样大小写（L11）；大小写
敏感断言在 Windows 上 skip（行为仅存在于大小写敏感的 POSIX）。
"""

import sys, unittest
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "plugins" / "glm-conductor"))
from runtime import ownership

import os
import re
import shutil
import stat
import subprocess
import tempfile


def run_git(repo, *args):
    """在 fixture 仓库里执行 git 子命令（测试装置专用，失败即断言错误）。"""
    proc = subprocess.run(
        ["git"] + list(args), cwd=str(repo),
        stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    if proc.returncode != 0:
        raise AssertionError(
            "测试装置 git %s 失败（returncode=%d）：%s"
            % (" ".join(args), proc.returncode,
               proc.stderr.decode("utf-8", errors="replace")))
    return proc.stdout.decode("utf-8", errors="replace")


# —— normalize_path ——

class TestNormalizePath(unittest.TestCase):

    def test_backslashes_become_slashes(self):
        self.assertEqual(ownership.normalize_path("src\\auth\\x.ts"),
                         "src/auth/x.ts")

    def test_strips_leading_dot_slash(self):
        self.assertEqual(ownership.normalize_path("./src/x.ts"), "src/x.ts")
        self.assertEqual(ownership.normalize_path("././x.ts"), "x.ts")

    def test_keeps_parent_refs(self):
        self.assertEqual(ownership.normalize_path("../x.ts"), "../x.ts")
        self.assertEqual(ownership.normalize_path("a/../b.ts"), "a/../b.ts")

    def test_empty_string_unchanged(self):
        self.assertEqual(ownership.normalize_path(""), "")

    def test_drive_letter_untouched(self):
        # Windows 盘符不做特殊处理，只做同样的反斜杠归一
        self.assertEqual(ownership.normalize_path("C:/x"), "C:/x")
        self.assertEqual(ownership.normalize_path("C:\\x"), "C:/x")

    def test_non_string_raises(self):
        with self.assertRaises(ownership.OwnershipError):
            ownership.normalize_path(123)


# —— compile_pattern（含规格锁定的三个锚定例子的正则级断言） ——

class TestCompilePattern(unittest.TestCase):

    def test_returns_compiled_regex(self):
        self.assertIsInstance(ownership.compile_pattern("src/auth.ts"),
                              re.Pattern)

    def test_dir_prefix_form_matches_self_and_descendants(self):
        # 锚定例 1："src/auth/**" 匹配 "src/auth"（零段）、"src/auth/a.ts"、
        # "src/auth/x/y.ts"（match 语义，不要求 pattern 字符串形态）
        pattern = ownership.compile_pattern("src/auth/**")
        self.assertTrue(pattern.match("src/auth"))
        self.assertTrue(pattern.match("src/auth/a.ts"))
        self.assertTrue(pattern.match("src/auth/x/y.ts"))

    def test_mid_globstar_zero_one_many_segments(self):
        # 锚定例 2："a/**/b" 匹配 "a/b"（零段）、"a/x/b"（一段）、
        # "a/x/y/b"（多段）
        pattern = ownership.compile_pattern("a/**/b")
        self.assertTrue(pattern.match("a/b"))
        self.assertTrue(pattern.match("a/x/b"))
        self.assertTrue(pattern.match("a/x/y/b"))
        # 不越过两侧锚点
        self.assertFalse(pattern.match("a"))
        self.assertFalse(pattern.match("a/b/c"))

    def test_leading_globstar(self):
        # 锚定例 2 的镜像："**/b" 匹配 "b"（零段）、"x/b"、"x/y/b"
        pattern = ownership.compile_pattern("**/b")
        self.assertTrue(pattern.match("b"))
        self.assertTrue(pattern.match("x/b"))
        self.assertTrue(pattern.match("x/y/b"))

    def test_bare_globstar_matches_anything(self):
        pattern = ownership.compile_pattern("**")
        self.assertTrue(pattern.match("a"))
        self.assertTrue(pattern.match("a/b/c"))

    def test_adjacent_globstars_are_legal_and_folded(self):
        # 相邻双星视为冗余合法（允许），等价单个 "**"
        self.assertTrue(ownership.compile_pattern("a/**/**/b").match("a/b"))
        self.assertTrue(
            ownership.compile_pattern("a/**/**/b").match("a/x/y/b"))
        self.assertTrue(ownership.compile_pattern("**/**").match("q/r"))

    def test_star_does_not_cross_slashes(self):
        self.assertTrue(ownership.compile_pattern("*.py").match("x.py"))
        self.assertFalse(ownership.compile_pattern("*.py").match("sub/x.py"))
        self.assertTrue(ownership.compile_pattern("src/*.ts").match("src/a.ts"))
        self.assertFalse(
            ownership.compile_pattern("src/*.ts").match("src/sub/a.ts"))

    def test_question_mark_matches_single_char(self):
        self.assertTrue(ownership.compile_pattern("f?.py").match("f1.py"))
        self.assertFalse(ownership.compile_pattern("f?.py").match("f12.py"))
        self.assertFalse(
            ownership.compile_pattern("f?.py").match("sub/f1.py"))

    def test_literal_chars_are_escaped(self):
        self.assertTrue(ownership.compile_pattern("a.b").match("a.b"))
        self.assertFalse(ownership.compile_pattern("a.b").match("aXb"))
        # "[1]" 是字面量而非字符类
        self.assertTrue(ownership.compile_pattern("a[1].ts").match("a[1].ts"))
        self.assertFalse(ownership.compile_pattern("a[1].ts").match("a1.ts"))

    def test_invalid_patterns_raise_with_pattern_in_message(self):
        for pattern in ("a//b", "/lead", "trail/", ""):
            with self.subTest(pattern=pattern):
                with self.assertRaises(ownership.OwnershipError) as ctx:
                    ownership.compile_pattern(pattern)
                self.assertIn(pattern, str(ctx.exception))

    def test_non_string_pattern_raises(self):
        with self.assertRaises(ownership.OwnershipError):
            ownership.compile_pattern(None)


# —— match_path ——

class TestMatchPath(unittest.TestCase):

    def test_exact_hit_and_miss(self):
        self.assertTrue(ownership.match_path("src/auth.ts", ["src/auth.ts"]))
        self.assertFalse(ownership.match_path("src/other.ts", ["src/auth.ts"]))
        # 全路径锚定：多出字符不命中
        self.assertFalse(
            ownership.match_path("src/auth.tsx", ["src/auth.ts"]))

    def test_directory_prefix_matches_by_segment_not_by_string(self):
        # 关键反例：目录前缀（dir/** 形式）按"段"匹配——
        # 覆盖目录内子文件，但不命中以同前缀字符串开头的兄弟文件
        self.assertTrue(
            ownership.match_path("src/auth/x.ts", ["src/auth/**"]))
        self.assertFalse(
            ownership.match_path("src/authentication.ts", ["src/auth/**"]))
        self.assertFalse(
            ownership.match_path("src/authx/a.ts", ["src/auth/**"]))

    def test_bare_path_is_exact_and_dir_prefix_form(self):
        # 裸路径（不含 glob）= exact file + directory prefix 双语义：
        # "src/auth" 等价 "src/auth/**"（directory prefix 形式），
        # 仍按路径段边界匹配——不命中同前缀字符串开头的兄弟文件
        self.assertTrue(ownership.match_path("src/auth", ["src/auth"]))
        self.assertTrue(ownership.match_path("src/auth/x.ts", ["src/auth"]))
        self.assertTrue(ownership.match_path("src/auth/x/y.ts", ["src/auth"]))
        self.assertFalse(
            ownership.match_path("src/authentication.ts", ["src/auth"]))
        self.assertFalse(
            ownership.match_path("src/authx/a.ts", ["src/auth"]))

    def test_dir_prefix_three_path_shapes(self):
        patterns = ["src/auth/**"]
        self.assertTrue(ownership.match_path("src/auth", patterns))
        self.assertTrue(ownership.match_path("src/auth/a.ts", patterns))
        self.assertTrue(ownership.match_path("src/auth/x/y.ts", patterns))

    def test_mid_globstar_three_depths(self):
        patterns = ["a/**/b"]
        self.assertTrue(ownership.match_path("a/b", patterns))
        self.assertTrue(ownership.match_path("a/x/b", patterns))
        self.assertTrue(ownership.match_path("a/x/y/b", patterns))

    def test_star_pattern_does_not_cross_segments(self):
        self.assertTrue(ownership.match_path("x.py", ["*.py"]))
        self.assertFalse(ownership.match_path("sub/x.py", ["*.py"]))

    def test_question_mark_single_char(self):
        self.assertTrue(ownership.match_path("f1.py", ["f?.py"]))
        self.assertFalse(ownership.match_path("f12.py", ["f?.py"]))

    def test_backslash_path_is_normalized(self):
        # 反斜杠输入与正斜杠等价（path 侧归一）
        self.assertTrue(
            ownership.match_path("src\\auth\\x.ts", ["src/auth/**"]))
        # pattern 侧同样先归一
        self.assertTrue(
            ownership.match_path("src/auth/x.ts", ["src\\auth\\**"]))

    def test_leading_dot_slash_is_stripped(self):
        self.assertTrue(
            ownership.match_path("./src/auth/x.ts", ["src/auth/**"]))
        self.assertTrue(
            ownership.match_path("src/auth", ["./src/auth/**"]))

    def test_any_pattern_hit(self):
        patterns = ["tests/**", "src/auth.ts"]
        self.assertTrue(ownership.match_path("tests/x.py", patterns))
        self.assertTrue(ownership.match_path("src/auth.ts", patterns))
        self.assertFalse(ownership.match_path("src/other.ts", patterns))

    def test_empty_patterns_is_false(self):
        self.assertFalse(ownership.match_path("anything.txt", []))
        self.assertFalse(ownership.match_path("anything.txt", ()))

    def test_invalid_pattern_raises_through(self):
        with self.assertRaises(ownership.OwnershipError):
            ownership.match_path("a/b", ["ok/**", "bad//pattern"])


# —— classify_paths ——

class TestClassifyPaths(unittest.TestCase):

    def test_bucketing_order_and_normalization(self):
        owned, out = ownership.classify_paths(
            ["src/auth/x.ts", "hack.txt", "src\\auth\\deep\\y.ts",
             "tests/t.py", "./src/auth/z.ts"],
            ["src/auth/**", "tests/**"])
        # owned 桶：命中项，保持输入顺序，均为归一后路径
        self.assertEqual(
            owned, ["src/auth/x.ts", "src/auth/deep/y.ts", "tests/t.py",
                    "src/auth/z.ts"])
        # out_of_scope 桶：未命中项，保持输入顺序
        self.assertEqual(out, ["hack.txt"])

    def test_empty_patterns_everything_out_of_scope(self):
        owned, out = ownership.classify_paths(
            ["b.ts", "a.ts"], [])
        self.assertEqual(owned, [])
        self.assertEqual(out, ["b.ts", "a.ts"])

    def test_invalid_owned_pattern_raises(self):
        with self.assertRaises(ownership.OwnershipError):
            ownership.classify_paths(["a.ts"], ["a//b"])


# —— git_touched_files（真实 git 仓库 fixture） ——

@unittest.skipUnless(shutil.which("git"), "环境无 git 可执行，跳过 git fixture 测试")
class TestGitTouchedFiles(unittest.TestCase):
    """tempdir 内建真实 git 仓库，构造 M/A/??/R/D 五类状态。"""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._force_cleanup)
        self.repo = Path(self._tmp.name)
        run_git(self.repo, "init")
        run_git(self.repo, "config", "user.email", "gate@example.com")
        run_git(self.repo, "config", "user.name", "Ownership Gate")
        # 固定换行行为，避免全局 autocrlf 干扰状态判定
        run_git(self.repo, "config", "core.autocrlf", "false")
        # 初始提交：作为 M / D / R 三类状态的基底
        self.write("base.txt", b"v1\n")
        self.write("del.txt", b"delete me\n")
        self.write("mv-old.txt", b"rename me\n")
        run_git(self.repo, "add", ".")
        run_git(self.repo, "commit", "-m", "init")

    def _force_cleanup(self):
        """解除 git 只读对象后清理临时目录。

        Windows 上 git 松散对象文件带只读属性，TemporaryDirectory.cleanup()
        的 rmtree 会 PermissionError；先遍历 .git 清掉只读位再删除。
        """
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
        target = self.repo / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)

    def test_five_statuses_exact(self):
        # 1) M：修改已跟踪文件（未暂存）
        self.write("base.txt", b"v2\n")
        # 2) A：新增并暂存
        self.write("staged.txt", b"new\n")
        run_git(self.repo, "add", "staged.txt")
        # 3) ??: 未跟踪
        self.write("untracked.txt", b"?\n")
        # 4) R：git mv 暂存重命名
        run_git(self.repo, "mv", "mv-old.txt", "mv-new.txt")
        # 5) D：删除已跟踪文件（未暂存）
        (self.repo / "del.txt").unlink()

        touched = ownership.git_touched_files(self.repo)
        # 精确断言：六个路径（rename 原路径与新路径双侧都计入）
        self.assertEqual(
            sorted(touched),
            sorted(["base.txt",       # M
                    "staged.txt",     # A
                    "untracked.txt",  # ??
                    "mv-new.txt",     # R 新路径
                    "mv-old.txt",     # R 原路径
                    "del.txt"]))      # D

    def test_rename_both_sides_counted_as_owned(self):
        # rename 双侧与 ownership 的配合：声明只含新路径时，
        # 原路径仍在 touched 里（由 Layer A 决定如何处置）
        run_git(self.repo, "mv", "mv-old.txt", "mv-new.txt")
        owned, out = ownership.classify_paths(
            ownership.git_touched_files(self.repo), ["mv-new.txt"])
        self.assertEqual(owned, ["mv-new.txt"])
        self.assertEqual(out, ["mv-old.txt"])

    def test_spaces_and_non_ascii_filenames(self):
        # -z NUL 分隔 + core.quotepath=false：空格与非 ASCII 文件名原样返回
        self.write("with space.txt", b"x\n")
        self.write("目录/中文 文件.txt", b"x\n")
        touched = ownership.git_touched_files(self.repo)
        self.assertIn("with space.txt", touched)
        self.assertIn("目录/中文 文件.txt", touched)

    def test_runtime_state_dir_exempt(self):
        # .glm-conductor/ 运行时状态目录豁免：编排器自身账本（state.json /
        # events.jsonl / checkpoint）不算用户仓库改动——否则创建 state.json
        # 本身就会被 Layer A 判越界（自指拦截）
        self.write("base.txt", b"v2\n")
        self.write(".glm-conductor/tasks/t-1/state.json", b"{}\n")
        self.write(".glm-conductor/tasks/t-1/events.jsonl", b"\n")
        touched = ownership.git_touched_files(self.repo)
        self.assertEqual(touched, ["base.txt"])

    def test_clean_repo_returns_empty_list(self):
        self.assertEqual(ownership.git_touched_files(self.repo), [])


class TestGitTouchedFilesFailure(unittest.TestCase):

    def test_non_repo_dir_raises_ownership_error(self):
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaises(ownership.OwnershipError) as ctx:
                ownership.git_touched_files(tmp)
            # 消息含 returncode 与 stderr 摘要
            self.assertIn("returncode", str(ctx.exception))


# —— Git 超时与环境变量配置 ——

class TestGitTimeout(unittest.TestCase):
    """get_git_timeout 读取环境变量与默认值回退测试。"""

    def test_default_timeout(self):
        old = os.environ.pop(ownership.GIT_TIMEOUT_ENV_VAR, None)
        try:
            self.assertEqual(ownership.get_git_timeout(), 3.0)
        finally:
            if old is not None:
                os.environ[ownership.GIT_TIMEOUT_ENV_VAR] = old

    def test_env_override_valid(self):
        old = os.environ.get(ownership.GIT_TIMEOUT_ENV_VAR)
        try:
            os.environ[ownership.GIT_TIMEOUT_ENV_VAR] = "6.0"
            self.assertEqual(ownership.get_git_timeout(), 6.0)
        finally:
            if old is not None:
                os.environ[ownership.GIT_TIMEOUT_ENV_VAR] = old
            else:
                os.environ.pop(ownership.GIT_TIMEOUT_ENV_VAR, None)

    def test_env_override_invalid_falls_back(self):
        old = os.environ.get(ownership.GIT_TIMEOUT_ENV_VAR)
        try:
            for bad in ["not-a-number", "-2.0", "0", "0.9", "50.0", ""]:
                os.environ[ownership.GIT_TIMEOUT_ENV_VAR] = bad
                self.assertEqual(ownership.get_git_timeout(), 3.0)
        finally:
            if old is not None:
                os.environ[ownership.GIT_TIMEOUT_ENV_VAR] = old
            else:
                os.environ.pop(ownership.GIT_TIMEOUT_ENV_VAR, None)


if __name__ == "__main__":
    unittest.main()


# —— scope_report（v3.2 交付观测分桶：既有改动豁免口径） ——

def _fact(path, layer, status, orig_path=None, index_oid=None,
          worktree_oid=None):
    """构造最小事实记录（其余不适用侧为 None；测试专用装置）。"""
    return {
        "path": path,
        "layer": layer,
        "status": status,
        "orig_path": orig_path,
        "head_mode": None,
        "head_oid": None,
        "index_mode": None,
        "index_oid": index_oid,
        "worktree_mode": None,
        "worktree_oid": worktree_oid,
        "type": "file",
        "target": None,
    }


class TestScopeReport(unittest.TestCase):
    """scope_report 四类规格场景（事实记录用装置直接构造）。"""

    def test_committed_out_of_scope_identified(self):
        # 越界已提交改动被识别：committed 层记录永不豁免（即使同一
        # 路径起始时也有既有改动）；rename 的源路径一并参与分桶
        leaked = _fact("src/leaked-new.txt", "committed", "R",
                       orig_path="src/leaked-old.txt", index_oid="b" * 40)
        dirty = _fact("src/leaked-new.txt", "worktree", "M",
                      worktree_oid="a" * 40)
        report = ownership.scope_report(
            [leaked], ["src/allowed/**"], [dirty])
        self.assertEqual(report["in_scope"], [])
        self.assertEqual(report["out_of_scope"],
                         ["src/leaked-new.txt", "src/leaked-old.txt"])
        self.assertEqual(report["pre_existing"], [])

    def test_untouched_pre_existing_exempt(self):
        # 未触碰的既有改动豁免：当前记录与 dirty_at_start 全等 →
        # pre_existing，不进 in_scope / out_of_scope
        current = _fact("user.txt", "worktree", "M", worktree_oid="a" * 40)
        report = ownership.scope_report([current], ["src/**"], [current])
        self.assertEqual(report["pre_existing"], ["user.txt"])
        self.assertEqual(report["in_scope"], [])
        self.assertEqual(report["out_of_scope"], [])

    def test_remodified_pre_existing_not_exempt(self):
        # 被再次修改的既有改动不豁免：worktree 层对象号变了 → 不全等
        # → 按 ownership 正常分桶（glob 命中 → in_scope）
        before = _fact("user.txt", "worktree", "M", worktree_oid="a" * 40)
        after = _fact("user.txt", "worktree", "M", worktree_oid="b" * 40)
        report = ownership.scope_report([after], ["user.txt"], [before])
        self.assertEqual(report["in_scope"], ["user.txt"])
        self.assertEqual(report["out_of_scope"], [])
        self.assertEqual(report["pre_existing"], [])

    def test_glob_hit_in_scope(self):
        # glob 命中：目录前缀形式按路径段边界命中后代文件
        fact = _fact("src/auth/x.ts", "worktree", "M", worktree_oid="c" * 40)
        report = ownership.scope_report([fact], ["src/auth/**"], [])
        self.assertEqual(report["in_scope"], ["src/auth/x.ts"])
        self.assertEqual(report["out_of_scope"], [])
        self.assertEqual(report["pre_existing"], [])


class TestScopeReportConductorInternal(unittest.TestCase):
    """`.glm-conductor/` 下的候选不进任何桶（M5）：与 delivery.observe
    的 facts 过滤共用 delivery.is_conductor_internal 这一条规则。"""

    def test_rename_out_of_conductor_dir_in_scope_once(self):
        # rename 出编排器目录：orig_path 在 .glm-conductor/ 下 → 只按
        # 新路径分桶（内部路径不进 out_of_scope，不重复计数）
        fact = _fact("docs/x.md", "committed", "R",
                     orig_path=".glm-conductor/x", index_oid="b" * 40)
        report = ownership.scope_report([fact], ["docs/**"], [])
        self.assertEqual(report["in_scope"], ["docs/x.md"])
        self.assertEqual(report["out_of_scope"], [])
        self.assertNotIn(".glm-conductor/x", report["in_scope"])
        self.assertNotIn(".glm-conductor/x", report["out_of_scope"])
        self.assertEqual(report["pre_existing"], [])

    def test_internal_path_lands_in_no_bucket_not_even_pre_existing(self):
        # 路径自身在 .glm-conductor/ 下：与起始快照全等也不豁免进
        # pre_existing——三个桶全空
        record = _fact(".glm-conductor/x", "worktree", "M",
                       worktree_oid="a" * 40)
        report = ownership.scope_report([record], ["src/**"], [dict(record)])
        self.assertEqual(report["in_scope"], [])
        self.assertEqual(report["out_of_scope"], [])
        self.assertEqual(report["pre_existing"], [])

    def test_rename_into_conductor_dir_contributes_nothing(self):
        # rename 进编排器目录（新路径是内部路径）：整条事实按路径自
        # 身跳过，外部 orig_path 也不单独分桶（真实观测里 observe 已
        # 把 path 在 .glm-conductor/ 下的事实整体过滤）
        fact = _fact(".glm-conductor/y", "committed", "R",
                     orig_path="docs/old.md", index_oid="b" * 40)
        report = ownership.scope_report([fact], ["docs/**"], [])
        self.assertEqual(report, {"in_scope": [], "out_of_scope": [],
                                  "pre_existing": []})

    def test_paths_outside_stay_bucketed_as_today(self):
        # 对照（M5 接口不变式）：路径与 orig_path 都在 .glm-conductor/
        # 之外 → 分桶与既有口径完全一致
        fact = _fact("docs/x.md", "committed", "R",
                     orig_path="docs/old.md", index_oid="b" * 40)
        report = ownership.scope_report([fact], ["docs/x.md"], [])
        self.assertEqual(report["in_scope"], ["docs/x.md"])
        self.assertEqual(report["out_of_scope"], ["docs/old.md"])
        self.assertEqual(report["pre_existing"], [])


class TestScopeReportCaseSensitivity(unittest.TestCase):
    """Windows 文件系统大小写不敏感 → scope 匹配在其上大小写不敏感
    （L11）；报告路径保持 git 给出的原样大小写。"""

    def test_compile_flags_follow_case_insensitive_fs(self):
        # 两个 re.compile 都按 _CASE_INSENSITIVE_FS 决定 flag：Windows
        # 上带 IGNORECASE，POSIX 上不带任何 flag（大小写敏感）
        for pattern in ("README.md", "src/*.ts"):
            compiled = ownership.compile_pattern(pattern)
            self.assertEqual(
                bool(compiled.flags & re.IGNORECASE),
                ownership._CASE_INSENSITIVE_FS,
                msg="flag mismatch for %r" % (pattern,))

    @unittest.skipIf(os.name != "nt",
                     "case-insensitive scope match is Windows-only"
                     " behaviour (the Windows file system is"
                     " case-insensitive)")
    def test_windows_scope_covers_case_variant(self):
        # scope README.md 覆盖 git 报告的 readme.md；报告路径保持
        # git 的原样大小写（不归一、不改写）
        fact = _fact("readme.md", "worktree", "M", worktree_oid="d" * 40)
        report = ownership.scope_report([fact], ["README.md"], [])
        self.assertEqual(report["in_scope"], ["readme.md"])
        self.assertEqual(report["out_of_scope"], [])
        self.assertNotIn("README.md", report["in_scope"])

    @unittest.skipIf(os.name == "nt",
                     "the case-sensitive scope match exists only on"
                     " POSIX; on Windows the file system is"
                     " case-insensitive so scopes match"
                     " case-insensitively (_CASE_INSENSITIVE_FS)")
    def test_posix_scope_match_is_case_sensitive(self):
        fact = _fact("readme.md", "worktree", "M", worktree_oid="d" * 40)
        report = ownership.scope_report([fact], ["README.md"], [])
        self.assertEqual(report["out_of_scope"], ["readme.md"])
        self.assertEqual(report["in_scope"], [])


if __name__ == "__main__":
    unittest.main()
