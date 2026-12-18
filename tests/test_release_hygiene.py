#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""发布面卫生定向测试（v3 P1-E 改写：退役机制删除后的引用完整性）。

覆盖下列卫生项的静态 / 完整性面（行为面归各域测试文件）：
  1. v3 P1-E §1 删除的退役机制文件引用完整性（carrier /
     workflow.submission / quota.report / runtime.commands 空包）：
     - 模块文件已删、import 级不可达（ModuleNotFoundError）；
     - 生产源零 import 残留（grep 级：import / from-import 两形态；
       目标模块名覆盖 carrier / submission / report /
       archive_legacy_tasks / validate_plugin——脚本侧退役文件无包
       路径，只能 grep 级把守；docstring 中的历史名词提及——非
       import——不在契约内）；
     - runtime 包全部子模块可独立 import（删除未留下悬空引用）。
  2. hooks.json 自述版本无关：description 不再携带本插件版本号
     （「GLM Conductor hooks」，非历史形态「GLM Conductor v2.4
     hooks」——自述随发布版本漂移会让每次发版产生无意义 diff），
     且 SessionStart + Stop + PermissionRequest 结构 / matcher /
     脚本指向 / 超时预算完好（版本无关不等于结构松绑）。
  3. quota/_http.py 异常分类源面：传输层 catch 元组含
     http.client.HTTPException（IncompleteRead / BadStatusLine 等
     响应层异常归 network），模块零裸 except:（「无裸异常泄漏」的
     静态锚；异常分类行为面归
     tests.test_quota_adapters.TestErrorClassification）。
  4. CI 与发布面：恢复的 .github/workflows/ci.yml 文本锚（仓库零第三方
     依赖、标准库无 YAML 解析器，故用文本断言）；.ruff.toml 注释不再
     指向已退役的 validate.yml；两份 README 均含 CI 徽章与冒烟命令。

零网络纪律：纯文件 / AST / importlib 断言，零网络、零盘面写入。
仅 Python 3 标准库。

运行：
    cd <repo_root> && PYTHONUTF8=1 python3 -m unittest tests.test_release_hygiene -v
