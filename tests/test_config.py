#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""runtime.config 单元测试（v3.2 配置合同）。

运行：
    cd <repo_root> && PYTHONUTF8=1 python3 -m unittest tests.test_config -v

全部离线（零网络、零真实账本）：测试配置文件全部落在
tempfile.TemporaryDirectory scratch 目录；GLM_CONDUCTOR_HOME 注入
scratch，绝不读真实 ~/.glm-conductor/。

覆盖（v3.2.0 补救 P0 块 p0-config-ceiling）：
    - 授权六键天花板 / final_review 地板 / assure 只升不降的合并表、
      capped 清单形状与升序、只收紧的项目文件照常生效
      （AuthorizationCeilingTests）；
    - 非布尔 / 非法档位的用户级取值原样写入并如实报错，不被布尔
      合并或项目文件掩盖（AuthorizationCeilingTests）；
    - auto_approve_workflow 显式 null → ConfigError
      （ExplicitNullAutoApproveTests）；
    - trusted_workspaces 条目必须为非空绝对路径
      （TrustedWorkspacesAbsolutePathsTests）；
    - merge_options 未知键拒绝、配置文件超 1 MiB / 重复 JSON 键拒绝、
      max_parallel_workers ≤ 64 与 max_workflow_runs ≤ 1000
      （ConfigFileSafetyTests）。
