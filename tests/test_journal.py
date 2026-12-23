#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""runtime.journal 单元测试（v2 工作块 B1.3）。

运行：
    python3 -m unittest tests.test_journal -v

覆盖：
    - journal_path 布局；
    - append_event：词汇封闭 / ts 管理 / UTF-8 单行格式 / 追加不覆盖；
      task_id 必须是字母数字开头、仅含字母数字与连字符（p0-oid-paths
      M8：路径分隔符 / ".." / 空串等在任何 I/O 之前 JournalError，盘面
      零创建）；读者（journal_path / read_events / tail_events）保持
      宽容不校验。
"""

import sys, unittest
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "plugins" / "glm-conductor"))
from runtime import journal

import json
import re
import tempfile
from datetime import datetime

TASK_ID = "task-test-7f3a2c"

# 自动生成 ts 的形态：UTC ISO8601，毫秒精度，偏移 "+00:00"
TS_AUTO_RE = re.compile(
    r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\.\d{3}\+00:00$")


class JournalTestCase(unittest.TestCase):
    """公共临时仓库根目录基类。"""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = self._tmp.name

    # —— 辅助 ——

    def raw_lines(self, task_id=TASK_ID):
        """按原始文本行读取 journal 文件（不经过 journal 模块解析）。

        与 read_events 一致按 "\n" 切分（不用 splitlines，避免在
        U+0085/U+2028/U+2029 处错误断行）；文件以 "\n" 结尾时去掉末尾
        的空串元素，保持「一条事件一个元素」的语义。
        """
        path = journal.journal_path(self.root, task_id)
        with path.open("r", encoding="utf-8") as fh:
            lines = fh.read().split("\n")
        if lines and lines[-1] == "":
            lines.pop()
        return lines

    def write_raw(self, text, task_id=TASK_ID):
        """绕过 append_event 手工写 journal 文件（构造坏行/空白行场景）。"""
        path = journal.journal_path(self.root, task_id)
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("w", encoding="utf-8", newline="\n") as fh:
            fh.write(text)


class TestJournalPath(JournalTestCase):

    def test_journal_path_layout(self):
        expected = (Path(self.root) / ".glm-conductor" / "tasks" / TASK_ID
                    / "events.jsonl")
        self.assertEqual(journal.journal_path(self.root, TASK_ID), expected)


class TestAppendEvent(JournalTestCase):

    def test_append_returns_event_with_ts(self):
        written = journal.append_event(
            self.root, TASK_ID,
            {"event": "validation_recorded", "command": "pytest", "status": "pass"})
        self.assertIsInstance(written, dict)
        self.assertEqual(written["event"], "validation_recorded")
        self.assertEqual(written["command"], "pytest")
        self.assertIn("ts", written)

    def test_ts_auto_is_iso8601_utc(self):
        written = journal.append_event(self.root, TASK_ID, {"event": "task_started"})
        ts = written["ts"]
        self.assertRegex(ts, TS_AUTO_RE)
        # 可被 fromisoformat 解析且确为 UTC
        parsed = datetime.fromisoformat(ts)
        self.assertEqual(parsed.utcoffset().total_seconds(), 0.0)

    def test_ts_explicit_adopted(self):
        explicit = "2026-08-28T00:00:00.000+00:00"
        written = journal.append_event(
            self.root, TASK_ID, {"event": "review_recorded", "verdict": "ship"},
            ts=explicit)
        self.assertEqual(written["ts"], explicit)
        events = journal.read_events(self.root, TASK_ID)
        self.assertEqual(events[0]["ts"], explicit)

    def test_event_with_ts_key_rejected(self):
        with self.assertRaises(journal.JournalError):
            journal.append_event(
                self.root, TASK_ID,
                {"event": "task_started", "ts": "2026-01-01T00:00:00+00:00"})
        self.assertFalse(journal.journal_path(self.root, TASK_ID).exists())

    def test_event_non_dict_rejected(self):
        for bad in ("route_selected", 42, None, ["event"], ("event",)):
            with self.assertRaises(journal.JournalError, msg=repr(bad)):
                journal.append_event(self.root, TASK_ID, bad)
        self.assertFalse(journal.journal_path(self.root, TASK_ID).exists())

    def test_event_missing_name_rejected(self):
        for bad in ({}, {"mode": "full"}, {"event": 123}, {"event": None}):
            with self.assertRaises(journal.JournalError, msg=repr(bad)):
                journal.append_event(self.root, TASK_ID, bad)
        self.assertFalse(journal.journal_path(self.root, TASK_ID).exists())

    def test_event_empty_name_rejected(self):
        with self.assertRaises(journal.JournalError):
            journal.append_event(self.root, TASK_ID, {"event": ""})
        self.assertFalse(journal.journal_path(self.root, TASK_ID).exists())

    def test_event_name_outside_vocabulary_rejected_before_io(self):
        """非法事件名抛 JournalError 且文件未被创建（封闭词汇强制）。"""
        for bad_name in ("route_selected", "task_created", "completed",
                         "waiting_quota", "gate_blocked", "implementation_started",
                         "workflow_started"):
            with self.assertRaises(journal.JournalError) as cm:
                journal.append_event(self.root, TASK_ID, {"event": bad_name})
            self.assertIn("allowed task events", str(cm.exception))
        self.assertFalse(journal.journal_path(self.root, TASK_ID).exists())
        # 恰十三名逐一合法写入（词汇内不受限）
        for name in journal.TASK_EVENTS:
            journal.append_event(self.root, TASK_ID, {"event": name})
        names = [e["event"] for e in journal.read_events(self.root, TASK_ID)]
        self.assertEqual(names, list(journal.TASK_EVENTS))

    def test_cancel_requested_appendable_and_workflow_started_rejected(self):
        """v3.2 词汇：cancel_requested 可追加；旧事件名 workflow_started
        随批次事实模型退役、被封闭词汇拒绝。"""
        self.assertIn("cancel_requested", journal.TASK_EVENTS)
        written = journal.append_event(
            self.root, TASK_ID,
            {"event": "cancel_requested", "requested_by": "user"})
        self.assertEqual(written["event"], "cancel_requested")
        self.assertEqual(written.get("requested_by"), "user")
        self.assertEqual(
            [e["event"] for e in journal.read_events(self.root, TASK_ID)],
            ["cancel_requested"])
        with self.assertRaises(journal.JournalError) as cm:
            journal.append_event(self.root, TASK_ID,
                                 {"event": "workflow_started"})
        self.assertIn("workflow_started", str(cm.exception))
        self.assertNotIn("workflow_started", journal.TASK_EVENTS)

    def test_wake_patrol_appendable_and_read_back(self):
        """v3.2 词汇新增 wake_patrol：可追加、读回同名（巡视唤醒不计数）。"""
        written = journal.append_event(
            self.root, TASK_ID,
            {"event": "wake_patrol", "count": 0, "max": 3,
             "carrier_id": "carrier-bg-1"})
        self.assertEqual(written["event"], "wake_patrol")
        self.assertEqual(written.get("count"), 0)
        self.assertEqual(written.get("max"), 3)
        self.assertEqual(written.get("carrier_id"), "carrier-bg-1")
        events = journal.read_events(self.root, TASK_ID)
        self.assertEqual([e["event"] for e in events], ["wake_patrol"])
        self.assertEqual(events[0]["count"], 0)
        self.assertEqual(events[0]["max"], 3)
        self.assertEqual(events[0]["carrier_id"], "carrier-bg-1")

    def test_append_creates_missing_dirs(self):
        # M8 之后 append_event 拒绝含路径分隔符的 task_id（见
        # TestAppendEventTaskIdGuard）；「目录自动创建」正例改用合法 id
        path = journal.journal_path(self.root, "fresh-task-9f8e7d")
        self.assertFalse(path.exists())
        journal.append_event(self.root, "fresh-task-9f8e7d",
                             {"event": "task_started"})
        self.assertTrue(path.is_file())

    def test_two_appends_keep_existing_content(self):
        journal.append_event(self.root, TASK_ID, {"event": "task_started"})
        journal.append_event(self.root, TASK_ID, {"event": "run_bound",
                                                 "mode": "delegate"})
        events = journal.read_events(self.root, TASK_ID)
        self.assertEqual(len(events), 2)
        self.assertEqual([e["event"] for e in events],
                         ["task_started", "run_bound"])

    def test_line_format_utf8_and_key_order(self):
        journal.append_event(
            self.root, TASK_ID,
            {"event": "validation_recorded", "command": "python3 -m unittest",
             "note": "中文备注"})
        lines = self.raw_lines()
        self.assertEqual(len(lines), 1)
        line = lines[0]
        # UTF-8 原样写入（ensure_ascii=False），中文不转义
        self.assertIn("中文备注", line)
        # 单行 JSON：ts 由模块管理置首，调用方键保持插入序
        self.assertTrue(line.startswith('{"ts":'))
        record = json.loads(line)
        self.assertEqual(
            list(record.keys()),
            ["ts", "event", "command", "note"])

    def test_input_dict_not_mutated(self):
        event = {"event": "review_recorded"}
        journal.append_event(self.root, TASK_ID, event)
        self.assertEqual(event, {"event": "review_recorded"})


class TestReadEvents(JournalTestCase):

    def test_read_missing_file_returns_empty(self):
        self.assertEqual(journal.read_events(self.root, TASK_ID), [])

    def test_roundtrip_multiple_order_content(self):
        first = {"event": "task_started", "task_id": TASK_ID}
        second = {"event": "run_bound", "mode": "delegate",
                  "note": "route note"}
        third = {"event": "validation_recorded", "command": "python3 -m unittest",
                 "status": "pass"}
        journal.append_event(self.root, TASK_ID, first)
        journal.append_event(self.root, TASK_ID, second)
        journal.append_event(self.root, TASK_ID, third)

        events = journal.read_events(self.root, TASK_ID)
        self.assertEqual(len(events), 3)
        # 顺序与文件一致；除 ts 外内容逐字段一致
        for written, expected in zip(events, (first, second, third)):
            for key, value in expected.items():
                self.assertEqual(written[key], value)
        for item in events:
            self.assertRegex(item["ts"], TS_AUTO_RE)

    def test_bad_line_tolerated_by_default(self):
        self.write_raw(
            '{"ts":"2026-08-28T00:00:00.000+00:00","event":"task_started"}\n'
            '{broken-json\n')
        events = journal.read_events(self.root, TASK_ID)
        self.assertEqual([e["event"] for e in events], ["task_started"])

    def test_truncated_tail_line_tolerated(self):
        # 写入中断常见的截断尾行：最后一行没有换行且 JSON 不完整
        self.write_raw(
            '{"ts":"2026-08-28T00:00:00.000+00:00","event":"task_finished"}\n'
            '{"ts":"2026-08-28T00:00:01.000+0')
        events = journal.read_events(self.root, TASK_ID)
        self.assertEqual([e["event"] for e in events], ["task_finished"])

    def test_bad_line_non_dict_tolerated_by_default(self):
        # 合法 JSON 但非 dict 的行同样按坏行处理
        self.write_raw(
            '{"ts":"2026-08-28T00:00:00.000+00:00","event":"task_finished"}\n'
            '[1, 2, 3]\n'
            '"just-a-string"\n')
        events = journal.read_events(self.root, TASK_ID)
        self.assertEqual([e["event"] for e in events], ["task_finished"])

    def test_strict_raises_with_line_number(self):
        # 坏行在第 2 行
        self.write_raw(
            '{"ts":"2026-08-28T00:00:00.000+00:00","event":"a"}\n'
            '{broken-json\n'
            '{"ts":"2026-08-28T00:00:02.000+00:00","event":"c"}\n')
        with self.assertRaises(journal.JournalError) as cm:
            journal.read_events(self.root, TASK_ID, strict=True)
        match = re.search(r"line (\d+) is not", str(cm.exception))
        self.assertIsNotNone(match, str(cm.exception))
        self.assertEqual(int(match.group(1)), 2)

        # 坏行在第 1 行（1 起始行号）
        self.write_raw("not-json-at-all\n", task_id="task-strict-1")
        with self.assertRaises(journal.JournalError) as cm:
            journal.read_events(self.root, "task-strict-1", strict=True)
        match = re.search(r"line (\d+) is not", str(cm.exception))
        self.assertIsNotNone(match, str(cm.exception))
        self.assertEqual(int(match.group(1)), 1)

    def test_blank_lines_skipped(self):
        self.write_raw(
            "\n"
            '{"ts":"2026-08-28T00:00:00.000+00:00","event":"task_started"}\n'
            "   \n"
            '{"ts":"2026-08-28T00:00:01.000+00:00","event":"task_finished"}\n'
            "\n")
        events = journal.read_events(self.root, TASK_ID)
        self.assertEqual([e["event"] for e in events],
                         ["task_started", "task_finished"])

    def test_roundtrip_values_with_line_separator_chars(self):
        # U+2028 / U+0085 经 ensure_ascii=False 原样写入（合法 JSON 单行
        # 内容），按行读取不得在这些字符处断行导致事件被拆丢
        first = {"event": "validation_recorded",
                 "note": "含 U+2028 行分隔符：\u2028之后仍是同一行"}
        second = {"event": "review_recorded",
                  "note": "含 U+0085 NEL：\u0085之后仍是同一行"}
        journal.append_event(self.root, TASK_ID, first)
        journal.append_event(self.root, TASK_ID, second)
        events = journal.read_events(self.root, TASK_ID)
        self.assertEqual([e["event"] for e in events],
                         ["validation_recorded", "review_recorded"])
        self.assertEqual(events[0]["note"], first["note"])
        self.assertEqual(events[1]["note"], second["note"])

    def test_torn_trailing_utf8_bytes_tolerated(self):
        # 尾部撕裂的多字节 UTF-8 字符（写入中断部分落盘）：解码按替换符
        # 容错，不得抛 UnicodeDecodeError 让整个日志不可读；撕裂行按坏行
        # 逻辑处理（默认跳过 / strict 报错）
        journal.append_event(self.root, TASK_ID,
                             {"event": "task_finished", "note": "中文完成"})
        with journal.journal_path(self.root, TASK_ID).open("ab") as fh:
            # 二进制追加："中文" 的 UTF-8 编码去掉最后一字节，制造撕裂尾行
            fh.write("中文".encode("utf-8")[:-1])
        events = journal.read_events(self.root, TASK_ID)
        self.assertEqual([e["event"] for e in events], ["task_finished"])
        self.assertEqual(events[0]["note"], "中文完成")
        # strict=True：撕裂字符所在行解析失败，按坏行报 JournalError
        with self.assertRaises(journal.JournalError):
            journal.read_events(self.root, TASK_ID, strict=True)


class TestAppendEventTaskIdGuard(JournalTestCase):
    """append_event 的 task_id 词汇（M8）：非法 id 在任何 I/O 之前
    JournalError；盘面零创建；合法 id 与读者不受影响。"""

    def test_bad_task_ids_rejected_before_io_nothing_created(self):
        tasks_root = Path(self.root) / ".glm-conductor" / "tasks"
        for bad in ("../x", "a/b", "a\\b", "..", "", "a b", "a\n", "-x", None, 7):
            with self.subTest(task_id=bad):
                with self.assertRaises(journal.JournalError) as cm:
                    journal.append_event(self.root, bad,
                                         {"event": "task_started"})
                self.assertIn("must start with a letter or digit",
                              str(cm.exception))
        # 零创建：tasks 根目录没有为任何坏 id 建过目录，也没有任何
        # 测试未自建的文件
        self.assertFalse(tasks_root.exists())
        self.assertEqual(
            [str(p.relative_to(self.root))
             for p in Path(self.root).rglob("*")], [])

    def test_bad_task_ids_rejected_even_with_invalid_event(self):
        # task_id 检查在事件检查之后：事件非法时先报事件错（口径不变）
        with self.assertRaises(journal.JournalError) as cm:
            journal.append_event(self.root, "a/b", {"event": "route_x"})
        self.assertIn("allowed task events", str(cm.exception))

    def test_good_task_id_still_appends(self):
        written = journal.append_event(
            self.root, "task-test-7f3a2c", {"event": "task_started"})
        self.assertEqual(written["event"], "task_started")
        self.assertTrue(
            journal.journal_path(self.root, "task-test-7f3a2c").is_file())

    def test_readers_accept_any_string(self):
        # 读者保持宽容：journal_path / read_events / tail_events 不校验
        for task_id in ("../x", "a/b", "", "a b"):
            with self.subTest(task_id=task_id):
                path = journal.journal_path(self.root, task_id)
                self.assertIsInstance(path, Path)
                self.assertEqual(journal.read_events(self.root, task_id), [])
                self.assertEqual(journal.tail_events(self.root, task_id), [])


class TestTailEvents(JournalTestCase):

    def setUp(self):
        super().setUp()
        # 5 条事件，其中 3 条 validation_recorded 交错分布
        self.recorded_ts = []
        for i, event in enumerate(["validation_recorded", "review_recorded",
                                   "validation_recorded", "review_recorded",
                                   "validation_recorded"]):
            ts = "2026-08-28T00:00:0%d.000+00:00" % i
            if event == "validation_recorded":
                self.recorded_ts.append(ts)
            journal.append_event(
                self.root, TASK_ID, {"event": event, "seq": i}, ts=ts)

    def test_tail_n_subsets_in_file_order(self):
        tail = journal.tail_events(self.root, TASK_ID, 3)
        self.assertEqual([e["seq"] for e in tail], [2, 3, 4])
        # 超过总数时返回全部，不反转
        tail = journal.tail_events(self.root, TASK_ID, 99)
        self.assertEqual([e["seq"] for e in tail], [0, 1, 2, 3, 4])

    def test_tail_event_filter(self):
        tail = journal.tail_events(self.root, TASK_ID,
                                   event="validation_recorded")
        self.assertEqual(len(tail), 3)
        self.assertEqual([e["event"] for e in tail],
                         ["validation_recorded", "validation_recorded",
                          "validation_recorded"])
        # 过滤后再取尾部：最近 2 条 validation_recorded
        tail = journal.tail_events(self.root, TASK_ID, 2,
                            event="validation_recorded")
        self.assertEqual([e["ts"] for e in tail],
                         self.recorded_ts[1:])

    def test_tail_default_n_is_20(self):
        for i in range(25):
            journal.append_event(
                self.root, "task-tail-20",
                {"event": "review_recorded", "seq": i})
        tail = journal.tail_events(self.root, "task-tail-20")
        self.assertEqual(len(tail), 20)
        self.assertEqual([e["seq"] for e in tail], list(range(5, 25)))

    def test_tail_n_zero_and_negative(self):
        self.assertEqual(journal.tail_events(self.root, TASK_ID, 0), [])
        self.assertEqual(journal.tail_events(self.root, TASK_ID, -1), [])

    def test_tail_missing_file(self):
        self.assertEqual(journal.tail_events(self.root, "task-absent-000"), [])


if __name__ == "__main__":
    unittest.main()
