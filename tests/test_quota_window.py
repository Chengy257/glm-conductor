#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""runtime.quota.resolver.resolve_window 单元测试。

被测对象是包外唯一公共入口 resolve_window(repo_root, *, now=None)：
恒返回恰五键 {"status", "remaining_percent", "reset_at", "source",
"family"}，绝不抛异常。全部离线（零网络）：凭证经
resolver.resolve_credential 注入（或注入 (None, None) 模拟无凭证），
provider 经 resolver._build_providers 注入 fake（缓存与账本一律落在
tempdir）。

覆盖：
  - 四级层级各一条：fresh cache / provider / stale cache / UNKNOWN；
  - 缓存绑定凭证身份：异身份（指纹不一致）缓存绝不复用（fresh 不
    放行、stale 不回退），legacy 无指纹缓存保守等同异身份；
  - 无凭证 → UNKNOWN 且 reset_at 为 None；
  - 网络异常不外泄消息（只取 kind 分类，绝不透传异常文本）；
  - 缓存损坏 JSON 视同无缓存；
  - 凭据来源路由（M12）：zcode-provider 凭据只发给 bigmodel（zai
    fake 的 fetch 零调用，family=bigmodel）；env 凭据保持 zai →
    bigmodel 探测序；zcode-provider 凭据 + 探测名单全被过滤 →
    stale 缓存 / UNKNOWN，绝不 fetch 被排除的 provider；
  - 时钟回拨容差（M13）：来自未来的缓存 30 秒 → cache_fresh；
    120 秒 → 重新抓取（provider 可用）或 stale 回退（provider 失败）；
  - family：provider 层取探测名，cache 层取缓存 provider 键，无数据
    → None；未知 provider 键 → None；
  - now 注入贯通：reset_at 的「未来」判定随注入 now 走；
  - cached_reset_at：只读缓存文件的离线 reset_at 提示面（有效缓存 +
    dict snapshot → 快照的最早未来 reset；无缓存 / 损坏 / snapshot 非
    dict → None；凭证解析零调用——离线承诺）；
  - 机械断言：runtime/quota 包外的生产代码对 quota 的引用只有两个
    包外公共入口 resolve_window 与 cached_reset_at。

运行：
    cd <repo_root> && PYTHONUTF8=1 python3 -m unittest tests.test_quota_window -v