"""

import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "plugins" / "glm-conductor"))
from runtime import config


def _write_text(path, text):
    """写文本文件（父目录自动创建；UTF-8）。"""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def _write_json(path, payload):
    """写 JSON 对象文件（父目录自动创建）。"""
    _write_text(path, json.dumps(payload))


class LoadConfigDefaultsTests(unittest.TestCase):
    """load_config 缺省合并语义。"""

    def test_no_files_returns_defaults_copy(self):
        with tempfile.TemporaryDirectory() as home, \
                tempfile.TemporaryDirectory() as repo:
            loaded = config.load_config(repo, environ={"GLM_CONDUCTOR_HOME": home})
            self.assertEqual(loaded, config.DEFAULTS)
            # 修改返回值绝不影响 DEFAULTS（新 dict，非引用）
            loaded["max_resumes"] = 99
            loaded["assure"] = "strict"
            self.assertEqual(config.DEFAULTS["max_resumes"], 3)
            self.assertEqual(config.DEFAULTS["assure"], "standard")

    def test_no_files_returns_deep_copy(self):
        # F1 修复：load_config 恒返回 DEFAULTS 的深拷贝——返回值里的
        # peak_days / peak_windows（list 的 list）与 DEFAULTS 不共享
        with tempfile.TemporaryDirectory() as home, \
                tempfile.TemporaryDirectory() as repo:
            loaded = config.load_config(repo, environ={"GLM_CONDUCTOR_HOME": home})
            loaded["peak_days"].append(6)
            loaded["peak_windows"][0][0] = "09:00"
            self.assertEqual(config.DEFAULTS["peak_days"], [1, 2, 3, 4, 5])
            self.assertEqual(config.DEFAULTS["peak_windows"],
                             [["14:00", "18:00"]])

    def test_user_then_project_override_order(self):
        with tempfile.TemporaryDirectory() as home, \
                tempfile.TemporaryDirectory() as repo:
            _write_json(Path(home) / "config.json",
                        {"worker_model": "user/model", "max_resumes": 4})
            _write_json(Path(repo) / ".glm-conductor" / "config.json",
                        {"worker_model": "project/model", "auto_resume": False})
            loaded = config.load_config(repo, environ={"GLM_CONDUCTOR_HOME": home})
            self.assertEqual(loaded["worker_model"], "project/model")
            self.assertEqual(loaded["max_resumes"], 4)
            self.assertEqual(loaded["auto_resume"], False)

    def test_corrupted_json_raises_with_path(self):
        with tempfile.TemporaryDirectory() as home, \
                tempfile.TemporaryDirectory() as repo:
            _write_text(Path(repo) / ".glm-conductor" / "config.json",
                        "{ broken json")
            path_str = str(Path(repo) / ".glm-conductor" / "config.json")
            with self.assertRaises(config.ConfigError) as ctx:
                config.load_config(repo, environ={"GLM_CONDUCTOR_HOME": home})
            self.assertIn(path_str, str(ctx.exception))

    def test_top_level_not_object_raises(self):
        with tempfile.TemporaryDirectory() as home, \
                tempfile.TemporaryDirectory() as repo:
            _write_text(Path(repo) / ".glm-conductor" / "config.json", "[1, 2]")
            with self.assertRaises(config.ConfigError) as ctx:
                config.load_config(repo, environ={"GLM_CONDUCTOR_HOME": home})
            self.assertIn("JSON object", str(ctx.exception))

    def test_unknown_key_lists_keys_and_path(self):
        with tempfile.TemporaryDirectory() as home, \
                tempfile.TemporaryDirectory() as repo:
            _write_json(Path(home) / "config.json", {"nope": 1})
            with self.assertRaises(config.ConfigError) as ctx:
                config.load_config(repo, environ={"GLM_CONDUCTOR_HOME": home})
            message = str(ctx.exception)
            self.assertIn("nope", message)
            self.assertIn(str(Path(home) / "config.json"), message)
            self.assertIn("worker_model", message)  # 合法键名在列

    def test_invalid_merged_value_raises_with_joined_errors(self):
        with tempfile.TemporaryDirectory() as home, \
                tempfile.TemporaryDirectory() as repo:
            _write_json(Path(home) / "config.json", {"max_resumes": 99})
            with self.assertRaises(config.ConfigError) as ctx:
                config.load_config(repo, environ={"GLM_CONDUCTOR_HOME": home})
            self.assertIn("max_resumes", str(ctx.exception))


class ValidateConfigTests(unittest.TestCase):
    """validate_config 逐类非法取值 → 对应英文错误。"""

    def test_defaults_pass(self):
        self.assertEqual(config.validate_config(config.DEFAULTS), [])
        # v3.2：免确认模式缺省 "conductor"，合法取值恰四值字符串
        self.assertEqual(config.DEFAULTS["auto_approve_workflow"],
                         "conductor")
        self.assertEqual(config.AUTO_APPROVE_MODES,
                         ("off", "conductor", "path", "all"))
        self.assertEqual(config.EDITABLE_KEYS,
                         tuple(sorted(config.DEFAULTS)))

    def test_auto_approve_modes_accepted(self):
        for mode in ("off", "conductor", "path", "all"):
            self.assertEqual(config.validate_config(
                dict(config.DEFAULTS, auto_approve_workflow=mode)), [])

    def test_auto_approve_boolean_rejected(self):
        """布尔值（含 DEFAULTS 旧布尔缺省形态）一律报错。"""
        for bad in (True, False, 1, "yes", None):
            errors = config.validate_config(
                dict(config.DEFAULTS, auto_approve_workflow=bad))
            self.assertTrue(
                any("auto_approve_workflow" in item for item in errors),
                repr(bad))

    def test_worker_model_without_slash(self):
        errors = config.validate_config(
            dict(config.DEFAULTS, worker_model="noslash"))
        self.assertTrue(any("worker_model" in item for item in errors))

    def test_bool_field_given_int(self):
        errors = config.validate_config(
            dict(config.DEFAULTS, auto_resume=1))
        self.assertTrue(any("auto_resume" in item for item in errors))

    def test_max_resumes_out_of_range(self):
        errors = config.validate_config(
            dict(config.DEFAULTS, max_resumes=21))
        self.assertTrue(any("max_resumes" in item for item in errors))

    def test_max_resumes_bool_not_counted(self):
        errors = config.validate_config(
            dict(config.DEFAULTS, max_resumes=True))
        self.assertTrue(any("max_resumes" in item for item in errors))

    def test_assure_invalid_value(self):
        errors = config.validate_config(
            dict(config.DEFAULTS, assure="loose"))
        self.assertTrue(any("assure" in item for item in errors))

    def test_cross_strict_requires_final_review(self):
        errors = config.validate_config(
            dict(config.DEFAULTS, assure="strict", final_review=False))
        self.assertTrue(any("final_review" in item for item in errors))

    def test_cross_auto_resume_requires_max(self):
        errors = config.validate_config(
            dict(config.DEFAULTS, auto_resume=True, max_resumes=0))
        self.assertTrue(any("max_resumes" in item for item in errors))

    def test_non_dict_returns_single_error(self):
        self.assertEqual(config.validate_config(None),
                         ["config must be a JSON object"])
        self.assertEqual(config.validate_config([1]),
                         ["config must be a JSON object"])


class DefaultsContractTests(unittest.TestCase):
    """DEFAULTS 恰为 v3.2 配置合同的键集合与缺省值（逐键断言）。"""

    EXPECTED = {
        "worker_model": (
            "account:bigmodel-individual-coding-plan/GLM-5.3-Flash$max"),
        "scout_model": None,
        "reviewer_model": None,
        "trusted_workspaces": [],
        "auto_resume": True,
        "max_resumes": 3,
        "wake_grace_minutes": 5,
        "skip_peak_hours": True,
        "verify_carrier": True,
        "peak_days": [1, 2, 3, 4, 5],
        "peak_windows": [["14:00", "18:00"]],
        "auto_approve_workflow": "conductor",
        "assure": "standard",
        "final_review": True,
        "max_fix_rounds": 2,
        "max_parallel_workers": None,
        "max_gate_attempts": 5,
        "max_workflow_runs": None,
        "allow_real_execution": True,
        "allow_downloads": False,
        "allow_hpc_submit": False,
        "git_commit": True,
        "git_push": False,
        "git_merge": False,
        "spec_required": False,
    }

    def test_defaults_keys_and_values_exact(self):
        self.assertEqual(set(config.DEFAULTS), set(self.EXPECTED))
        for key, expected in self.EXPECTED.items():
            self.assertEqual(config.DEFAULTS[key], expected, key)
        self.assertEqual(len(config.DEFAULTS), len(self.EXPECTED))

    def test_mode_constants(self):
        self.assertEqual(config.AUTO_APPROVE_MODES,
                         ("off", "conductor", "path", "all"))
        # 元组顺序即强度序
        self.assertLess(config.AUTO_APPROVE_MODES.index("off"),
                        config.AUTO_APPROVE_MODES.index("conductor"))
        self.assertLess(config.AUTO_APPROVE_MODES.index("conductor"),
                        config.AUTO_APPROVE_MODES.index("path"))
        self.assertLess(config.AUTO_APPROVE_MODES.index("path"),
                        config.AUTO_APPROVE_MODES.index("all"))
        self.assertEqual(config.USER_ONLY_KEYS, ("trusted_workspaces",))

    def test_editable_keys_derived(self):
        self.assertEqual(config.EDITABLE_KEYS,
                         tuple(sorted(config.DEFAULTS)))
        self.assertIn("trusted_workspaces", config.EDITABLE_KEYS)
        self.assertIn("spec_required", config.EDITABLE_KEYS)


class VerifyCarrierTests(unittest.TestCase):
    """verify_carrier 键：缺省值 / 布尔校验 / 可编辑面。"""

    def test_defaults_true(self):
        self.assertIs(config.DEFAULTS["verify_carrier"], True)

    def test_bool_values_pass(self):
        for good in (True, False):
            self.assertEqual(config.validate_config(
                dict(config.DEFAULTS, verify_carrier=good)), [])

    def test_non_bool_values_rejected_with_key_name(self):
        # 1 / 0 / "true" 一律报 "verify_carrier must be a boolean"
        for bad in (1, 0, "true", None):
            errors = config.validate_config(
                dict(config.DEFAULTS, verify_carrier=bad))
            self.assertIn("verify_carrier must be a boolean", errors, bad)

    def test_key_is_editable(self):
        # EDITABLE_KEYS 由 DEFAULTS 派生 → config get/set 自然支持
        self.assertIn("verify_carrier", config.EDITABLE_KEYS)

    def test_load_config_accepts_false(self):
        # config set 写入后的项目文件形状可被 load_config 原样读回
        with tempfile.TemporaryDirectory() as home, \
                tempfile.TemporaryDirectory() as repo:
            _write_json(Path(repo) / ".glm-conductor" / "config.json",
                        {"verify_carrier": False})
            loaded = config.load_config(repo,
                                        environ={"GLM_CONDUCTOR_HOME": home})
            self.assertIs(loaded["verify_carrier"], False)


class NewKeysValidationTests(unittest.TestCase):
    """v3.2 新键的合法 / 非法取值各至少一例。"""

    def test_scout_reviewer_model_null_or_parseable(self):
        for key in ("scout_model", "reviewer_model"):
            self.assertEqual(config.validate_config(
                dict(config.DEFAULTS, **{key: None})), [])
            self.assertEqual(config.validate_config(
                dict(config.DEFAULTS,
                     **{key: "provider/model$high"})), [])
            for bad in ("noslash", "", "a/b$x"):
                errors = config.validate_config(
                    dict(config.DEFAULTS, **{key: bad}))
                self.assertTrue(
                    any(key in item for item in errors), (key, bad))

    def test_trusted_workspaces_shapes(self):
        # 合法：空清单与非空字符串清单
        for good in ([], ["/tmp/repo"], ["/tmp/repo", "/tmp/other"]):
            self.assertEqual(config.validate_config(
                dict(config.DEFAULTS, trusted_workspaces=good)), [])
        # 非法：非 list 与非字符串 / 空串元素
        for bad in ("repo", 3, None, {}, [""], [None], [123], ["a", 2]):
            errors = config.validate_config(
                dict(config.DEFAULTS, trusted_workspaces=bad))
            self.assertTrue(
                any("trusted_workspaces" in item for item in errors),
                repr(bad))

    def test_budget_keys_null_or_positive_int(self):
        for key in ("max_parallel_workers", "max_workflow_runs"):
            for good in (None, 1, 8):
                self.assertEqual(config.validate_config(
                    dict(config.DEFAULTS, **{key: good})), [])
            for bad in (0, -1, True, False, "3", 1.5):
                errors = config.validate_config(
                    dict(config.DEFAULTS, **{key: bad}))
                self.assertTrue(
                    any(key in item for item in errors), (key, bad))

    def test_max_gate_attempts_bounded(self):
        for good in (1, 3, 5):
            self.assertEqual(config.validate_config(
                dict(config.DEFAULTS, max_gate_attempts=good)), [])
        for bad in (0, 6, True, None, "2"):
            errors = config.validate_config(
                dict(config.DEFAULTS, max_gate_attempts=bad))
            self.assertTrue(
                any("max_gate_attempts" in item for item in errors),
                repr(bad))

    def test_authorization_bool_keys(self):
        keys = ("allow_real_execution", "allow_downloads",
                "allow_hpc_submit", "git_commit", "git_push",
                "git_merge", "spec_required")
        for key in keys:
            for good in (True, False):
                self.assertEqual(config.validate_config(
                    dict(config.DEFAULTS, **{key: good})), [])
            for bad in (1, 0, "true", None):
                errors = config.validate_config(
                    dict(config.DEFAULTS, **{key: bad}))
                self.assertTrue(
                    any(key in item for item in errors), (key, bad))

    def test_mode_error_message_lists_four_values(self):
        errors = config.validate_config(
            dict(config.DEFAULTS, auto_approve_workflow=True))
        self.assertEqual(errors, [config._ERR_MODE])
        self.assertIn("off", errors[0])
        self.assertIn("conductor", errors[0])
        self.assertIn("path", errors[0])
        self.assertIn("all", errors[0])


class PeakKeysTests(unittest.TestCase):
    """自动续跑跳高峰三键的缺省值 / 校验 / 可写面。"""

    def test_defaults_values(self):
        self.assertIs(config.DEFAULTS["skip_peak_hours"], True)
        self.assertEqual(config.DEFAULTS["peak_days"], [1, 2, 3, 4, 5])
        self.assertEqual(config.DEFAULTS["peak_windows"],
                         [["14:00", "18:00"]])

    def test_keys_are_editable(self):
        # EDITABLE_KEYS 由 DEFAULTS 派生 → config get/set 自然支持
        for key in ("skip_peak_hours", "peak_days", "peak_windows"):
            self.assertIn(key, config.EDITABLE_KEYS)

    def test_skip_peak_hours_non_bool_rejected(self):
        for bad in (1, "true", None, 0):
            errors = config.validate_config(
                dict(config.DEFAULTS, skip_peak_hours=bad))
            self.assertTrue(
                any("skip_peak_hours" in item for item in errors),
                repr(bad))

    def test_peak_days_invalid_shapes_rejected(self):
        cases = [
            [],                                # 空 list
            "1,2,3",                           # 非 list
            [True, 2],                         # bool 冒充 int
            [0],                               # 星期越界（下）
            [8],                               # 星期越界（上）
            ["1"],                             # 元素是字符串
            [1, "2"],                          # 混入字符串元素
            None,                              # 非 list
        ]
        for bad in cases:
            errors = config.validate_config(
                dict(config.DEFAULTS, peak_days=bad))
            self.assertTrue(
                any("peak_days" in item for item in errors), repr(bad))

    def test_peak_windows_invalid_shapes_rejected(self):
        cases = [
            [],                                  # 空 list
            "14:00",                             # 非 list
            ["14:00"],                           # 元素不是 list
            [["14:00"]],                         # 恰含两个字符串：只有一个
            [["14:00", "18:00", "20:00"]],       # 三个
            [["14:00", 18]],                     # 结束不是字符串
            [["9:00", "18:00"]],                 # 非零填充
            [["24:00", "25:00"]],                # 越界时刻
            [["18:00", "14:00"]],                # 结束不晚于开始
            [["14:00", "14:00"]],                # 相等
            [["14:00", "18:00"], ["9:00", "12:00"]],  # 第二个非零填充
            None,                                # 非 list
        ]
        for bad in cases:
            errors = config.validate_config(
                dict(config.DEFAULTS, peak_windows=bad))
            self.assertTrue(
                any("peak_windows" in item for item in errors), repr(bad))

    def test_peak_windows_valid_variants_pass(self):
        for good_windows in (
            [["00:00", "23:59"]],
            [["14:00", "18:00"], ["20:00", "21:00"]],
            [["09:00", "11:00"]],
        ):
            self.assertEqual(config.validate_config(
                dict(config.DEFAULTS, peak_windows=good_windows)), [])
        # peak_days 的合法变体（含周末与子集）
        for good_days in ([6, 7], [1], [1, 2, 3, 4, 5, 6, 7]):
            self.assertEqual(config.validate_config(
                dict(config.DEFAULTS, peak_days=good_days)), [])

    def test_load_config_accepts_peak_keys(self):
        # config set 写入后的项目文件形状可被 load_config 原样读回
        with tempfile.TemporaryDirectory() as home, \
                tempfile.TemporaryDirectory() as repo:
            _write_json(
                Path(repo) / ".glm-conductor" / "config.json",
                {"skip_peak_hours": False, "peak_days": [6, 7],
                 "peak_windows": [["09:00", "11:00"]]})
            loaded = config.load_config(repo,
                                        environ={"GLM_CONDUCTOR_HOME": home})
            self.assertIs(loaded["skip_peak_hours"], False)
            self.assertEqual(loaded["peak_days"], [6, 7])
            self.assertEqual(loaded["peak_windows"], [["09:00", "11:00"]])


class MergeSourceTests(unittest.TestCase):
    """load_config_with_sources 的合并与来源语义。"""

    def test_no_files_all_default(self):
        with tempfile.TemporaryDirectory() as home, \
                tempfile.TemporaryDirectory() as repo:
            loaded = config.load_config_with_sources(
                repo, environ={"GLM_CONDUCTOR_HOME": home})
            self.assertEqual(loaded["config"], config.DEFAULTS)
            self.assertEqual(loaded["sources"],
                             {key: "default" for key in config.DEFAULTS})
            # 键集合恰为 DEFAULTS 的键
            self.assertEqual(set(loaded["config"]), set(config.DEFAULTS))
            self.assertEqual(set(loaded["sources"]),
                             set(config.DEFAULTS))

    def test_ordinary_key_sources_user_project(self):
        # 普通键来源三级各一例：default / user / project
        with tempfile.TemporaryDirectory() as home, \
                tempfile.TemporaryDirectory() as repo:
            _write_json(Path(home) / "config.json", {"max_resumes": 4})
            _write_json(Path(repo) / ".glm-conductor" / "config.json",
                        {"wake_grace_minutes": 10})
            loaded = config.load_config_with_sources(
                repo, environ={"GLM_CONDUCTOR_HOME": home})
            self.assertEqual(loaded["config"]["max_resumes"], 4)
            self.assertEqual(loaded["sources"]["max_resumes"], "user")
            self.assertEqual(loaded["config"]["wake_grace_minutes"], 10)
            self.assertEqual(loaded["sources"]["wake_grace_minutes"],
                             "project")
            self.assertEqual(loaded["sources"]["worker_model"], "default")
            # 来源为 "default" 的键取缺省值
            self.assertEqual(loaded["config"]["worker_model"],
                             config.DEFAULTS["worker_model"])

    def test_ordinary_key_project_overrides_user(self):
        with tempfile.TemporaryDirectory() as home, \
                tempfile.TemporaryDirectory() as repo:
            _write_json(Path(home) / "config.json", {"max_resumes": 4})
            _write_json(Path(repo) / ".glm-conductor" / "config.json",
                        {"max_resumes": 2})
            loaded = config.load_config_with_sources(
                repo, environ={"GLM_CONDUCTOR_HOME": home})
            self.assertEqual(loaded["config"]["max_resumes"], 2)
            self.assertEqual(loaded["sources"]["max_resumes"], "project")

    def test_merge_still_validates(self):
        # 合并后 validate_config 非空 → ConfigError
        with tempfile.TemporaryDirectory() as home, \
                tempfile.TemporaryDirectory() as repo:
            _write_json(Path(home) / "config.json",
                        {"trusted_workspaces": [""]})
            with self.assertRaises(config.ConfigError) as ctx:
                config.load_config_with_sources(
                    repo, environ={"GLM_CONDUCTOR_HOME": home})
            self.assertIn("trusted_workspaces", str(ctx.exception))

    def test_auto_approve_project_presses_all_down(self):
        # 用户 all，项目 off → 有效 off、来源 project（项目下调生效）
        with tempfile.TemporaryDirectory() as home, \
                tempfile.TemporaryDirectory() as repo:
            _write_json(Path(home) / "config.json",
                        {"auto_approve_workflow": "all"})
            _write_json(Path(repo) / ".glm-conductor" / "config.json",
                        {"auto_approve_workflow": "off"})
            loaded = config.load_config_with_sources(
                repo, environ={"GLM_CONDUCTOR_HOME": home})
            self.assertEqual(loaded["config"]["auto_approve_workflow"],
                             "off")
            self.assertEqual(loaded["sources"]["auto_approve_workflow"],
                             "project")

    def test_auto_approve_user_off_is_ceiling(self):
        # 用户 off + 项目 all → off、来源 user（用户级 off 永远弹卡）
        with tempfile.TemporaryDirectory() as home, \
                tempfile.TemporaryDirectory() as repo:
            _write_json(Path(home) / "config.json",
                        {"auto_approve_workflow": "off"})
            _write_json(Path(repo) / ".glm-conductor" / "config.json",
                        {"auto_approve_workflow": "all"})
            loaded = config.load_config_with_sources(
                repo, environ={"GLM_CONDUCTOR_HOME": home})
            self.assertEqual(loaded["config"]["auto_approve_workflow"],
                             "off")
            self.assertEqual(loaded["sources"]["auto_approve_workflow"],
                             "user")

    def test_auto_approve_project_only_capped_at_default(self):
        # 用户未设置 + 项目 path → conductor / default（上限就是缺省，
        # 项目文件不能把权限提到缺省之上）
        with tempfile.TemporaryDirectory() as home, \
                tempfile.TemporaryDirectory() as repo:
            _write_json(Path(repo) / ".glm-conductor" / "config.json",
                        {"auto_approve_workflow": "path"})
            loaded = config.load_config_with_sources(
                repo, environ={"GLM_CONDUCTOR_HOME": home})
            self.assertEqual(loaded["config"]["auto_approve_workflow"],
                             "conductor")
            self.assertEqual(loaded["sources"]["auto_approve_workflow"],
                             "default")

    def test_auto_approve_user_only(self):
        # 用户 path + 项目缺文件 → path / user
        with tempfile.TemporaryDirectory() as home, \
                tempfile.TemporaryDirectory() as repo:
            _write_json(Path(home) / "config.json",
                        {"auto_approve_workflow": "path"})
            loaded = config.load_config_with_sources(
                repo, environ={"GLM_CONDUCTOR_HOME": home})
            self.assertEqual(loaded["config"]["auto_approve_workflow"],
                             "path")
            self.assertEqual(loaded["sources"]["auto_approve_workflow"],
                             "user")

    def test_auto_approve_default(self):
        # 两层都没设置 → conductor / default
        with tempfile.TemporaryDirectory() as home, \
                tempfile.TemporaryDirectory() as repo:
            loaded = config.load_config_with_sources(
                repo, environ={"GLM_CONDUCTOR_HOME": home})
            self.assertEqual(loaded["config"]["auto_approve_workflow"],
                             "conductor")
            self.assertEqual(loaded["sources"]["auto_approve_workflow"],
                             "default")

    def test_auto_approve_project_equal_keeps_user_source(self):
        # 两层同值 → 取用户层、来源 user
        with tempfile.TemporaryDirectory() as home, \
                tempfile.TemporaryDirectory() as repo:
            _write_json(Path(home) / "config.json",
                        {"auto_approve_workflow": "off"})
            _write_json(Path(repo) / ".glm-conductor" / "config.json",
                        {"auto_approve_workflow": "off"})
            loaded = config.load_config_with_sources(
                repo, environ={"GLM_CONDUCTOR_HOME": home})
            self.assertEqual(loaded["config"]["auto_approve_workflow"],
                             "off")
            self.assertEqual(loaded["sources"]["auto_approve_workflow"],
                             "user")

    # —— auto_approve_workflow 九行合并表（B6b：用户级未设置时上限 =
    # 缺省 conductor；项目文件最高只能到 conductor，只能下调） ——
    AUTO_APPROVE_TABLE = [
        # (用户级, 项目级, 有效值, 来源)
        (None, "all", "conductor", "default"),
        (None, "path", "conductor", "default"),
        (None, "off", "off", "project"),
        (None, None, "conductor", "default"),
        ("all", None, "all", "user"),
        ("all", "all", "all", "user"),
        ("path", "all", "path", "user"),
        ("off", "all", "off", "user"),
        ("all", "off", "off", "project"),
    ]

    def test_auto_approve_ceiling_nine_row_table(self):
        # 规格九行表逐行核对：用户级未设置时上限 = 缺省 conductor
        for index, (user_mode, project_mode,
                    effective, source) in enumerate(self.AUTO_APPROVE_TABLE):
            with self.subTest(row=index, user=user_mode,
                              project=project_mode):
                with tempfile.TemporaryDirectory() as home, \
                        tempfile.TemporaryDirectory() as repo:
                    if user_mode is not None:
                        _write_json(Path(home) / "config.json",
                                    {"auto_approve_workflow": user_mode})
                    if project_mode is not None:
                        _write_json(
                            Path(repo) / ".glm-conductor" / "config.json",
                            {"auto_approve_workflow": project_mode})
                    loaded = config.load_config_with_sources(
                        repo, environ={"GLM_CONDUCTOR_HOME": home})
                    self.assertEqual(
                        loaded["config"]["auto_approve_workflow"],
                        effective)
                    self.assertEqual(
                        loaded["sources"]["auto_approve_workflow"],
                        source)

    def test_auto_approve_user_conductor_is_explicit_ceiling(self):
        # 用户显式 conductor + 项目 all → conductor / user（显式上限
        # 生效，但项目级不再压到缺省之下，来源记用户层）
        with tempfile.TemporaryDirectory() as home, \
                tempfile.TemporaryDirectory() as repo:
            _write_json(Path(home) / "config.json",
                        {"auto_approve_workflow": "conductor"})
            _write_json(Path(repo) / ".glm-conductor" / "config.json",
                        {"auto_approve_workflow": "all"})
            loaded = config.load_config_with_sources(
                repo, environ={"GLM_CONDUCTOR_HOME": home})
            self.assertEqual(loaded["config"]["auto_approve_workflow"],
                             "conductor")
            self.assertEqual(loaded["sources"]["auto_approve_workflow"],
                             "user")

    def test_auto_approve_invalid_user_value_raises_config_error(self):
        # 用户级档位取值非法 → ConfigError（不能只断言 ValueError 父类），
        # 消息点名用户配置文件路径、键名与实际取值
        with tempfile.TemporaryDirectory() as home, \
                tempfile.TemporaryDirectory() as repo:
            _write_json(Path(home) / "config.json",
                        {"auto_approve_workflow": "yes"})
            path_str = str(Path(home) / "config.json")
            with self.assertRaises(config.ConfigError) as ctx:
                config.load_config_with_sources(
                    repo, environ={"GLM_CONDUCTOR_HOME": home})
            message = str(ctx.exception)
            self.assertIn("auto_approve_workflow", message)
            self.assertIn(path_str, message)
            self.assertIn("yes", message)

    def test_auto_approve_invalid_project_value_raises_config_error(self):
        # 项目级档位取值非法 → ConfigError（修复前 .index 抛裸 ValueError），
        # 消息点名项目配置文件路径、键名与实际取值
        with tempfile.TemporaryDirectory() as home, \
                tempfile.TemporaryDirectory() as repo:
            _write_json(Path(repo) / ".glm-conductor" / "config.json",
                        {"auto_approve_workflow": "yes"})
            path_str = str(Path(repo) / ".glm-conductor" / "config.json")
            with self.assertRaises(config.ConfigError) as ctx:
                config.load_config_with_sources(
                    repo, environ={"GLM_CONDUCTOR_HOME": home})
            message = str(ctx.exception)
            self.assertIn("auto_approve_workflow", message)
            self.assertIn(path_str, message)
            self.assertIn("yes", message)

    def test_trusted_workspaces_only_from_user_file(self):
        with tempfile.TemporaryDirectory() as home, \
                tempfile.TemporaryDirectory() as repo:
            elsewhere = os.path.abspath("repo")
            _write_json(Path(home) / "config.json",
                        {"trusted_workspaces": [elsewhere]})
            loaded = config.load_config_with_sources(
                repo, environ={"GLM_CONDUCTOR_HOME": home})
            self.assertEqual(loaded["config"]["trusted_workspaces"],
                             [elsewhere])
            self.assertEqual(loaded["sources"]["trusted_workspaces"],
                             "user")

    def test_trusted_workspaces_in_project_file_rejected(self):
        # 项目级文件出现 trusted_workspaces → ConfigError，消息点名键与文件
        with tempfile.TemporaryDirectory() as home, \
                tempfile.TemporaryDirectory() as repo:
            _write_json(Path(repo) / ".glm-conductor" / "config.json",
                        {"trusted_workspaces": ["C:/repo"]})
            path_str = str(Path(repo) / ".glm-conductor" / "config.json")
            with self.assertRaises(config.ConfigError) as ctx:
                config.load_config_with_sources(
                    repo, environ={"GLM_CONDUCTOR_HOME": home})
            message = str(ctx.exception)
            self.assertIn("trusted_workspaces", message)
            self.assertIn(path_str, message)
            self.assertIn("user config file", message)


class AuthorizationCeilingTests(unittest.TestCase):
    """授权六键天花板 / final_review 地板 / assure 只升不降（评审项 H6）。

    覆盖（规格 p0-config-ceiling 的 Verification 表）：
    - 授权六键八行合并表（键=git_push / allow_downloads / git_commit
      轮换）：基线 = 用户级显式值（未设置即 DEFAULTS 值），项目文件
      只能把键关掉，项目级 true 抬不过 false 基线——被忽略并记入
      capped，来源记基线层；
    - final_review 八行表：项目文件只能把键打开，false 压不过 true
      基线（缺省 true，用户级未设置时项目文件关不掉）；
    - assure 八行表：项目只能抬到 strict，压不过 strict 基线（记
      capped）；两层同值时项目值站住（来源 project）；
    - capped 形状：结果恰为 {"config", "sources", "capped"}，capped
      升序；只收紧的项目文件照常生效且 capped 为空；load_config 扁平
      侧镜像天花板的生效值。
    """

    CEILING_TABLE = [
        # (用户级, 项目级, 生效值, 来源, capped)
        (None, True, False, "default", True),    # 规格第 1 行
        (False, True, False, "user", True),      # 规格第 2 行
        (None, False, False, "project", False),  # 规格第 3 行
        (True, None, True, "user", False),       # 规格第 4 行
        (False, None, False, "user", False),
        (True, False, False, "project", False),  # 项目把键关掉生效
        (True, True, True, "project", False),    # 同值：项目值站住
        (False, False, False, "project", False),  # 同值：项目值站住
    ]

    FLOOR_TABLE = [
        # (用户级, 项目级, 生效值, 来源, capped)
        (None, False, True, "default", True),    # 缺省 true 关不掉
        (False, True, True, "project", False),   # 项目把键打开生效
        (False, None, False, "user", False),
        (True, None, True, "user", False),
        (True, False, True, "user", True),       # 项目 false 被忽略
        (None, True, True, "project", False),    # 缺省 true 上再打开
        (True, True, True, "project", False),    # 同值：项目值站住
        (False, False, False, "project", False),  # 同值：项目值站住
    ]

    ASSURE_TABLE = [
        # (用户级, 项目级, 生效值, 来源, capped)
        ("standard", "strict", "strict", "project", False),
        ("strict", "standard", "strict", "user", True),
        (None, "strict", "strict", "project", False),
        (None, "standard", "standard", "project", False),
        ("strict", None, "strict", "user", False),
        ("standard", None, "standard", "user", False),
        ("strict", "strict", "strict", "project", False),
        (None, None, "standard", "default", False),
    ]

    def _merge(self, user_payload, project_payload):
        """两层 payload 注入临时目录 → load_config_with_sources 结果。

        None = 该层不写文件（区分「文件存在但没写该键」）。"""
        with tempfile.TemporaryDirectory() as home, \
                tempfile.TemporaryDirectory() as repo:
            if user_payload is not None:
                _write_json(Path(home) / "config.json", user_payload)
            if project_payload is not None:
                _write_json(
                    Path(repo) / ".glm-conductor" / "config.json",
                    project_payload)
            return config.load_config_with_sources(
                repo, environ={"GLM_CONDUCTOR_HOME": home})

    def _payload_for(self, table_key, value):
        """按表键构造文件 payload：{"<table_key>": value}。"""
        if table_key == "assure":
            return {"assure": value}
        return {table_key: value}

    def test_ceiling_merge_table(self):
        # 缺省 false 的授权键（git_push / allow_downloads /
        # allow_hpc_submit / git_merge）逐行核对八行表
        for table_key in ("git_push", "allow_downloads",
                          "allow_hpc_submit", "git_merge"):
            for index, (user_value, project_value, effective, source,
                        is_capped) in enumerate(self.CEILING_TABLE):
                with self.subTest(key=table_key, row=index):
                    user_payload = (self._payload_for(table_key, user_value)
                                    if user_value is not None else None)
                    project_payload = (
                        self._payload_for(table_key, project_value)
                        if project_value is not None else None)
                    loaded = self._merge(user_payload, project_payload)
                    self.assertEqual(loaded["config"][table_key],
                                     effective)
                    self.assertEqual(loaded["sources"][table_key], source)
                    self.assertEqual(
                        table_key in loaded["capped"], is_capped,
                        loaded["capped"])

    def test_ceiling_keys_are_the_six_authorization_keys(self):
        self.assertEqual(
            config.USER_CEILING_BOOL_KEYS,
            ("allow_real_execution", "allow_downloads",
             "allow_hpc_submit", "git_commit", "git_push", "git_merge"))
        self.assertEqual(config.USER_FLOOR_BOOL_KEYS, ("final_review",))
        # 缺省 false 的键：项目 true 抬不过基线（capped）、项目 false
        # 关掉生效；缺省 true 的键：项目 true 站住（不 capped）、项目
        # false 关掉生效 —— 天花板语义对六键一体适用
        for key in ("git_push", "allow_downloads", "allow_hpc_submit",
                    "git_merge"):
            loaded = self._merge(None, {key: True})
            self.assertIs(loaded["config"][key], False)
            self.assertIn(key, loaded["capped"])
            loaded = self._merge(None, {key: False})
            self.assertIs(loaded["config"][key], False)
            self.assertNotIn(key, loaded["capped"])
        for key in ("allow_real_execution", "git_commit"):
            loaded = self._merge(None, {key: True})
            self.assertIs(loaded["config"][key], True)
            self.assertNotIn(key, loaded["capped"])
            loaded = self._merge(None, {key: False})
            self.assertIs(loaded["config"][key], False)
            self.assertEqual(loaded["sources"][key], "project")

    def test_ceiling_default_true_keys_never_widen(self):
        # 缺省 true 的天花板键（allow_real_execution / git_commit）：
        # 项目 true 是空操作（来源 project——项目值站住）、不 capped
        for key in ("allow_real_execution", "git_commit"):
            loaded = self._merge(None, {key: True})
            self.assertIs(loaded["config"][key], True)
            self.assertNotIn(key, loaded["capped"])
            self.assertEqual(loaded["sources"][key], "project")

    # final_review 地板八行表
    def test_floor_merge_table(self):
        for index, (user_value, project_value, effective, source,
                    is_capped) in enumerate(self.FLOOR_TABLE):
            with self.subTest(row=index):
                user_payload = ({"final_review": user_value}
                                if user_value is not None else None)
                project_payload = ({"final_review": project_value}
                                   if project_value is not None else None)
                loaded = self._merge(user_payload, project_payload)
                self.assertEqual(loaded["config"]["final_review"], effective)
                self.assertEqual(loaded["sources"]["final_review"], source)
                self.assertEqual("final_review" in loaded["capped"],
                                 is_capped, loaded["capped"])

    def test_floor_default_true_cannot_be_switched_off(self):
        # 用户级未设置（缺省 true）：项目文件把终审关不掉
        loaded = self._merge(None, {"final_review": False})
        self.assertIs(loaded["config"]["final_review"], True)
        self.assertIn("final_review", loaded["capped"])

    def test_assure_merge_table(self):
        for index, (user_value, project_value, effective, source,
                    is_capped) in enumerate(self.ASSURE_TABLE):
            with self.subTest(row=index):
                user_payload = ({"assure": user_value}
                                if user_value is not None else None)
                project_payload = ({"assure": project_value}
                                   if project_value is not None else None)
                loaded = self._merge(user_payload, project_payload)
                self.assertEqual(loaded["config"]["assure"], effective)
                self.assertEqual(loaded["sources"]["assure"], source)
                self.assertEqual("assure" in loaded["capped"], is_capped,
                                 loaded["capped"])

    def test_assure_project_invalid_value_still_raises(self):
        # 任一层写了非法 assure 档位 → 照写原始值、validate 如实报错
        # （与旧口径一致：错误点名 assure）
        with self.assertRaises(config.ConfigError) as ctx:
            self._merge(None, {"assure": "loose"})
        self.assertIn("assure", str(ctx.exception))
        with self.assertRaises(config.ConfigError) as ctx:
            self._merge({"assure": "loose"}, None)
        self.assertIn("assure", str(ctx.exception))

    def test_project_non_bool_authorization_value_still_raises(self):
        # 项目文件写了非布尔取值 → 照写原始值、validate 如实报错
        # （与旧口径一致，绝不静默吞掉非法形状）
        with self.assertRaises(config.ConfigError) as ctx:
            self._merge(None, {"git_push": 5})
        self.assertIn("git_push must be a boolean", str(ctx.exception))
        with self.assertRaises(config.ConfigError) as ctx:
            self._merge(None, {"final_review": "yes"})
        self.assertIn("final_review must be a boolean", str(ctx.exception))

    def test_malformed_user_bool_value_raises_with_and_without_project(self):
        # 用户级非布尔取值原样写入、validate 如实报错——项目文件的
        # 取值不参与合并（p0-config-ceiling 的掩盖缺口：布尔运算不得
        # 把 "no" / 1 / 0 / null / [] 与项目值合并成合法布尔）
        malformed = ("no", 1, 0, None, [])
        for key in (config.USER_CEILING_BOOL_KEYS
                    + config.USER_FLOOR_BOOL_KEYS):
            for user_value in malformed:
                for project_payload in (None,
                                        {key: True},
                                        {key: False}):
                    with self.subTest(key=key, user=user_value,
                                      project=project_payload):
                        with self.assertRaises(config.ConfigError) as ctx:
                            self._merge({key: user_value}, project_payload)
                        self.assertIn(key, str(ctx.exception))

    def test_valid_user_false_and_project_true_still_capped(self):
        # 布尔用户级取值照旧走天花板合并：false 基线 + 项目 true →
        # 生效 false、capped == ["git_push"]（p0-config-ceiling 口径
        # 不变，非布尔分支不改变布尔取值的结果）
        loaded = self._merge({"git_push": False}, {"git_push": True})
        self.assertIs(loaded["config"]["git_push"], False)
        self.assertEqual(loaded["sources"]["git_push"], "user")
        self.assertEqual(loaded["capped"], ["git_push"])

    def test_invalid_user_assure_level_not_masked_by_project(self):
        # 用户级非法 assure 档位：照写基线值、validate 如实报错——
        # 项目 strict 不得把非法用户档位掩盖掉（今天项目值会顶替写
        # 入、错误消失）
        with self.assertRaises(config.ConfigError) as ctx:
            self._merge({"assure": "tight"}, {"assure": "strict"})
        self.assertIn("assure", str(ctx.exception))

    def test_valid_strict_user_and_standard_project_still_capped(self):
        # 合法用户级 strict + 项目 standard → strict 站住（来源 user）、
        # 记 capped（p0-config-ceiling 口径不变）
        loaded = self._merge({"assure": "strict"}, {"assure": "standard"})
        self.assertEqual(loaded["config"]["assure"], "strict")
        self.assertEqual(loaded["sources"]["assure"], "user")
        self.assertEqual(loaded["capped"], ["assure"])

    def test_result_has_capped_key_and_shape(self):
        # 结果恰为 {"config", "sources", "capped"}；capped 常见情形为空
        loaded = self._merge(None, None)
        self.assertEqual(sorted(loaded), ["capped", "config", "sources"])
        self.assertEqual(loaded["capped"], [])
        # 多键 capped 升序
        loaded = self._merge({"assure": "strict"},
                             {"git_push": True, "git_merge": True,
                              "final_review": False, "assure": "standard"})
        self.assertEqual(
            loaded["capped"],
            ["assure", "final_review", "git_merge", "git_push"])

    def test_tightening_project_file_still_honored_and_not_capped(self):
        # 只收紧的项目文件照常生效（与旧口径一致）、capped 为空
        loaded = self._merge(
            {"git_commit": True, "final_review": False, "assure": "standard"},
            {"git_commit": False, "final_review": True, "assure": "strict",
             "allow_downloads": False})
        self.assertIs(loaded["config"]["git_commit"], False)
        self.assertIs(loaded["config"]["final_review"], True)
        self.assertEqual(loaded["config"]["assure"], "strict")
        self.assertIs(loaded["config"]["allow_downloads"], False)
        self.assertEqual(loaded["capped"], [])
        self.assertEqual(loaded["sources"]["git_commit"], "project")
        self.assertEqual(loaded["sources"]["final_review"], "project")
        self.assertEqual(loaded["sources"]["assure"], "project")

    def test_load_config_flat_side_mirrors_ceiling(self):
        # load_config 扁平侧镜像天花板：项目 true 抬不过 false 基线
        with tempfile.TemporaryDirectory() as home, \
                tempfile.TemporaryDirectory() as repo:
            _write_json(Path(repo) / ".glm-conductor" / "config.json",
                        {"git_push": True})
            loaded = config.load_config(
                repo, environ={"GLM_CONDUCTOR_HOME": home})
            self.assertIs(loaded["git_push"], False)

    def test_ordinary_keys_unaffected_by_ceiling_constants(self):
        # 普通键不受天花板常量影响：两层覆盖照旧、来源取最后写入层
        loaded = self._merge({"max_resumes": 4}, {"max_resumes": 2})
        self.assertEqual(loaded["config"]["max_resumes"], 2)
        self.assertEqual(loaded["sources"]["max_resumes"], "project")


class ExplicitNullAutoApproveTests(unittest.TestCase):
    """L1：auto_approve_workflow 的显式 null 一律 ConfigError（评审项
    L1——今日 None 被当作「未设置」；conductor config set 从不写 null，
    见 tests/test_cli.py 的 TestConfig）。"""

    def test_null_in_user_file_raises(self):
        with tempfile.TemporaryDirectory() as home, \
                tempfile.TemporaryDirectory() as repo:
            _write_json(Path(home) / "config.json",
                        {"auto_approve_workflow": None})
            with self.assertRaises(config.ConfigError) as ctx:
                config.load_config_with_sources(
                    repo, environ={"GLM_CONDUCTOR_HOME": home})
            message = str(ctx.exception)
            self.assertIn("auto_approve_workflow", message)
            self.assertIn(str(Path(home) / "config.json"), message)
            self.assertIn("None", message)

    def test_null_in_project_file_raises(self):
        with tempfile.TemporaryDirectory() as home, \
                tempfile.TemporaryDirectory() as repo:
            _write_json(Path(repo) / ".glm-conductor" / "config.json",
                        {"auto_approve_workflow": None})
            path_str = str(
                Path(repo) / ".glm-conductor" / "config.json")
            with self.assertRaises(config.ConfigError) as ctx:
                config.load_config_with_sources(
                    repo, environ={"GLM_CONDUCTOR_HOME": home})
            message = str(ctx.exception)
            self.assertIn("auto_approve_workflow", message)
            self.assertIn(path_str, message)
            self.assertIn("None", message)


class TrustedWorkspacesAbsolutePathsTests(unittest.TestCase):
    """L2：trusted_workspaces 条目必须是非空、无 NUL、非纯空白的绝对
    路径（评审项 L2）；错误文本点名索引与「non-empty absolute path」。"""

    def test_bad_items_rejected_with_absolute_path_error(self):
        for bad in ("", "   ", "a\x00b", "relative/path"):
            errors = config.validate_config(
                dict(config.DEFAULTS, trusted_workspaces=[bad]))
            self.assertTrue(
                any(item.startswith("trusted_workspaces[0]")
                    and "must be a non-empty absolute path" in item
                    for item in errors),
                (repr(bad), errors))

    def test_good_items_absolute_only(self):
        # 绝对路径的合法形态随平台："/repo" 在两边都是绝对路径；带盘符的
        # "C:/repo" 只有 Windows 的 ntpath.isabs 认
        native = os.path.abspath("repo")
        good = ([], ["/repo"], [native], ["/repo", native])
        if os.name == "nt":
            good = good + (["C:/repo"], ["/repo", "C:/repo"])
        for entries in good:
            with self.subTest(trusted_workspaces=entries):
                self.assertEqual(config.validate_config(
                    dict(config.DEFAULTS, trusted_workspaces=entries)), [])

    def test_load_level_relative_entry_raises(self):
        # 载入层同样拒绝：用户级文件写了相对路径条目 → ConfigError
        with tempfile.TemporaryDirectory() as home, \
                tempfile.TemporaryDirectory() as repo:
            _write_json(Path(home) / "config.json",
                        {"trusted_workspaces": ["relative/path"]})
            with self.assertRaises(config.ConfigError) as ctx:
                config.load_config_with_sources(
                    repo, environ={"GLM_CONDUCTOR_HOME": home})
            self.assertIn("trusted_workspaces", str(ctx.exception))


class ConfigFileSafetyTests(unittest.TestCase):
    """L2：merge_options 拒绝未知键；配置文件超 1 MiB 或含重复 JSON
    键 → ConfigError；max_parallel_workers ≤ 64、max_workflow_runs
    ≤ 1000。"""

    def test_merge_options_unknown_key_rejected(self):
        with self.assertRaises(config.ConfigError) as ctx:
            config.merge_options(dict(config.DEFAULTS), {"nope": 1})
        message = str(ctx.exception)
        self.assertIn("unknown config key(s) in overrides: nope", message)
        self.assertIn("worker_model", message)  # 合法键清单在列
        # 值为 None 的未知键同样拒绝（键本身不合法，与取值无关）
        with self.assertRaises(config.ConfigError):
            config.merge_options(dict(config.DEFAULTS), {"nope": None})

    def test_merge_options_all_known_keys_accepted(self):
        # start 传的全部覆盖键都在 DEFAULTS 内（接口回归：不误伤；
        # strict 与 final_review=False 的交叉约束不在此测）
        merged = config.merge_options(
            dict(config.DEFAULTS),
            {"assure": "strict", "worker_model": "provider/model",
             "max_resumes": 4, "auto_resume": False})
        self.assertEqual(merged["assure"], "strict")
        self.assertIs(merged["auto_resume"], False)
        # final_review 覆盖单独核（与 assure 交叉约束解耦）
        merged = config.merge_options(
            dict(config.DEFAULTS), {"final_review": False})
        self.assertIs(merged["final_review"], False)

    def test_duplicate_key_raises_naming_key_and_file(self):
        with tempfile.TemporaryDirectory() as home, \
                tempfile.TemporaryDirectory() as repo:
            for path in (Path(home) / "config.json",
                         Path(repo) / ".glm-conductor" / "config.json"):
                _write_text(path,
                            '{"max_resumes": 1, "max_resumes": 2}')
                path_str = str(path)
                with self.assertRaises(config.ConfigError) as ctx:
                    config.load_config_with_sources(
                        repo, environ={"GLM_CONDUCTOR_HOME": home})
                message = str(ctx.exception)
                self.assertIn("max_resumes", message)
                self.assertIn(path_str, message)
                self.assertIn("duplicate", message)
                path.unlink()

    def test_duplicate_key_in_nested_object_raises(self):
        # 嵌套层（peak_windows 的窗口对象）重复键同样拒绝
        with tempfile.TemporaryDirectory() as home, \
                tempfile.TemporaryDirectory() as repo:
            _write_text(
                Path(repo) / ".glm-conductor" / "config.json",
                '{"peak_days": [1], "peak_windows":'
                ' [{"00": "a", "00": "b", "11": "c"}]}')
            with self.assertRaises(config.ConfigError) as ctx:
                config.load_config_with_sources(
                    repo, environ={"GLM_CONDUCTOR_HOME": home})
            self.assertIn("duplicate", str(ctx.exception))

    def test_oversize_file_raises_naming_size(self):
        # > 1 MiB 的项目配置文件 → ConfigError（尺寸检查先于解析，
        # 内容不必是合法 JSON）
        with tempfile.TemporaryDirectory() as home, \
                tempfile.TemporaryDirectory() as repo:
            path = Path(repo) / ".glm-conductor" / "config.json"
            _write_text(path,
                        '{"max_resumes": 3, "pad": "' + "a" * (1024 * 1024)
                        + '"}')
            with self.assertRaises(config.ConfigError) as ctx:
                config.load_config_with_sources(
                    repo, environ={"GLM_CONDUCTOR_HOME": home})
            message = str(ctx.exception)
            self.assertIn(str(path), message)
            self.assertIn("1048576", message)  # 1 MiB 限额在列

    def test_budget_keys_upper_bounds(self):
        # 64 / 1000 合法，65 / 1001 报上限错误（None / < 1 的旧口径不变）
        self.assertEqual(config.validate_config(
            dict(config.DEFAULTS, max_parallel_workers=64)), [])
        self.assertEqual(config.validate_config(
            dict(config.DEFAULTS, max_workflow_runs=1000)), [])
        for key, cap in (("max_parallel_workers", 64),
                         ("max_workflow_runs", 1000)):
            errors = config.validate_config(
                dict(config.DEFAULTS, **{key: cap + 1}))
            self.assertEqual(errors,
                             ["%s must be at most %d" % (key, cap)])

    def test_budget_keys_upper_bounds_at_load_level(self):
        # 载入层同样拒绝：项目文件写了 65 / 1001 → ConfigError
        for key, cap in (("max_parallel_workers", 64),
                         ("max_workflow_runs", 1000)):
            with tempfile.TemporaryDirectory() as home, \
                    tempfile.TemporaryDirectory() as repo:
                _write_json(Path(repo) / ".glm-conductor" / "config.json",
                            {key: cap + 1})
                with self.assertRaises(config.ConfigError) as ctx:
                    config.load_config_with_sources(
                        repo, environ={"GLM_CONDUCTOR_HOME": home})
                self.assertIn(key, str(ctx.exception))


class SplitWorkerModelTests(unittest.TestCase):
    """split_worker_model 合法 / 非法形态。"""

    def test_legal_without_level(self):
        self.assertEqual(
            config.split_worker_model("zai/glm-4.6"),
            ("zai", "glm-4.6", None))

    def test_legal_with_max_level_and_colon_provider(self):
        self.assertEqual(
            config.split_worker_model(
                "account:bigmodel-individual-coding-plan/GLM-5.3-Flash$max"),
            ("account:bigmodel-individual-coding-plan", "GLM-5.3-Flash",
             "max"))

    def test_legal_with_low_level(self):
        self.assertEqual(
            config.split_worker_model("provider/model$low"),
            ("provider", "model", "low"))

    def test_illegal_no_slash(self):
        with self.assertRaises(config.ConfigError):
            config.split_worker_model("noslash")

    def test_illegal_whitespace(self):
        with self.assertRaises(config.ConfigError):
            config.split_worker_model("pro vider/model")

    def test_illegal_two_slashes(self):
        with self.assertRaises(config.ConfigError):
            config.split_worker_model("a//b")

    def test_illegal_empty_side(self):
        with self.assertRaises(config.ConfigError):
            config.split_worker_model("/model")
        with self.assertRaises(config.ConfigError):
            config.split_worker_model("model/")

    def test_illegal_unknown_level(self):
        with self.assertRaises(config.ConfigError):
            config.split_worker_model("provider/model$ultra")


class TrustListHelpersTests(unittest.TestCase):
    """canonical_workspace / is_trusted 信任清单助手。"""

    def test_canonical_workspace_normalizes_dot_segments(self):
        with tempfile.TemporaryDirectory() as repo:
            variant = os.path.join(repo, "sub", "..", ".")
            self.assertEqual(config.canonical_workspace(variant),
                             config.canonical_workspace(repo))

    @unittest.skipUnless(os.name == "nt",
                         "case-insensitive only on Windows")
    def test_canonical_case_insensitive_on_windows(self):
        with tempfile.TemporaryDirectory() as repo:
            self.assertEqual(
                config.canonical_workspace(str(repo).swapcase()),
                config.canonical_workspace(repo))

    def test_is_trusted_exact_match_true(self):
        with tempfile.TemporaryDirectory() as repo:
            cfg = dict(config.DEFAULTS,
                       trusted_workspaces=[str(repo)])
            self.assertTrue(config.is_trusted(cfg, str(repo)))

    def test_is_trusted_subdirectory_not_trusted(self):
        # 子目录路径不算信任（相等比较，无前缀匹配）
        with tempfile.TemporaryDirectory() as repo:
            cfg = dict(config.DEFAULTS,
                       trusted_workspaces=[str(repo)])
            self.assertFalse(config.is_trusted(
                cfg, os.path.join(str(repo), "child")))

    @unittest.skipUnless(os.name == "nt",
                         "case-insensitive only on Windows")
    def test_is_trusted_case_variant_on_windows(self):
        # 清单存的是路径原文；比较时现算规范形式
        with tempfile.TemporaryDirectory() as repo:
            cfg = dict(config.DEFAULTS,
                       trusted_workspaces=[str(repo).swapcase()])
            self.assertTrue(config.is_trusted(cfg, str(repo)))

    def test_is_trusted_empty_or_missing_list_false(self):
        # 清单为空恒 False；键缺失恒 False
        with tempfile.TemporaryDirectory() as repo:
            self.assertFalse(config.is_trusted(
                dict(config.DEFAULTS), str(repo)))
            self.assertFalse(config.is_trusted(
                {"worker_model": "provider/model"}, str(repo)))


class MergeOptionsTests(unittest.TestCase):
    """merge_options 的 None 忽略 / 覆盖 / 非法短路。"""

    def test_none_values_ignored(self):
        merged = config.merge_options(
            dict(config.DEFAULTS), {"assure": None, "max_resumes": None})
        self.assertEqual(merged, config.DEFAULTS)

    def test_non_none_overrides(self):
        merged = config.merge_options(
            dict(config.DEFAULTS),
            {"assure": "strict", "max_resumes": None})
        self.assertEqual(merged["assure"], "strict")
        self.assertEqual(merged["max_resumes"], 3)
        self.assertEqual(config.DEFAULTS["max_resumes"], 3)  # 入参不变

    def test_invalid_result_raises(self):
        with self.assertRaises(config.ConfigError):
            config.merge_options(dict(config.DEFAULTS), {"max_resumes": 99})

    def test_invalid_result_message_is_joined_errors(self):
        with self.assertRaises(config.ConfigError) as ctx:
            config.merge_options(dict(config.DEFAULTS),
                                 {"max_resumes": 99, "assure": "loose"})
        message = str(ctx.exception)
        self.assertIn("; ", message)
        self.assertIn("max_resumes", message)
        self.assertIn("assure", message)


class UserConfigPathTests(unittest.TestCase):
    """GLM_CONDUCTOR_HOME 生效与缺省回退。"""

    def test_env_home_override(self):
        with tempfile.TemporaryDirectory() as home:
            with mock.patch.dict(os.environ,
                                 {config.ENV_HOME: home}, clear=True):
                self.assertEqual(config.user_config_path(),
                                 Path(home) / "config.json")

    def test_env_home_empty_falls_back(self):
        # 空串等同未设置；保留其余环境（Windows expanduser 依赖
        # USERPROFILE/HOME 等变量，clear=True 全清会炸 expanduser）
        with mock.patch.dict(os.environ, {config.ENV_HOME: ""}):
            self.assertEqual(
                config.user_config_path(),
                Path("~/.glm-conductor/config.json").expanduser())

    def test_env_home_unset_falls_back(self):
        env = {key: value for key, value in os.environ.items()
               if key != config.ENV_HOME}
        with mock.patch.dict(os.environ, env, clear=True):
            self.assertEqual(
                config.user_config_path(),
                Path("~/.glm-conductor/config.json").expanduser())

    def test_project_config_path_shape(self):
        self.assertEqual(
            config.project_config_path("/repo"),
            Path("/repo") / ".glm-conductor" / "config.json")


if __name__ == "__main__":
    unittest.main()
