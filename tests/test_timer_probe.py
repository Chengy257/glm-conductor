#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""runtime.timer_probe 单元测试。

运行：
    cd <repo_root> && python3 -X utf8 -m unittest tests.test_timer_probe -v

除「真实进程探针」一组外全部离线：进程表来源经 mock / 临时目录注
入，不 spawn 真实 PowerShell / ps；真实探针组仅启动一个自带唯一标
记的 60 s 自杀式 python 子进程并即时回收（Windows 经 PowerShell
CIM 读真实进程表，本组是规格点名的实机探针用例）。
"""

import os
import subprocess
import sys
import tempfile
import time
import unittest
import uuid
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "plugins" / "glm-conductor"))
from runtime import timer_probe  # noqa: E402
from runtime.timer_probe import (  # noqa: E402
    ABSENT,
    DEFAULT_TIMEOUT_SECONDS,
    LIVENESS_STATES,
    MAX_ANCESTOR_HOPS,
    METHOD_CIM,
    METHOD_NONE,
    METHOD_PROCFS,
    METHOD_PS,
    METHODS,
    PROC_ROOT,
    RUNNING,
    UNKNOWN,
    find,
    running,
    snapshot,
    windows_command,
)


class VocabularyTests(unittest.TestCase):
    """词汇表与数值常量（规格逐字接口面）。"""

    def test_constant_values(self):
        self.assertEqual(RUNNING, "running")
        self.assertEqual(ABSENT, "absent")
        self.assertEqual(UNKNOWN, "unknown")
        self.assertEqual(METHOD_CIM, "cim")
        self.assertEqual(METHOD_PROCFS, "procfs")
        self.assertEqual(METHOD_PS, "ps")
        self.assertEqual(METHOD_NONE, "none")
        self.assertEqual(LIVENESS_STATES, ("running", "absent", "unknown"))
        self.assertEqual(METHODS, ("cim", "procfs", "ps", "none"))
        self.assertEqual(DEFAULT_TIMEOUT_SECONDS, 8.0)
        self.assertEqual(MAX_ANCESTOR_HOPS, 16)
        self.assertEqual(PROC_ROOT, "/proc")


class WindowsCommandTests(unittest.TestCase):
    """windows_command() 的规格逐字 argv。"""

    def test_exact_argv(self):
        self.assertEqual(windows_command(), [
            "powershell", "-NoProfile", "-NonInteractive", "-Command",
            "[Console]::OutputEncoding=[System.Text.Encoding]::UTF8;"
            " Get-CimInstance Win32_Process"
            " | Select-Object ProcessId,ParentProcessId,CommandLine"
            " | ConvertTo-Json -Compress",
        ])


def _base_rows():
    """find 用基础行集：AAA 挂在祖先链 400 → 200 → 100 三代 +
    链外行 300 / 500 挂 BBB（AAA 与 BBB 互不为子串）。"""
    return [
        (1, 0, "/sbin/init"),
        (100, 1, "bash -c echo AAA"),
        (200, 100, "bash -c echo AAA"),
        (300, 1, "python -c print(BBB)"),
        (400, 200, "python -c sleep AAA"),
        (500, 300, "tail BBB-log"),
    ]


class FindTests(unittest.TestCase):
    """find：命中 / 未命中 / 排序 / ValueError / own_pid 与祖先排除 /
    环路终止 / 跳数上限。"""

    def test_matching_rows_found(self):
        self.assertEqual(find("AAA", _base_rows()), [100, 200, 400])

    def test_no_match_gives_empty_list(self):
        self.assertEqual(find("ZZZ", _base_rows()), [])

    def test_result_is_sorted_ascending(self):
        rows = [(900, 0, "AAA"), (50, 0, "AAA"), (700, 0, "AAA")]
        self.assertEqual(find("AAA", rows), [50, 700, 900])

    def test_substring_containment_matches(self):
        # 命中语义是子串包含：更短的 id 也命中同一行
        self.assertEqual(find("AA", _base_rows()), [100, 200, 400])

    def test_different_id_is_not_matched(self):
        # 只含不同 id 的行不命中：AAA 与 BBB 互不为子串
        self.assertEqual(find("AAA", _base_rows()), [100, 200, 400])
        self.assertEqual(find("BBB", _base_rows()), [300, 500])
        self.assertNotIn(300, find("AAA", _base_rows()))
        self.assertNotIn(100, find("BBB", _base_rows()))

    def test_empty_and_non_str_carrier_id_raise(self):
        for bad in ("", None, 123):
            with self.assertRaises(ValueError):
                find(bad, _base_rows())

    def test_non_list_rows_raise(self):
        for bad in (None, 12345, {"a": 1}, "AAA", {"AAA"}):
            with self.assertRaises(ValueError):
                find("AAA", bad)

    def test_own_pid_excluded(self):
        # own_pid 本身命中但被排除；链外行照常返回
        self.assertEqual(find("AAA", _base_rows(), own_pid=400), [])

    def test_own_pid_not_in_rows_excludes_only_itself(self):
        self.assertEqual(find("AAA", _base_rows(), own_pid=99999),
                         [100, 200, 400])

    def test_three_ancestor_chain_excluded(self):
        # 链 400 → 200 → 100 → 1（ppid 0 即停）：三代祖先连同自身
        # 全排除 → AAA 无剩余命中
        self.assertEqual(find("AAA", _base_rows(), own_pid=400), [])
        # BBB 不在链上：排除不影响链外命中
        self.assertEqual(find("BBB", _base_rows(), own_pid=400),
                         [300, 500])

    def test_cycle_in_ppid_links_terminates(self):
        # ppid 环 1 ⇄ 2：上溯在已访问 pid 处终止，不悬挂
        cyclic = [
            (1, 2, "AAA"), (2, 1, "AAA"), (3, 2, "AAA"),
            (9, 0, "AAA"),
        ]
        self.assertEqual(find("AAA", cyclic, own_pid=3), [9])

    def test_ancestor_hop_cap(self):
        # 20 级链只上溯 MAX_ANCESTOR_HOPS = 16 跳：排除 {20..4}，
        # 链顶 1 / 2 / 3 三代仍在结果里
        chain = [(pid, pid - 1, "AAA") for pid in range(1, 21)]
        chain[0] = (1, 0, "AAA")
        self.assertEqual(
            sorted(find("AAA", chain, own_pid=20)),
            [1, 2, 3])


class RunningTests(unittest.TestCase):
    """running 注入 rows：RUNNING / ABSENT / UNKNOWN / 恰三键 /
    ValueError / 注入时不 spawn。"""

    def test_running_state_with_injected_rows(self):
        rows = [(4242, 1, "sleep 6 # --carrier AAA"), (4243, 1, "other")]
        result = running("AAA", rows=rows, method=METHOD_CIM)
        self.assertEqual(result, {"state": RUNNING, "method": METHOD_CIM,
                                  "pids": [4242]})
        self.assertEqual(sorted(result), ["method", "pids", "state"])
        self.assertIn(result["state"], LIVENESS_STATES)
        self.assertIn(result["method"], METHODS)

    def test_absent_state_with_injected_rows(self):
        rows = [(4242, 1, "sleep 6 # no id here")]
        result = running("AAA", rows=rows, method=METHOD_CIM)
        self.assertEqual(result, {"state": ABSENT, "method": METHOD_CIM,
                                  "pids": []})

    def test_unknown_with_method_given_and_rows_none(self):
        # rows=None + method 给定 → UNKNOWN 且不 spawn（注入约定：
        # 任一给定即注入）。快照函数以 Mock 顶替以断言未调用。
        with mock.patch.object(timer_probe, "snapshot") as snap:
            result = running("AAA", rows=None, method=METHOD_CIM)
        self.assertEqual(result, {"state": UNKNOWN, "method": METHOD_CIM,
                                  "pids": []})
        snap.assert_not_called()

    def test_rows_without_method_still_honored(self):
        # 注入约定的另一半：只给 rows 也算注入——数据被使用、method
        # 原样带回 None、不 spawn
        rows = [(4242, 1, "sleep 6 # AAA")]
        with mock.patch.object(timer_probe, "snapshot") as snap:
            result = running("AAA", rows=rows, method=None)
        self.assertEqual(result, {"state": RUNNING, "method": None,
                                  "pids": [4242]})
        snap.assert_not_called()

    def test_empty_carrier_id_raises(self):
        for bad in ("", None, 123):
            with self.assertRaises(ValueError):
                running(bad, rows=_base_rows(), method=METHOD_CIM)

    def test_neither_rows_nor_method_snapshots(self):
        # 两者皆 None → 现读快照路径（以 Mock 顶替 snapshot 验证派发）
        with mock.patch.object(
                timer_probe, "snapshot",
                return_value=(_base_rows(), METHOD_CIM)) as snap:
            result = running("AAA")
        self.assertEqual(result, {"state": RUNNING, "method": METHOD_CIM,
                                  "pids": [100, 200, 400]})
        snap.assert_called_once_with(DEFAULT_TIMEOUT_SECONDS)


class RetryTests(unittest.TestCase):
    """running 的 retry_seconds：ABSENT 才重试、注入数据不重试、
    UNKNOWN 不重试、重试后重算。"""

    def test_retry_after_absent_recovers_running(self):
        rows_no = [(4242, 1, "nothing here")]
        rows_yes = [(4242, 1, "sleep 6 # AAA")]
        with mock.patch.object(
                timer_probe, "snapshot",
                side_effect=[(rows_no, METHOD_CIM),
                             (rows_yes, METHOD_CIM)]) as snap:
            result = running("AAA", retry_seconds=0.01)
        self.assertEqual(result, {"state": RUNNING, "method": METHOD_CIM,
                                  "pids": [4242]})
        self.assertEqual(snap.call_count, 2)

    def test_injected_rows_never_retry(self):
        rows_no = [(4242, 1, "nothing here")]
        with mock.patch.object(timer_probe, "snapshot") as snap:
            result = running("AAA", rows=rows_no, method=METHOD_CIM,
                             retry_seconds=0.5)
        self.assertEqual(result, {"state": ABSENT, "method": METHOD_CIM,
                                  "pids": []})
        snap.assert_not_called()

    def test_zero_retry_seconds_means_single_snapshot(self):
        rows_no = [(4242, 1, "nothing here")]
        rows_yes = [(4242, 1, "sleep 6 # AAA")]
        with mock.patch.object(
                timer_probe, "snapshot",
                side_effect=[(rows_no, METHOD_CIM),
                             (rows_yes, METHOD_CIM)]) as snap:
            result = running("AAA", retry_seconds=0.0)
        self.assertEqual(result, {"state": ABSENT, "method": METHOD_CIM,
                                  "pids": []})
        snap.assert_called_once()

    def test_unknown_never_retries(self):
        # 首读即 rows=None（环境故障）→ UNKNOWN，不触发重试
        rows_yes = [(4242, 1, "sleep 6 # AAA")]
        with mock.patch.object(
                timer_probe, "snapshot",
                side_effect=[(None, METHOD_NONE),
                             (rows_yes, METHOD_CIM)]) as snap:
            result = running("AAA", retry_seconds=0.01)
        self.assertEqual(result, {"state": UNKNOWN, "method": METHOD_NONE,
                                  "pids": []})
        snap.assert_called_once()

    def test_retry_snapshot_none_gives_unknown(self):
        # 首读 ABSENT → 重试；重试快照 rows=None → 按 UNKNOWN 判出
        rows_no = [(4242, 1, "nothing here")]
        with mock.patch.object(
                timer_probe, "snapshot",
                side_effect=[(rows_no, METHOD_CIM),
                             (None, METHOD_NONE)]) as snap:
            result = running("AAA", retry_seconds=0.01)
        self.assertEqual(result, {"state": UNKNOWN, "method": METHOD_NONE,
                                  "pids": []})
        self.assertEqual(snap.call_count, 2)


class SnapshotDispatchTests(unittest.TestCase):
    """snapshot 按 sys.platform 派发；未知平台 → (None, none)。"""

    def _dispatch(self, platform, timeout=DEFAULT_TIMEOUT_SECONDS):
        """patch sys.platform 与三个 snapshotter 后跑一次 snapshot →
        (结果, 各 snapshotter 的 Mock)。"""
        snaps = {
            "_windows_snapshot": mock.Mock(return_value=[(1, 0, "w")]),
            "_procfs_snapshot": mock.Mock(return_value=[(2, 0, "l")]),
            "_ps_snapshot": mock.Mock(return_value=[(3, 0, "m")]),
        }
        with mock.patch.object(sys, "platform", platform), \
                mock.patch.object(timer_probe, "_windows_snapshot",
                                  snaps["_windows_snapshot"]), \
                mock.patch.object(timer_probe, "_procfs_snapshot",
                                  snaps["_procfs_snapshot"]), \
                mock.patch.object(timer_probe, "_ps_snapshot",
                                  snaps["_ps_snapshot"]):
            return snapshot(timeout), snaps

    def test_win32_dispatches_to_cim(self):
        (rows, method), snaps = self._dispatch("win32")
        self.assertEqual((rows, method),
                         ([(1, 0, "w")], METHOD_CIM))
        snaps["_windows_snapshot"].assert_called_once_with(
            DEFAULT_TIMEOUT_SECONDS)
        snaps["_procfs_snapshot"].assert_not_called()
        snaps["_ps_snapshot"].assert_not_called()

    def test_win32_passes_custom_timeout(self):
        _, snaps = self._dispatch("win32", timeout=2.5)
        snaps["_windows_snapshot"].assert_called_once_with(2.5)

    def test_linux_dispatches_to_procfs(self):
        (rows, method), snaps = self._dispatch("linux")
        self.assertEqual((rows, method),
                         ([(2, 0, "l")], METHOD_PROCFS))
        snaps["_procfs_snapshot"].assert_called_once_with(
            DEFAULT_TIMEOUT_SECONDS)
        snaps["_windows_snapshot"].assert_not_called()
        snaps["_ps_snapshot"].assert_not_called()

    def test_darwin_dispatches_to_ps(self):
        (rows, method), snaps = self._dispatch("darwin")
        self.assertEqual((rows, method),
                         ([(3, 0, "m")], METHOD_PS))
        snaps["_ps_snapshot"].assert_called_once_with(
            DEFAULT_TIMEOUT_SECONDS)
        snaps["_windows_snapshot"].assert_not_called()
        snaps["_procfs_snapshot"].assert_not_called()

    def test_unknown_platform_falls_back_to_none(self):
        (rows, method), snaps = self._dispatch("sunos5")
        self.assertEqual((rows, method), (None, METHOD_NONE))
        for name in ("_windows_snapshot", "_procfs_snapshot",
                     "_ps_snapshot"):
            snaps[name].assert_not_called()


class WindowsSnapshotTests(unittest.TestCase):
    """_windows_snapshot：JSON list / 单对象 / null / 缺 CommandLine /
    非 JSON / 超时 → None；subprocess.run 调用形状。"""

    def _run(self, stdout):
        """以假 CompletedProcess 顶替 subprocess.run 后跑一次 CIM
        快照 → (rows, run Mock)。"""
        completed = mock.Mock(stdout=stdout)
        with mock.patch.object(timer_probe.subprocess, "run",
                               return_value=completed) as run:
            rows = timer_probe._windows_snapshot(2.0)
        return rows, run

    def test_json_list_becomes_rows(self):
        payload = b'[{"ProcessId": 10, "ParentProcessId": 1, ' \
                  b'"CommandLine": "bash -c echo AAA"}]'
        rows, _ = self._run(payload)
        self.assertEqual(rows, [(10, 1, "bash -c echo AAA")])

    def test_empty_list_gives_empty_rows(self):
        rows, _ = self._run(b"[]")
        self.assertEqual(rows, [])

    def test_single_object_becomes_one_row(self):
        # ConvertTo-Json 对单元素集合的收缩形态：顶层 dict = 单进程
        payload = b'{"ProcessId": 5, "ParentProcessId": 0}'
        rows, _ = self._run(payload)
        self.assertEqual(rows, [(5, 0, "")])

    def test_null_or_missing_commandline_becomes_empty(self):
        payload = b'{"ProcessId": 5, "ParentProcessId": 0, ' \
                  b'"CommandLine": null}'
        rows, _ = self._run(payload)
        self.assertEqual(rows, [(5, 0, "")])

    def test_invalid_json_gives_none(self):
        rows, _ = self._run(b"<not json>")
        self.assertIsNone(rows)

    def test_timeout_gives_none(self):
        with mock.patch.object(
                timer_probe.subprocess, "run",
                side_effect=subprocess.TimeoutExpired("powershell", 2.0)):
            self.assertIsNone(timer_probe._windows_snapshot(2.0))

    def test_non_numeric_pid_gives_none(self):
        rows, _ = self._run(b'[{"ProcessId": "abc", '
                            b'"ParentProcessId": 1}]')
        self.assertIsNone(rows)

    def test_run_call_shape(self):
        # stdout / stderr 接管 + timeout 透传 + creationflags 经
        # getattr 取（非 Windows 平台为 0）
        _, run = self._run(b"[]")
        kwargs = run.call_args[1]
        self.assertEqual(kwargs["stdout"], subprocess.PIPE)
        self.assertEqual(kwargs["stderr"], subprocess.PIPE)
        self.assertEqual(kwargs["timeout"], 2.0)
        self.assertEqual(
            kwargs["creationflags"],
            getattr(subprocess, "CREATE_NO_WINDOW", 0))
        self.assertEqual(
            run.call_args[0],
            (["powershell", "-NoProfile", "-NonInteractive", "-Command",
              "[Console]::OutputEncoding=[System.Text.Encoding]::UTF8;"
              " Get-CimInstance Win32_Process"
              " | Select-Object ProcessId,ParentProcessId,CommandLine"
              " | ConvertTo-Json -Compress"],))


class ProcfsSnapshotTests(unittest.TestCase):
    """_procfs_snapshot：临时 PROC_ROOT 两目录（一不可读）+ 目录缺失。"""

    def test_two_entries_one_unreadable(self):
        # 跨平台模拟「不可读」：空目录缺 cmdline 文件 → 该条目跳过；
        # 另造一个非数字目录名验证目录名过滤
        with tempfile.TemporaryDirectory() as tmp:
            good = os.path.join(tmp, "4242")
            os.mkdir(good)
            with open(os.path.join(good, "cmdline"), "wb") as handle:
                handle.write(b"python\x00-c\x00time.sleep(60)\x00\x00")
            with open(os.path.join(good, "status"), "w",
                      encoding="utf-8") as handle:
                handle.write("Name:\tpython\nPPid:\t1\n")
            os.mkdir(os.path.join(tmp, "4243"))  # 空：cmdline 读不出 → 跳过
            os.mkdir(os.path.join(tmp, "nonnumeric"))
            with mock.patch.object(timer_probe, "PROC_ROOT", tmp):
                rows = timer_probe._procfs_snapshot(2.0)
        self.assertEqual(rows, [(4242, 1, "python -c time.sleep(60)")])

    def test_missing_proc_root_gives_none(self):
        with tempfile.TemporaryDirectory() as tmp:
            missing = os.path.join(tmp, "no-such-dir")
            with mock.patch.object(timer_probe, "PROC_ROOT", missing):
                self.assertIsNone(timer_probe._procfs_snapshot(2.0))


class PsSnapshotTests(unittest.TestCase):
    """_ps_snapshot：输出行解析 / 残行与空行 / 超时与非数值 pid。"""

    def _run(self, stdout):
        """以假 stdout 字节流顶替 subprocess.run 后跑一次 ps 快照 →
        (rows, run Mock)。"""
        completed = mock.Mock(stdout=stdout)
        with mock.patch.object(timer_probe.subprocess, "run",
                               return_value=completed) as run:
            rows = timer_probe._ps_snapshot(2.0)
        return rows, run

    def test_output_lines_become_rows(self):
        completed_stdout = b"  123     45 /bin/sleep 60\n" \
                           b"  130     1\n" \
                           b"\n" \
                           b"  131     1 tail -f a b c\n" \
                           b"junk\n"
        rows, _ = self._run(completed_stdout)
        self.assertEqual(rows, [
            (123, 45, "/bin/sleep 60"),
            (130, 1, ""),
            (131, 1, "tail -f a b c"),
        ])

    def test_timeout_gives_none(self):
        with mock.patch.object(
                timer_probe.subprocess, "run",
                side_effect=subprocess.TimeoutExpired("ps", 2.0)):
            self.assertIsNone(timer_probe._ps_snapshot(2.0))

    def test_non_numeric_pid_gives_none(self):
        rows, _ = self._run(b"abc 1 x\n")
        self.assertIsNone(rows)


class RealProbeTests(unittest.TestCase):
    """真实进程表探针：本机起一个带唯一标记的 python 子进程做全程
    验证（规格点名的实机用例；method == none 的机器整组跳过）。"""

    def test_live_carrier_lifecycle(self):
        marker = "--glm-conductor-probe-" + uuid.uuid4().hex
        child = subprocess.Popen(
            [sys.executable, "-c", "import time; time.sleep(60)", marker])
        self.addCleanup(child.wait)
        self.addCleanup(child.terminate)
        probe = running(marker)
        if probe["method"] == METHOD_NONE:
            child.terminate()
            child.wait()
            self.skipTest("no process-table source on this machine")
        self.assertEqual(probe["state"], RUNNING)
        child.terminate()
        child.wait()
        state = probe["state"]
        for _ in range(20):
            time.sleep(0.1)
            state = running(marker)["state"]
            if state == ABSENT:
                break
        self.assertEqual(state, ABSENT)

    def test_never_started_carrier_is_absent(self):
        marker = "--glm-conductor-probe-" + uuid.uuid4().hex
        probe = running(marker)
        if probe["method"] == METHOD_NONE:
            self.skipTest("no process-table source on this machine")
        self.assertEqual(probe["state"], ABSENT)


if __name__ == "__main__":
    unittest.main()
