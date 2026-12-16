#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""runtime.config 单元测试（v3 P1-A）。

运行：
    cd <repo_root> && PYTHONUTF8=1 python3 -m unittest tests.test_config -v

全部离线（零网络、零真实账本）：测试配置文件全部落在
tempfile.TemporaryDirectory scratch 目录；GLM_CONDUCTOR_HOME 注入
scratch，绝不读真实 ~/.glm-conductor/。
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
        # v3 P1-C：免确认模式缺省 "all"，合法取值恰三值字符串
        self.assertEqual(config.DEFAULTS["auto_approve_workflow"], "all")
        self.assertEqual(config.AUTO_APPROVE_MODES, ("off", "path", "all"))
        self.assertEqual(config.EDITABLE_KEYS, tuple(sorted(config.DEFAULTS)))

    def test_auto_approve_modes_accepted(self):
        for mode in ("off", "path", "all"):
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