"""

import ast
import importlib
import json
import pathlib
import re
import sys
import unittest

PLUGIN_ROOT = (pathlib.Path(__file__).resolve().parents[1]
               / "plugins" / "glm-conductor")
if str(PLUGIN_ROOT) not in sys.path:
    sys.path.insert(0, str(PLUGIN_ROOT))

REPO_ROOT = pathlib.Path(__file__).resolve().parents[1]


def production_sources():
    """生产源清单：插件树全部 .py + 两份插件清单（marketplace /
    plugin.json——manifest 内嵌脚本路径若有 import 残留同样违规）。"""
    paths = list(PLUGIN_ROOT.rglob("*.py"))
    for manifest in (REPO_ROOT / "marketplace.json",
                     PLUGIN_ROOT / ".zcode-plugin" / "plugin.json"):
        if manifest.exists():
            paths.append(manifest)
    return [p for p in paths if "__pycache__" not in p.parts]


# —— ① 退役机制删除后的引用完整性 ——

# v3 P1-E §1 删除的运行时模块（包相对名 + 脚本侧退役文件名）；v3.2
# 起再补入 change_id（交付身份改走 Git 事实清单）与 workflow/adapter
# （宿主适配层退役）
RETIRED_RUNTIME_MODULES = (
    "runtime.carrier",
    "runtime.workflow.submission",
    "runtime.quota.report",
    "runtime.commands",
    "runtime.change_id",
    "runtime.workflow.adapter",
)
# 生产源零 import 残留的退役模块名（脚本侧退役文件无包路径，同名
# grep 级把守）
RETIRED_MODULE_NAMES = ("carrier", "submission", "report",
                        "archive_legacy_tasks", "validate_plugin")


class RetiredModulesReferenceIntegrityTest(unittest.TestCase):
    """v3 P1-E §1 删除的退役机制（wake-carrier OS 载体 /
    workflow 提交模型选型 / quota 只读诊断 / runtime.commands 空包 /
    两个退役脚本）删除后：零文件、零可达、零 import 残留、包完整性
    不破。"""

    def test_module_files_deleted(self):
        for module in RETIRED_RUNTIME_MODULES:
            rel = module.replace(".", "/") + ".py"
            with self.subTest(module=module):
                self.assertFalse(
                    (PLUGIN_ROOT / rel).exists(),
                    "%s.py 应已删除（v3 P1-E 退役）" % rel)
        # runtime.commands 空包整个消失（__init__.py 一并删除）
        self.assertFalse(
            (PLUGIN_ROOT / "runtime" / "commands").exists(),
            "runtime/commands 空包应已删除")

    def test_import_level_unreachable(self):
        for module in RETIRED_RUNTIME_MODULES:
            with self.subTest(module=module):
                try:
                    importlib.import_module(module)
                except ModuleNotFoundError:
                    pass  # 预期：模块已删，import 级不可达
                else:
                    self.fail(
                        "%s 仍可 import——删除不完整" % module)

    def test_no_import_residue_in_production_source(self):
        # grep 级断言：生产源零退役模块 import 残留（三种形态：
        # import x.<name> / from…<name>…import / from…import
        # …<name>）。docstring / 注释里的历史名词提及不是 import，
        # 不在本断言契约内。
        offenders = []
        for path in production_sources():
            text = path.read_text(encoding="utf-8")
            for name in RETIRED_MODULE_NAMES:
                import_pattern = re.compile(
                    r"^\s*(?:import\s+\S*%s"
                    r"|from\s+[\w.]*%s[\w.]*\s+import"
                    r"|from\s+[\w.]+\s+import\s+[^#\n]*\b%s\b)"
                    % (name, name, name),
                    re.MULTILINE)
                if import_pattern.search(text):
                    offenders.append("%s (%s)" % (path, name))
        self.assertEqual(offenders, [],
                         "生产源存在退役模块 import 残留：%r" % offenders)

    def test_runtime_package_fully_importable(self):
        # 完整性面：runtime 包全部子模块（含 quota 适配器 / workflow
        # 编译器）可独立 import——删除未留下悬空引用
        package_root = PLUGIN_ROOT / "runtime"
        checked = 0
        for path in sorted(package_root.rglob("*.py")):
            if "__pycache__" in path.parts:
                continue
            rel = path.relative_to(PLUGIN_ROOT).with_suffix("")
            module = ".".join(rel.parts)
            with self.subTest(module=module):
                importlib.import_module(module)
            checked += 1
        self.assertGreaterEqual(checked, 20,
                                "runtime 包模块数异常（解析锚失效）")


# —— ⑤ hooks.json 版本无关 ——

class HooksJsonVersionAgnosticTest(unittest.TestCase):
    """hooks.json description 去自版本表述（「GLM Conductor v2.4
    hooks」→「GLM Conductor hooks」），且钩子结构 / 脚本指向完好。"""

    @classmethod
    def setUpClass(cls):
        cls.hooks_path = PLUGIN_ROOT / "hooks" / "hooks.json"
        with open(str(cls.hooks_path), encoding="utf-8") as fh:
            cls.config = json.load(fh)

    def test_description_is_version_agnostic(self):
        description = self.config.get("description", "")
        self.assertTrue(description.startswith("GLM Conductor hooks"),
                        "description 应回到版本无关自述：%r"
                        % description[:60])
        # 自述头部不得钉本插件版本（历史形态 "GLM Conductor v2.4 hooks"
        # 会让每次发版都产生 description diff）；description 后段曾有的
        # 历史退役注（v2.3 enforcement hooks retired）已在 v2.6.1 B4
        # 配置清理中随英文重写移除，头部前缀检查保持不变
        self.assertNotRegex(description, r"^GLM Conductor v[\d.]+")

    def test_hook_event_surface_intact(self):
        hooks = self.config.get("hooks")
        self.assertIsInstance(hooks, dict)
        self.assertEqual(
            set(hooks), {"SessionStart", "Stop", "PermissionRequest"})
        for event in ("SessionStart", "Stop", "PermissionRequest"):
            entries = hooks[event]
            self.assertIsInstance(entries, list)
            self.assertTrue(entries, "%s 为空数组" % event)
        self.assertEqual(hooks["SessionStart"][0].get("matcher"),
                         "startup|resume|clear|compact")

    def test_hook_scripts_referenced_and_present(self):
        scripts = []
        for event in ("SessionStart", "Stop", "PermissionRequest"):
            for entry in self.config["hooks"][event]:
                for hook in entry["hooks"]:
                    self.assertEqual(hook["type"], "process")
                    self.assertEqual(hook["command"], "python3")
                    self.assertLessEqual(int(hook["timeoutMs"]), 5000)
                    # args[0] 恒为脚本路径；SessionStart 自 v2.7.0 W1
                    # 起可携带 ${CLAUDE_SESSION_ID} 会话见证模板参（恰 2）
                    if event == "SessionStart":
                        self.assertEqual(
                            hook["args"],
                            ["${ZCODE_PLUGIN_ROOT}/hooks/session_start.py",
                             "${CLAUDE_SESSION_ID}"])
                    else:
                        self.assertEqual(len(hook["args"]), 1)
                    scripts.append(hook["args"][0])
        self.assertEqual(
            scripts,
            ["${ZCODE_PLUGIN_ROOT}/hooks/session_start.py",
             "${ZCODE_PLUGIN_ROOT}/hooks/stop_gate.py",
             "${ZCODE_PLUGIN_ROOT}/hooks/permission_request_workflow.py"])
        for name in ("session_start.py", "stop_gate.py",
                     "permission_request_workflow.py"):
            self.assertTrue((PLUGIN_ROOT / "hooks" / name).exists(),
                            "钩子脚本缺失：%s" % name)


# —— ③ _http.py 异常分类源面 ——

class HttpExceptionSourceContractTest(unittest.TestCase):
    """_http.py 传输层异常分类的源面锚（行为面归
    tests.test_quota_adapters.TestErrorClassification：HTTPException
    家族 → network kind 的端到端断言已在彼处）。"""

    @classmethod
    def setUpClass(cls):
        path = PLUGIN_ROOT / "runtime" / "quota" / "_http.py"
        cls.source = path.read_text(encoding="utf-8")
        cls.tree = ast.parse(cls.source)

    def test_transport_catch_tuple_includes_http_client_exceptions(self):
        # 响应层异常（IncompleteRead / BadStatusLine 等 HTTPException
        # 子类）与 URLError 家族同归 network——catch 元组与 import
        # 必须在源面在场
        self.assertIn("import http.client", self.source)
        self.assertIn("http.client.HTTPException", self.source)

    def test_no_bare_except_clauses(self):
        # 「无裸异常泄漏」静态面：全模块零裸 except:（无绑定类型的
        # ExceptHandler）——传输层任何异常都必须经分类元组归入
        # QuotaProviderError 的明确 kind
        bare = [node.lineno for node in ast.walk(self.tree)
                if isinstance(node, ast.ExceptHandler)
                and node.type is None]
        self.assertEqual(bare, [],
                         "_http.py 出现裸 except:（行 %r）" % bare)


# —— ⑥ CI workflow 与发布面 ——

# 恢复的最小 CI 应有的文本锚（标准库无 YAML 解析器，故用文本断言；
# 锚覆盖矩阵三条环境、Python 版本键、ruff 版本、冒烟脚本、unittest
# discover 与 UTF-8 模式环境变量）
CI_WORKFLOW_ANCHORS = (
    "ubuntu-22.04",
    "ubuntu-latest",
    "windows-2022",
    "python-version",
    "ruff==0.4.4",
    "scripts/smoke_plugin_load.py",
    "unittest discover",
    "PYTHONUTF8",
)
# 顶部 CI 徽章 URL（两个语言版本同一徽章、同一 workflow 链接）
CI_BADGE_URL = ("https://github.com/Chengy257/glm-conductor"
                "/actions/workflows/ci.yml/badge.svg")


class CiWorkflowSurfaceTest(unittest.TestCase):
    """恢复的最小 CI 与发布面：ci.yml 文本锚、.ruff.toml 注释指向、
    两份 README 的 CI 徽章与冒烟命令。"""

    @classmethod
    def setUpClass(cls):
        cls.ci_path = REPO_ROOT / ".github" / "workflows" / "ci.yml"
        cls.ci_text = (cls.ci_path.read_text(encoding="utf-8")
                       if cls.ci_path.exists() else "")
        cls.ruff_text = (REPO_ROOT / ".ruff.toml").read_text(encoding="utf-8")
        cls.readme_texts = {
            "README.md": (REPO_ROOT / "README.md").read_text(encoding="utf-8"),
            "README.zh-CN.md": (REPO_ROOT / "README.zh-CN.md").read_text(
                encoding="utf-8"),
        }

    def test_ci_workflow_exists_with_required_anchors(self):
        self.assertTrue(self.ci_path.exists(),
                        ".github/workflows/ci.yml 应存在")
        for anchor in CI_WORKFLOW_ANCHORS:
            with self.subTest(anchor=anchor):
                self.assertIn(anchor, self.ci_text,
                              "ci.yml 缺少锚：%r" % anchor)

    def test_ruff_config_comment_points_at_ci(self):
        # 历史注释指向的 validate.yml 已随 v3 退役，注释应指向现行 ci.yml
        self.assertNotIn("validate.yml", self.ruff_text,
                         ".ruff.toml 注释仍指向已退役的 validate.yml")

    def test_readmes_carry_ci_badge_and_smoke_command(self):
        for name, text in sorted(self.readme_texts.items()):
            with self.subTest(readme=name):
                self.assertIn(CI_BADGE_URL, text,
                              "%s 缺 CI 徽章" % name)
                self.assertIn("python scripts/smoke_plugin_load.py", text,
                              "%s 缺冒烟命令" % name)


if __name__ == "__main__":
    unittest.main()