"""

import json
import os
import re
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "plugins" / "glm-conductor"))
from runtime.quota import resolver  # noqa: E402

PLUGIN_ROOT = Path(__file__).resolve().parents[1] / "plugins" / "glm-conductor"

NOW = datetime(2026, 9, 1, 10, 0, 0, tzinfo=timezone.utc)
NOW_MS_ISO = "2026-09-01T10:00:00.000Z"
OLD_MS_ISO = "2026-09-01T09:53:20.000Z"  # NOW - 400s（超出 300 秒新鲜期）

GOOD_SNAPSHOT = {
    "provider": "zai", "plan_generation": "v3", "plan_level": None,
    "fetched_at": "2026-09-01T09:59:59Z", "status": None,
    "windows": [{"kind": "five_hour", "used_percent": 50.0,
                 "remaining_percent": 50.0,
                 "reset_at": "2026-09-01T15:00:00Z"}],
}


class WindowCase(unittest.TestCase):
    """tempdir 夹具 + 统一的凭证 / provider 注入助手。"""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = self._tmp.name

    def write_cache(self, status, fetched_at=OLD_MS_ISO, snapshot=None,
                    identity=None, drop_identity=False):
        """真实缓存路径植入缓存（默认带当前身份指纹的同身份缓存）。"""
        payload = {
            "provider": "zai",
            "fetched_at": fetched_at,
            "snapshot": (GOOD_SNAPSHOT if snapshot is None else snapshot),
            "status": status,
        }
        if not drop_identity:
            payload["provider_identity_hash"] = resolver._provider_identity_hash(
                identity if identity is not None else "test-key-value")
        os.makedirs(os.path.dirname(resolver._cache_path(self.root)),
                    exist_ok=True)
        Path(resolver._cache_path(self.root)).write_bytes(
            json.dumps(payload, ensure_ascii=False, indent=2,
                       sort_keys=True).encode("utf-8"))
        return payload

    def read_cache(self):
        with open(resolver._cache_path(self.root), "r",
                  encoding="utf-8") as handle:
            return json.load(handle)

    def patch_credential(self, key="test-key-value"):
        """凭证解析注入：(None, None) 模拟无凭证。"""
        if key is None:
            return mock.patch.object(resolver, "resolve_credential",
                                     return_value=(None, None))
        return mock.patch.object(resolver, "resolve_credential",
                                 return_value=("env", key))

    def resolve(self, **kwargs):
        kwargs.setdefault("now", NOW)
        return resolver.resolve_window(self.root, **kwargs)


class FakeProvider(object):
    """fake quota provider：behavior 为 snapshot dict 或异常实例；
    fetch 调用记入 calls（零网络 / 一轮探测断言用）。"""

    def __init__(self, behavior):
        self.behavior = behavior
        self.calls = []

    def fetch(self, force=False):
        self.calls.append(force)
        if isinstance(self.behavior, Exception):
            raise self.behavior
        return dict(self.behavior)


def fake_factory(providers):
    """构造 _build_providers 替身：固定返回 [(name, FakeProvider)]，
    并记录 api_key 入参（凭证透传断言用）。"""
    recorded = []

    def _factory(api_key):
        recorded.append(api_key)
        return list(providers)

    _factory.recorded = recorded
    return _factory


class HierarchyTest(WindowCase):
    """四级层级各一条（层级与 family 的输出面）。"""

    def test_level1_fresh_cache_no_network(self):
        self.write_cache("PRESSURE", fetched_at=NOW_MS_ISO)
        factory = fake_factory([("zai", FakeProvider(GOOD_SNAPSHOT))])
        with self.patch_credential(), \
                mock.patch.object(resolver, "_build_providers", factory):
            result = self.resolve()
        self.assertEqual(result, {
            "status": "PRESSURE",
            "remaining_percent": 50.0,
            "reset_at": "2026-09-01T15:00:00Z",
            "source": "cache_fresh",
            "family": "zai",
        })
        self.assertEqual(factory.recorded, [])  # 零网络：工厂未被调用

    def test_level1_fresh_cache_unknown_provider_key_gives_family_none(self):
        self.write_cache("PRESSURE", fetched_at=NOW_MS_ISO)
        # 缓存 provider 键不在家族词汇内 → family=None，其余照常
        with open(resolver._cache_path(self.root), "r",
                  encoding="utf-8") as handle:
            payload = json.load(handle)
        payload["provider"] = "mystery"
        with open(resolver._cache_path(self.root), "w",
                  encoding="utf-8") as handle:
            json.dump(payload, handle)
        with self.patch_credential():
            result = self.resolve()
        self.assertEqual(result["source"], "cache_fresh")
        self.assertIsNone(result["family"])


    def test_level2_provider_fetch_success(self):
        self.write_cache("PRESSURE", fetched_at=OLD_MS_ISO)  # 过期缓存
        provider = FakeProvider(GOOD_SNAPSHOT)
        factory = fake_factory([("zai", provider)])
        with self.patch_credential(), \
                mock.patch.object(resolver, "_build_providers", factory):
            result = self.resolve()
        self.assertEqual(result, {
            "status": "AVAILABLE",  # evaluate 的产出
            "remaining_percent": 50.0,
            "reset_at": "2026-09-01T15:00:00Z",
            "source": "provider",
            "family": "zai",
        })
        self.assertEqual(provider.calls, [True])  # 一轮探测
        self.assertEqual(factory.recorded, ["test-key-value"])  # 凭证透传
        cache = self.read_cache()
        self.assertEqual(sorted(cache),
                         ["fetched_at", "provider",
                          "provider_identity_hash", "snapshot",
                          "status"])  # 缓存形状冻结（五键）
        self.assertEqual(cache["status"], "AVAILABLE")
        self.assertEqual(cache["fetched_at"], NOW_MS_ISO)
        self.assertEqual(
            cache["provider_identity_hash"],
            resolver._provider_identity_hash("test-key-value"))

    def test_level2_probe_order_zai_then_bigmodel(self):
        # 探测按 _PROVIDER_ORDER 装配序：第一个 provider 成功即用
        with mock.patch.object(resolver, "resolve_credential",
                               return_value=("env", "k1")):
            built = resolver._build_providers("k1")
        self.assertEqual([name for name, _cls in built],
                         [name for name, _cls in resolver._PROVIDER_ORDER])
        self.assertEqual([name for name, _cls in resolver._PROVIDER_ORDER],
                         ["zai", "bigmodel"])

    def test_level3_stale_cache_fallback(self):
        self.write_cache("PRESSURE", fetched_at=OLD_MS_ISO)
        factory = fake_factory([("zai", FakeProvider(GOOD_SNAPSHOT))])
        with self.patch_credential(), \
                mock.patch.object(resolver, "_build_providers", factory), \
                mock.patch.object(
                    resolver, "evaluate",
                    side_effect=RuntimeError("boom")):
            result = self.resolve()
        self.assertEqual(result["status"], "PRESSURE")  # 缓存值
        self.assertEqual(result["source"], "cache_stale")
        self.assertEqual(factory.recorded, ["test-key-value"])  # 发起了抓取
        self.assertEqual(self.read_cache()["status"], "PRESSURE")  # 缓存未覆写

    def test_level4_unknown_without_cache_or_provider(self):
        factory = fake_factory([("zai", FakeProvider(GOOD_SNAPSHOT))])
        with self.patch_credential(key=None), \
                mock.patch.object(resolver, "_build_providers", factory):
            result = self.resolve()
        self.assertEqual(result, {
            "status": "UNKNOWN",
            "remaining_percent": None,
            "reset_at": None,
            "source": "none",
            "family": None,
        })
        self.assertEqual(factory.recorded, [])  # 无凭证不构造 provider
        self.assertFalse(os.path.exists(resolver._cache_path(self.root)))


class IdentityBindingTest(WindowCase):
    """缓存绑定凭证身份：指纹不一致（含 legacy 无指纹）绝不复用缓存。"""

    def test_identity_switch_never_reuses_other_account_cache(self):
        # A 账号抓取落缓存 → 切 B：A 的缓存既不当新鲜快照也不当 stale
        # 回退——B 的 provider 抓取被真实发起，结果直出 provider 层
        self.write_cache("PRESSURE", fetched_at=NOW_MS_ISO,
                         identity="sk-acct-A")
        factory = fake_factory([("zai", FakeProvider(GOOD_SNAPSHOT))])
        with self.patch_credential(key="sk-acct-B"), \
                mock.patch.object(resolver, "_build_providers", factory):
            result = self.resolve()
        self.assertEqual(factory.recorded, ["sk-acct-B"])  # 抓取被发起
        self.assertEqual(result["source"], "provider")  # 非 cache_fresh
        self.assertEqual(self.read_cache()["provider_identity_hash"],
                         resolver._provider_identity_hash("sk-acct-B"))

    def test_legacy_cache_without_hash_not_fresh_nor_stale_fallback(self):
        # legacy 无指纹缓存保守等同异身份：fetch 被发起；失败不回退
        # → UNKNOWN；成功则覆写为新身份的缓存
        self.write_cache("PRESSURE", fetched_at=NOW_MS_ISO,
                         drop_identity=True)
        factory = fake_factory([("zai", FakeProvider(GOOD_SNAPSHOT))])
        with self.patch_credential(key="sk-acct-A"), \
                mock.patch.object(resolver, "_build_providers", factory):
            result = self.resolve()
        self.assertEqual(factory.recorded, ["sk-acct-A"])
        self.assertEqual(result["source"], "provider")
        self.assertEqual(self.read_cache()["provider_identity_hash"],
                         resolver._provider_identity_hash("sk-acct-A"))

    def test_same_identity_uses_fresh_cache_fast_path(self):
        # 同身份新鲜缓存快路径：零网络（工厂零调用）+ cache_fresh
        self.write_cache("PRESSURE", fetched_at=NOW_MS_ISO,
                         identity="test-key-value")
        factory = fake_factory([("zai", FakeProvider(GOOD_SNAPSHOT))])
        with self.patch_credential(), \
                mock.patch.object(resolver, "_build_providers", factory):
            result = self.resolve()
        self.assertEqual(factory.recorded, [])
        self.assertEqual(result["source"], "cache_fresh")
        self.assertEqual(result["status"], "PRESSURE")

    def test_identity_switch_fetch_failure_never_falls_back_foreign(self):
        # 异身份缓存绝不充当权威 stale 回退：fetch 失败直落 UNKNOWN
        self.write_cache("PRESSURE", fetched_at=NOW_MS_ISO,
                         identity="sk-acct-A")
        factory = fake_factory([("zai", FakeProvider(
            Exception("secret detail /path?q=1")))])
        with self.patch_credential(key="sk-acct-B"), \
                mock.patch.object(resolver, "_build_providers", factory):
            result = self.resolve()
        self.assertEqual(result["status"], "UNKNOWN")
        self.assertEqual(result["source"], "none")
        self.assertIsNone(result["remaining_percent"])
        self.assertIsNone(result["reset_at"])
        self.assertIsNone(result["family"])


class CredentialRoutingTest(WindowCase):
    """凭据来源路由（M12）：zcode-provider 凭据只发给 bigmodel。

    探测名单过滤只读 PROVIDER_NAMES_BY_CREDENTIAL_SOURCE；env / None
    来源不过滤。过滤后无可用探测时降级链原样（stale 缓存 → UNKNOWN），
    绝不换用被排除的 provider。
    """

    def _patch_source(self, source, key="k1"):
        return mock.patch.object(resolver, "resolve_credential",
                                 return_value=(source, key))

    def test_zcode_provider_credential_goes_to_bigmodel_only(self):
        # zcode-provider 凭据：zai fake 的 fetch 绝不被调用，
        # bigmodel 探测成功 → family=bigmodel
        zai = FakeProvider(GOOD_SNAPSHOT)
        bigmodel = FakeProvider(GOOD_SNAPSHOT)
        factory = fake_factory([("zai", zai), ("bigmodel", bigmodel)])
        with self._patch_source("zcode-provider"), \
                mock.patch.object(resolver, "_build_providers", factory):
            result = self.resolve()
        self.assertEqual(result["source"], "provider")
        self.assertEqual(result["family"], "bigmodel")
        self.assertEqual(zai.calls, [])          # 被来源过滤：zai 零探测
        self.assertEqual(bigmodel.calls, [True])

    def test_env_credential_keeps_zai_then_bigmodel_order(self):
        # env 凭据不过滤：zai 先试、成功即用（与今天完全一致）
        zai = FakeProvider(GOOD_SNAPSHOT)
        bigmodel = FakeProvider(GOOD_SNAPSHOT)
        factory = fake_factory([("zai", zai), ("bigmodel", bigmodel)])
        with self._patch_source("env"), \
                mock.patch.object(resolver, "_build_providers", factory):
            result = self.resolve()
        self.assertEqual(result["source"], "provider")
        self.assertEqual(result["family"], "zai")
        self.assertEqual(zai.calls, [True])
        self.assertEqual(bigmodel.calls, [])  # zai 成功即用：bigmodel 零探测

    def test_zcode_provider_credential_without_allowed_provider_degrades(self):
        # zcode-provider 凭据 + 只装 zai fake：探测名单全被过滤：
        # 过期缓存（同身份）→ cache_stale；无缓存 → UNKNOWN；全程零 fetch
        self.write_cache("PRESSURE", fetched_at=OLD_MS_ISO, identity="k1")
        zai = FakeProvider(GOOD_SNAPSHOT)
        factory = fake_factory([("zai", zai)])
        with self._patch_source("zcode-provider"), \
                mock.patch.object(resolver, "_build_providers", factory):
            result = self.resolve()
        self.assertEqual(result["source"], "cache_stale")
        self.assertEqual(result["status"], "PRESSURE")
        self.assertEqual(result["family"], "zai")  # family 取缓存 provider 键
        self.assertEqual(zai.calls, [])  # 被排除的 provider 绝不 fetch
        self.assertEqual(factory.recorded, ["k1"])  # 构造发生（构造零网络）

        # 无缓存：直落 UNKNOWN（绝不换用被排除的 provider）
        os.remove(resolver._cache_path(self.root))
        with self._patch_source("zcode-provider"), \
                mock.patch.object(resolver, "_build_providers", factory):
            result = self.resolve()
        self.assertEqual(result["status"], "UNKNOWN")
        self.assertEqual(result["source"], "none")
        self.assertEqual(zai.calls, [])


class FreshCacheSkewTest(WindowCase):
    """时钟回拨容差（M13）：来自未来的缓存的负年龄容差。

    缓存 fetched_at 在未来 CLOCK_SKEW_TOLERANCE_SECONDS（60 秒）内仍
    视为新鲜（cache_fresh，零网络）；更远的未来视为过期——provider
    可用则重新抓取（provider），失败则原样回退 stale 缓存（cache_stale）。
    """

    @staticmethod
    def _ms_iso(moment):
        """aware datetime → 缓存 fetched_at 同口径的毫秒 ISO 串。"""
        return "%s.%03dZ" % (moment.strftime("%Y-%m-%dT%H:%M:%S"),
                             moment.microsecond // 1000)

    def test_cache_30s_in_future_is_fresh(self):
        # 30 秒未来：负年龄在 60 秒容差内 → cache_fresh，零网络
        self.write_cache("PRESSURE", fetched_at=self._ms_iso(
            NOW + timedelta(seconds=30)))
        factory = fake_factory([("zai", FakeProvider(GOOD_SNAPSHOT))])
        with self.patch_credential(), \
                mock.patch.object(resolver, "_build_providers", factory):
            result = self.resolve()
        self.assertEqual(result["source"], "cache_fresh")
        self.assertEqual(result["status"], "PRESSURE")
        self.assertEqual(factory.recorded, [])  # 零网络：工厂未被调用

    def test_cache_120s_in_future_with_working_provider_refetches(self):
        # 120 秒未来（超出容差）：provider 可用 → 重新抓取
        self.write_cache("PRESSURE", fetched_at=self._ms_iso(
            NOW + timedelta(seconds=120)))
        factory = fake_factory([("zai", FakeProvider(GOOD_SNAPSHOT))])
        with self.patch_credential(), \
                mock.patch.object(resolver, "_build_providers", factory):
            result = self.resolve()
        self.assertEqual(result["source"], "provider")
        self.assertEqual(result["status"], "AVAILABLE")  # GOOD_SNAPSHOT 评估
        self.assertEqual(factory.recorded, ["test-key-value"])

    def test_cache_120s_in_future_with_failing_provider_serves_stale(self):
        # 120 秒未来（超出容差）：provider 失败 → 原样 stale 回退
        self.write_cache("PRESSURE", fetched_at=self._ms_iso(
            NOW + timedelta(seconds=120)))
        factory = fake_factory([("zai", FakeProvider(Exception("boom")))])
        with self.patch_credential(), \
                mock.patch.object(resolver, "_build_providers", factory):
            result = self.resolve()
        self.assertEqual(result["source"], "cache_stale")
        self.assertEqual(result["status"], "PRESSURE")  # 缓存值


class DegradationTest(WindowCase):
    """降级面：无凭证 / 网络异常不外泄 / 缓存损坏 / now 注入贯通。"""

    def test_no_credential_unknown_reset_at_none(self):
        # 无凭证 → UNKNOWN 且 reset_at 为 None
        with self.patch_credential(key=None):
            result = self.resolve()
        self.assertEqual(result["status"], "UNKNOWN")
        self.assertIsNone(result["reset_at"])
        self.assertIsNone(result["family"])

    def test_network_error_message_never_leaks(self):
        # 契约外异常文本绝不外泄（resolve_window 恒不抛、不携带异常文本）
        factory = fake_factory([("zai", FakeProvider(
            Exception("secret detail /path?q=1")))])
        with self.patch_credential(), \
                mock.patch.object(resolver, "_build_providers", factory):
            result = self.resolve()
        blob = json.dumps(result, ensure_ascii=False)
        self.assertNotIn("secret detail", blob)
        self.assertNotIn("/path?q=1", blob)
        self.assertNotIn("Exception", blob)
        self.assertEqual(result["source"], "none")

    def test_corrupt_cache_treated_as_missing(self):
        os.makedirs(os.path.dirname(resolver._cache_path(self.root)),
                    exist_ok=True)
        Path(resolver._cache_path(self.root)).write_bytes(b"{broken json")
        with self.patch_credential(key=None):
            result = self.resolve()
        self.assertEqual(result["status"], "UNKNOWN")
        self.assertEqual(result["source"], "none")

    def test_injected_now_gates_future_reset_selection(self):
        # now 注入贯通：reset_at 已早于注入 now → 排除出候选（None）；
        # 未来 reset → 原样返回
        snapshot = {
            "provider": "zai", "fetched_at": OLD_MS_ISO,
            "status": None,
            "windows": [{"kind": "five_hour", "used_percent": 50.0,
                         "remaining_percent": 50.0,
                         "reset_at": "2026-09-01T09:00:00Z"}],
        }
        self.write_cache("AVAILABLE", fetched_at=NOW_MS_ISO,
                         snapshot=snapshot)
        with self.patch_credential():
            result = self.resolve()
        self.assertEqual(result["status"], "AVAILABLE")
        self.assertIsNone(result["reset_at"])  # 已过期：绝不虚构
        snapshot_future = dict(snapshot, windows=[dict(
            snapshot["windows"][0], reset_at="2026-09-01T15:00:00Z")])
        self.write_cache("AVAILABLE", fetched_at=NOW_MS_ISO,
                         snapshot=snapshot_future)
        with self.patch_credential():
            result = self.resolve()
        self.assertEqual(result["reset_at"], "2026-09-01T15:00:00Z")


class CachedResetAtTests(WindowCase):
    """cached_reset_at：只读缓存文件的离线 reset_at 提示面。"""

    def test_future_reset_from_fixture_cache(self):
        # 夹具缓存（同身份新鲜缓存）→ 快照里 five_hour 窗口的
        # reset_at 原样给出；凭证解析从未被调用（离线承诺）
        self.write_cache("PRESSURE", fetched_at=NOW_MS_ISO)
        with mock.patch.object(
                resolver, "resolve_credential",
                side_effect=AssertionError("must stay offline")) as cred:
            self.assertEqual(
                resolver.cached_reset_at(self.root, now=NOW),
                "2026-09-01T15:00:00Z")
        cred.assert_not_called()

    def test_past_reset_gives_none(self):
        # 快照的 reset 已早于注入 now → earliest_future_reset_at 给 None
        snapshot = dict(GOOD_SNAPSHOT, windows=[dict(
            GOOD_SNAPSHOT["windows"][0], reset_at="2026-09-01T09:00:00Z")])
        self.write_cache("PRESSURE", fetched_at=NOW_MS_ISO,
                         snapshot=snapshot)
        self.assertIsNone(resolver.cached_reset_at(self.root, now=NOW))

    def test_no_cache_gives_none(self):
        self.assertIsNone(resolver.cached_reset_at(self.root, now=NOW))

    def test_corrupt_cache_gives_none(self):
        os.makedirs(os.path.dirname(resolver._cache_path(self.root)),
                    exist_ok=True)
        Path(resolver._cache_path(self.root)).write_bytes(b"{broken json")
        self.assertIsNone(resolver.cached_reset_at(self.root, now=NOW))

    def test_snapshot_not_dict_gives_none(self):
        # snapshot 非 dict（如 list）→ None（绝不把非法快照喂给 parser）
        payload = {
            "provider": "zai", "fetched_at": NOW_MS_ISO,
            "snapshot": [1, 2], "status": "PRESSURE",
        }
        os.makedirs(os.path.dirname(resolver._cache_path(self.root)),
                    exist_ok=True)
        Path(resolver._cache_path(self.root)).write_text(
            json.dumps(payload), encoding="utf-8")
        self.assertIsNone(resolver.cached_reset_at(self.root, now=NOW))

    def test_now_passthrough_iso_string(self):
        # now 透传：ISO 串与 datetime 等价（ISO 串按 UTC 解析）
        self.write_cache("PRESSURE", fetched_at=NOW_MS_ISO)
        self.assertEqual(
            resolver.cached_reset_at(
                self.root, now="2026-09-01T10:00:00.000Z"),
            "2026-09-01T15:00:00Z")

    def test_zero_secret_material_in_output(self):
        # 凭证安全：离线面绝不解析凭证，输出串是 provider 观测原样
        self.write_cache("PRESSURE", fetched_at=NOW_MS_ISO)
        self.assertEqual(resolver.cached_reset_at(self.root, now=NOW),
                         "2026-09-01T15:00:00Z")


class FamilyAndMechanicalTest(WindowCase):
    """family 键输出面 + 包外生产代码只经两个公共入口引用 quota。"""

    def test_result_has_exactly_five_keys(self):
        with self.patch_credential(key=None):
            result = self.resolve()
        self.assertEqual(sorted(result),
                         ["family", "remaining_percent", "reset_at",
                          "source", "status"])

    def test_zero_secret_in_result_and_cache_file(self):
        # 凭证安全：返回 dict 与缓存文件序列化后绝不含凭证材料
        provider = FakeProvider(GOOD_SNAPSHOT)
        factory = fake_factory([("zai", provider)])
        with self.patch_credential(key="SECRET-CREDENTIAL-MATERIAL"), \
                mock.patch.object(resolver, "_build_providers", factory):
            result = self.resolve()
        result_blob = json.dumps(result, ensure_ascii=False)
        with open(resolver._cache_path(self.root), "r",
                  encoding="utf-8") as handle:
            cache_blob = handle.read()
        for blob in (result_blob, cache_blob):
            self.assertNotIn("SECRET-CREDENTIAL-MATERIAL", blob)
            self.assertNotIn("key", blob.lower())
            self.assertNotIn("token", blob.lower())
        self.assertEqual(factory.recorded,
                         ["SECRET-CREDENTIAL-MATERIAL"])  # 凭证仅透传工厂

    def test_production_code_outside_quota_package_only_uses_resolve_window(self):
        # 机械断言：runtime/quota 包外的生产代码（plugins 树，含 hooks）
        # 对 quota 的引用只有 resolver.resolve_window
        quota_dir = PLUGIN_ROOT / "runtime" / "quota"
        offenders = []
        for path in sorted(PLUGIN_ROOT.rglob("*.py")):
            if quota_dir in path.parents or "__pycache__" in path.parts:
                continue
            text = path.read_text(encoding="utf-8")
            # import 级：只允许 from runtime.quota import resolver
            for match in re.finditer(
                    r"^\s*(?:from\s+([\w.]+)\s+import\s+([^#\n]+)"
                    r"|import\s+([\w.]+(?:\s+as\s+\w+)?))",
                    text, re.MULTILINE):
                module = match.group(1) or match.group(3)
                if not module or "quota" not in module:
                    continue
                if module != "runtime.quota":
                    offenders.append("%s: import of %s" % (path, module))
                    continue
                names = [n.strip() for n in (match.group(2) or "").split(",")]
                if names != ["resolver"]:
                    offenders.append(
                        "%s: from runtime.quota import %s" % (path, names))
            # 使用级：quota resolver 名字的属性访问只能是两个包外公共
            # 入口——观测面 resolve_window 与离线提示面 cached_reset_at
            # （continuity-core 规格新增的离线 reset_at 读取面；也仅
            # 仅这两个，其余属性访问一律点名）
            if re.search(r"^\s*from\s+runtime\.quota\s+import\s+resolver\s*$",
                         text, re.MULTILINE):
                allowed = ("resolve_window", "cached_reset_at")
                for attr in re.finditer(r"\bresolver\.(\w+)\s*[(.=]",
                                        text):
                    if attr.group(1) not in allowed:
                        offenders.append(
                            "%s: resolver.%s" % (path, attr.group(1)))
        self.assertEqual(offenders, [])
