#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""provider 家族词汇与 resolve_window family 输出面的锚定测试。

覆盖：
  - 家族词汇事实源：resolver._PROVIDER_ORDER 恰为 ("zai", "bigmodel")
    及其装配顺序（family 词汇的单一事实源；credentials 常量已随
    describe_modes / discover_families 一并退役）；
  - 凭据来源路由（M12）：PROVIDER_NAMES_BY_CREDENTIAL_SOURCE 把
    zcode-provider 来源限定到 bigmodel（探测名单过滤的常量锚定）；
  - family 输出面：provider 层取探测名；cache 层取缓存 provider 键
    （fresh / stale 同口径）；无数据 → None；未知缓存 provider 键
    → None；
  - 凭证安全（零秘密）：resolve_window 返回 dict 与缓存文件序列化
    后绝不含 key 材料（凭证指纹是 16-hex 哈希，不含也不可还原凭证）。

【零网络 / 零真实凭证纪律】全部测试只读写 tempdir，不发任何网络
请求，不读取真实 ~/.zcode 配置（environ / resolve_credential 注入
隔离）。

运行：
    cd <repo_root> && PYTHONUTF8=1 python3 -m unittest tests.test_credentials_family -v
"""

import json
import os
import sys
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "plugins" / "glm-conductor"))

from runtime.quota import resolver  # noqa: E402

# 假 key（含 SECRET 标记：零秘密断言复用同一标记）
FAKE_KEY = "sk-test-SECRET"

NOW = datetime(2026, 9, 1, 10, 0, 0, tzinfo=timezone.utc)
NOW_MS_ISO = "2026-09-01T10:00:00.000Z"

SNAPSHOT = {
    "provider": "zai", "plan_generation": "v3", "plan_level": None,
    "fetched_at": "2026-09-01T09:59:59Z", "status": None,
    "windows": [{"kind": "five_hour", "used_percent": 50.0,
                 "remaining_percent": 50.0,
                 "reset_at": "2026-09-01T15:00:00Z"}],
}


class FamilyVocabularyTest(unittest.TestCase):
    """家族词汇事实源：resolver 探测装配 = family 词汇。"""

    def test_provider_order_is_the_family_vocabulary(self):
        self.assertEqual(
            [name for name, _cls in resolver._PROVIDER_ORDER],
            ["zai", "bigmodel"])

    def test_family_vocabulary_constant_matches_probe_order(self):
        self.assertEqual(resolver._KNOWN_FAMILIES,
                         tuple(name for name, _cls in
                               resolver._PROVIDER_ORDER))

    def test_zcode_provider_source_maps_to_bigmodel_only(self):
        # M12 常量锚定：zcode-provider 来源只允许 bigmodel；未收录
        # 来源（env / None）不在映射表内 → 不过滤
        self.assertEqual(resolver.PROVIDER_NAMES_BY_CREDENTIAL_SOURCE,
                         {"zcode-provider": ("bigmodel",)})


class FakeProvider(object):
    """fake provider：behavior 为 snapshot dict 或异常实例。"""

    def __init__(self, behavior):
        self.behavior = behavior
        self.calls = []

    def fetch(self, force=False):
        self.calls.append(force)
        if isinstance(self.behavior, Exception):
            raise self.behavior
        return dict(self.behavior)


class WindowCase(unittest.TestCase):
    """tempdir 夹具：凭证与 provider 注入 + 缓存植入。"""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = self._tmp.name

    def patch_credential(self, key="sk-test-SECRET"):
        return mock.patch.object(resolver, "resolve_credential",
                                 return_value=("env", key))

    def write_cache(self, status, fetched_at=NOW_MS_ISO, snapshot=None,
                    provider="zai"):
        payload = {
            "provider": provider,
            "fetched_at": fetched_at,
            "snapshot": (SNAPSHOT if snapshot is None else snapshot),
            "status": status,
            "provider_identity_hash":
                resolver._provider_identity_hash("sk-test-SECRET"),
        }
        os.makedirs(os.path.dirname(resolver._cache_path(self.root)),
                    exist_ok=True)
        Path(resolver._cache_path(self.root)).write_bytes(
            json.dumps(payload, ensure_ascii=False, indent=2,
                       sort_keys=True).encode("utf-8"))

    def resolve(self, **kwargs):
        kwargs.setdefault("now", NOW)
        return resolver.resolve_window(self.root, **kwargs)


def fake_factory(providers):
    """_build_providers 替身：固定返回 [(name, FakeProvider)]。"""
    return lambda api_key: list(providers)


class FamilyFlowTest(WindowCase):
    """family 输出面：provider 探测名 / 缓存 provider 键 / 无数据。"""

    def test_family_is_probe_name_on_provider_level(self):
        provider = FakeProvider(SNAPSHOT)
        factory = fake_factory([("zai", provider)])
        with self.patch_credential(), \
                mock.patch.object(resolver, "_build_providers", factory):
            result = self.resolve()
        self.assertEqual(result["source"], "provider")
        self.assertEqual(result["family"], "zai")

    def test_family_follows_cache_provider_key(self):
        # fresh 与 stale 两层同口径：family 取缓存 provider 键
        self.write_cache("AVAILABLE")
        factory = fake_factory([("zai", FakeProvider(SNAPSHOT))])
        with self.patch_credential(), \
                mock.patch.object(resolver, "_build_providers", factory):
            result = self.resolve()
        self.assertEqual(result["source"], "cache_fresh")
        self.assertEqual(result["family"], "zai")
        # stale 层：缓存过期 + provider 失败 → 回退缓存，family 仍取缓存键
        self.write_cache("AVAILABLE", fetched_at="2026-09-01T09:53:20.000Z")
        factory_fail = fake_factory([("zai", FakeProvider(
            Exception("network down")))])
        with self.patch_credential(), \
                mock.patch.object(resolver, "_build_providers", factory_fail):
            result = self.resolve()
        self.assertEqual(result["source"], "cache_stale")
        self.assertEqual(result["family"], "zai")

    def test_family_none_without_data(self):
        with self.patch_credential(key=None):
            result = self.resolve()
        self.assertEqual(result["source"], "none")
        self.assertIsNone(result["family"])

    def test_unknown_cache_provider_key_gives_family_none(self):
        self.write_cache("AVAILABLE", provider="mystery")
        with self.patch_credential():
            result = self.resolve()
        self.assertEqual(result["source"], "cache_fresh")
        self.assertIsNone(result["family"])


class ZeroSecretTest(WindowCase):
    """凭证安全：window dict 与缓存文件零 key 材料（指纹是哈希）。"""

    def test_result_and_cache_never_contain_key_material(self):
        provider = FakeProvider(SNAPSHOT)
        factory = fake_factory([("zai", provider)])
        with self.patch_credential(), \
                mock.patch.object(resolver, "_build_providers", factory):
            result = self.resolve()
        result_blob = json.dumps(result, ensure_ascii=False)
        with open(resolver._cache_path(self.root), "r",
                  encoding="utf-8") as handle:
            cache_blob = handle.read()
        for blob in (result_blob, cache_blob):
            self.assertNotIn(FAKE_KEY, blob)
            self.assertNotIn("sk-", blob)
        # 指纹在缓存里在场（16-hex），但绝非凭证本体
        self.assertIn("provider_identity_hash", cache_blob)

    def test_fingerprint_not_reversible_to_key(self):
        blob = json.dumps(resolver._provider_identity_hash(FAKE_KEY))
        self.assertNotIn(FAKE_KEY, blob)
        self.assertEqual(len(resolver._provider_identity_hash(FAKE_KEY)), 16)


if __name__ == "__main__":
    unittest.main()
