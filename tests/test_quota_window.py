#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""runtime.quota.resolver.resolve_window 单元测试（v3 P1-A）。

运行：
    cd <repo_root> && PYTHONUTF8=1 python3 -m unittest tests.test_quota_window -v

全部离线（零网络）：unittest.mock.patch 替换
resolver.resolve_quota_detail 注入固定 detail dict / 异常，绝不触
真实 provider / 缓存 / 网络。
"""

import sys
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "plugins" / "glm-conductor"))
from runtime.quota import resolver

NOW = datetime(2026, 9, 1, 10, 0, 0, tzinfo=timezone.utc)
# §27 形状快照（five_hour 窗余量 50%）；reset 为注入 now 之后的真实
# 日期（v3 P1-E 起 resolve_window 把 now 透传给
# earliest_future_reset_at，「未来」判定随注入 now 走，不再依赖
# 远期日期）。
SNAPSHOT = {
    "provider": "fake", "plan_generation": "v3", "plan_level": None,
    "fetched_at": "2026-09-01T09:59:59Z", "status": None,
    "windows": [{"kind": "five_hour", "used_percent": 50.0,
                 "remaining_percent": 50.0,
                 "reset_at": "2026-09-01T15:00:00Z"}],
}


def _detail(**overrides):
    """构造 resolve_quota_detail 形状的固定 detail dict。"""
    detail = {
        "status": "AVAILABLE",
        "source": "provider",
        "snapshot": SNAPSHOT,
        "fetched_at": "2026-09-01T09:59:59Z",
    }
    detail.update(overrides)
    return detail


class ResolveWindowTests(unittest.TestCase):
    """resolve_window 三类注入（正常 / snapshot None / 异常）。"""

    def test_normal_five_hour_snapshot(self):
        detail = _detail()
        with mock.patch.object(resolver, "resolve_quota_detail",
                               return_value=detail) as fake:
            result = resolver.resolve_window("/repo", now=NOW)
            fake.assert_called_once_with("/repo", now=NOW)
        self.assertEqual(result, {
            "status": "AVAILABLE",
            "remaining_percent": 50.0,
            "reset_at": "2026-09-01T15:00:00Z",
            "source": "provider",
        })

    def test_snapshot_none_degrades_two_fields(self):
        with mock.patch.object(resolver, "resolve_quota_detail",
                               return_value=_detail(snapshot=None,
                                                    status="UNKNOWN",
                                                    source="none")):
            result = resolver.resolve_window("/repo")
        self.assertEqual(result, {
            "status": "UNKNOWN",
            "remaining_percent": None,
            "reset_at": None,
            "source": "none",
        })

    def test_snapshot_non_dict_degrades_two_fields(self):
        snapshot = ["not", "a", "dict"]
        with mock.patch.object(resolver, "resolve_quota_detail",
                               return_value=_detail(snapshot=snapshot)):
            result = resolver.resolve_window("/repo")
        self.assertEqual(result, {
            "status": "AVAILABLE",
            "remaining_percent": None,
            "reset_at": None,
            "source": "provider",
        })

    def test_no_five_hour_window_gives_none_remaining(self):
        snapshot = {
            "provider": "fake", "plan_generation": "v3",
            "plan_level": None, "fetched_at": "2026-09-01T09:59:59Z",
            "status": None,
            "windows": [{"kind": "weekly", "used_percent": 10.0,
                         "remaining_percent": 90.0,
                         "reset_at": "2026-09-07T00:00:00Z"}],
        }
        with mock.patch.object(resolver, "resolve_quota_detail",
                               return_value=_detail(snapshot=snapshot)):
            result = resolver.resolve_window("/repo", now=NOW)
        self.assertEqual(result["remaining_percent"], None)
        # reset_at 仍取全部已识别窗（含 weekly）的最早未来 reset
        self.assertEqual(result["reset_at"], "2026-09-07T00:00:00Z")
        self.assertEqual(result["status"], "AVAILABLE")

    def test_five_hour_not_first_still_selected(self):
        # 手工构造乱序快照：five_hour 不在首位也按 kind 选中
        snapshot = {
            "provider": "fake", "plan_generation": "v3",
            "plan_level": None, "fetched_at": "2026-09-01T09:59:59Z",
            "status": None,
            "windows": [
                {"kind": "weekly", "used_percent": 10.0,
                 "remaining_percent": 90.0,
                 "reset_at": "2026-09-07T00:00:00Z"},
                {"kind": "five_hour", "used_percent": 75.0,
                 "remaining_percent": 25.0,
                 "reset_at": "2026-09-01T15:00:01Z"}],
        }
        with mock.patch.object(resolver, "resolve_quota_detail",
                               return_value=_detail(snapshot=snapshot)):
            result = resolver.resolve_window("/repo", now=NOW)
        self.assertEqual(result["remaining_percent"], 25.0)
        # 最早未来 reset 取两窗中更早的 five_hour 的
        self.assertEqual(result["reset_at"], "2026-09-01T15:00:01Z")

    def test_reset_already_past_injected_now_gives_none(self):
        # reset_at 已早于注入的 now → 「未来」判定排除它，reset_at 为
        # None（观测其余字段不受影响）
        snapshot = {
            "provider": "fake", "plan_generation": "v3",
            "plan_level": None, "fetched_at": "2026-09-01T09:59:59Z",
            "status": None,
            "windows": [{"kind": "five_hour", "used_percent": 50.0,
                         "remaining_percent": 50.0,
                         "reset_at": "2026-09-01T09:00:00Z"}],
        }
        with mock.patch.object(resolver, "resolve_quota_detail",
                               return_value=_detail(snapshot=snapshot)):
            result = resolver.resolve_window("/repo", now=NOW)
        self.assertEqual(result["status"], "AVAILABLE")
        self.assertEqual(result["reset_at"], None)

    def test_exception_degrades_without_raising(self):
        with mock.patch.object(resolver, "resolve_quota_detail",
                               side_effect=RuntimeError("boom")):
            result = resolver.resolve_window("/repo", now=NOW)
        self.assertEqual(result, {
            "status": "UNKNOWN",
            "remaining_percent": None,
            "reset_at": None,
            "source": None,
        })

    def test_returns_exactly_four_keys(self):
        with mock.patch.object(resolver, "resolve_quota_detail",
                               return_value=_detail()):
            result = resolver.resolve_window("/repo")
        self.assertEqual(sorted(result),
                         ["remaining_percent", "reset_at", "source",
                          "status"])


if __name__ == "__main__":
    unittest.main()
