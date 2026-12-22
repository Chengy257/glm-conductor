#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""发布面卫生定向测试（退役机制删除后的引用完整性）。

覆盖下列卫生项的静态 / 完整性面（行为面归各域测试文件）：
  1. 已删除的退役机制文件引用完整性（carrier /
     workflow.submission / quota.report / runtime.commands 空包）：
     - 模块文件已删、import 级不可达（ModuleNotFoundError）；
     - 生产源零 import 残留（grep 级：import / from-import 两形态；
       目标模块名覆盖 carrier / submission / report /
       archive_legacy_tasks / validate_plugin——脚本侧退役文件无包
       路径，只能 grep 级把守；docstring 中的历史名词提及——非
       import——不在契约内）；
     - runtime 包全部子模块可独立 import（删除未留下悬空引用）。
  2. hooks.json 自述版本无关：description 不再携带本插件版本号
     （「GLM Conductor hooks」——自述随发布版本漂移会让每次发版产生无意义 diff），
     且 SessionStart + Stop + PermissionRequest 结构 / matcher /
     脚本指向 / 超时预算完好（版本无关不等于结构松绑）。
  3. quota/_http.py 异常分类源面：传输层 catch 元组含
     http.client.HTTPException（IncompleteRead / BadStatusLine 等
     响应层异常归 network），模块零裸 except:（「无裸异常泄漏」的
     静态锚；异常分类行为面归
     tests.test_quota_adapters.TestErrorClassification）。
  4. 不带托管 CI 的发布面：.github 下的 workflows 目录没有 workflow
     文件（推送不需要 workflow scope，GitHub 上不会自动运行任何
     东西）；两份 README 不带 CI 徽章、含冒烟命令；.ruff.toml 注释
     不指向已退役或已移除的 workflow。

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

# 已删除的退役运行时模块（包相对名 + 脚本侧退役文件名；含
# change_id 与 workflow/adapter 宿主适配层）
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
    """已退役机制（wake-carrier OS 载体 /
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
    """hooks.json description 为版本无关自述（「GLM Conductor hooks」形态），且钩子结构 / 脚本指向完好。"""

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
        # 自述头部不得钉本插件版本（会让每次发版都产生 description
        # diff）；头部前缀检查保持不变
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
                    # args[0] 恒为脚本路径；SessionStart 可携带
                    # ${CLAUDE_SESSION_ID} 会话见证模板参（恰 2）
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


# —— ⑥ 不带托管 CI 与发布面 ——

# 断言目标写成拼接形式（如 "ci" ".yml"）：本文件自身也在「交付文件
# 零 CI 引用」的检索范围内，连续字面量会让检索命中测试文件自身。


class NoHostedCiSurfaceTest(unittest.TestCase):
    """仓库不带托管 CI 的发布面：workflows 目录下没有 workflow 文件、
    .ruff.toml 注释不指向任何已退役 / 已移除的 workflow、两份 README
    含冒烟命令而不含 CI 徽章链接。"""

    @classmethod
    def setUpClass(cls):
        cls.ruff_text = (REPO_ROOT / ".ruff.toml").read_text(encoding="utf-8")
        cls.readme_texts = {
            "README.md": (REPO_ROOT / "README.md").read_text(encoding="utf-8"),
            "README.zh-CN.md": (REPO_ROOT / "README.zh-CN.md").read_text(
                encoding="utf-8"),
        }

    def test_no_workflow_files_ship(self):
        # 仓库不带 workflow 文件：workflows 目录不存在，或该目录递归
        # 之下没有任何文件
        workflows = REPO_ROOT / ".github" / "workflows"
        if not workflows.is_dir():
            return
        shipped = [str(path) for path in sorted(workflows.rglob("*"))
                   if path.is_file()]
        self.assertEqual(shipped, [],
                         "workflows 目录不应携带任何文件：%r" % shipped)

    def test_ruff_config_comment_points_at_no_workflow(self):
        # 两个已退役 / 已移除的 workflow 文件名都不出现在 .ruff.toml 里
        self.assertNotIn("validate" ".yml", self.ruff_text,
                         ".ruff.toml 注释仍指向已退役的 workflow")
        self.assertNotIn("ci" ".yml", self.ruff_text,
                         ".ruff.toml 注释仍指向已移除的 workflow")

    def test_readmes_carry_smoke_command_and_no_ci_badge(self):
        for name, text in sorted(self.readme_texts.items()):
            with self.subTest(readme=name):
                # `python` 不是插件的钩子与文档所用的解释器（hooks.json
                # 与文档统一写 `python3`）；Windows 上 `python` 可能不存在
                self.assertIn("python3 scripts/smoke_plugin_load.py", text,
                              "%s 缺冒烟命令" % name)
                self.assertNotIn("actions" "/workflows", text,
                                 "%s 仍含 CI 徽章链接" % name)


class WorkflowOnDemandDocsTest(unittest.TestCase):
    """按需工作流工具的文档面:两份 README 的环境要求、故障排查与架构文档
    都写到 /workflow 入口行与宿主设置键 dynamicWorkflowMode。"""

    ENTRY_LINE = "/workflow /glm-conductor <"

    def test_readmes_carry_the_workflow_entry_line(self):
        for name in ("README.md", "README.zh-CN.md"):
            text = (REPO_ROOT / name).read_text(encoding="utf-8")
            with self.subTest(doc=name):
                self.assertIn(self.ENTRY_LINE, text,
                              "%s 缺 /workflow 入口行" % name)
                self.assertIn("`dynamicWorkflowMode`", text,
                              "%s 缺宿主设置键" % name)

    def test_troubleshooting_explains_on_demand_workflows(self):
        text = (REPO_ROOT / "docs" / "troubleshooting.md").read_text(
            encoding="utf-8")
        self.assertIn(
            "## The reply asks for a message that starts with `/workflow`", text)
        self.assertIn('"dynamicWorkflowMode": "alwaysOn"', text)

    def test_architecture_states_the_host_fact(self):
        text = (REPO_ROOT / "docs" / "architecture.md").read_text(
            encoding="utf-8")
        self.assertIn("The workflow tools are not guaranteed to be in a session",
                      text)
        self.assertIn("/workflow /glm-conductor <request>", text)

    def test_docs_state_what_is_not_verified_live(self):
        # 证据级别必须写在给出操作步骤的地方:经 /workflow 到达的请求能否
        # 进入同一入口、在服务器上设置该键,都未在活体宿主上验证
        trouble = (REPO_ROOT / "docs" / "troubleshooting.md").read_text(
            encoding="utf-8")
        self.assertIn("has not been verified in a live session", trouble)
        self.assertIn("has not been exercised on a live host", trouble)
        arch = (REPO_ROOT / "docs" / "architecture.md").read_text(
            encoding="utf-8")
        self.assertIn("Not verified on a live host", arch)
        readme = (REPO_ROOT / "README.md").read_text(encoding="utf-8")
        self.assertIn("has not been verified in a live session yet", readme)
        readme_zh = (REPO_ROOT / "README.zh-CN.md").read_text(
            encoding="utf-8")
        self.assertNotIn("默认就是这样", readme_zh)
        # 中文版 README 的证据级别句与禁用情形同样钉住;首次请求的恢复步骤
        # (重发 /glm-conductor <请求>)和"活体所见/代码所读"的分开表述也钉住
        self.assertIn("尚未在真实会话里验证", readme_zh)
        self.assertIn("也可能把它们整个关掉", readme_zh)
        self.assertIn("no line would help", readme)
        self.assertIn(
            "Read in the host's 4.2.1 code: the registration of the tools", arch)
        self.assertIn("send `/glm-conductor <your request>` again", trouble)

class ContinuityDocsTest(unittest.TestCase):
    """续跑计时器默认且强制：两份 README 的功能条目、配置表与命令表，排障
    文档的拒绝行，架构文档的模块与规则都写到；四份文档里每张表的每一行
    未转义竖线数与表头一致（未转义的竖线会让渲染器丢掉整格）。"""

    DOCS = ("README.md", "README.zh-CN.md", "docs/architecture.md",
            "docs/troubleshooting.md")

    def test_readmes_carry_the_timer_feature_and_config(self):
        for name, feature, counted, waiver, carrier_off in (
                ("README.md", "A resume timer by default, enforced",
                 "hands the main session work",
                 "both let the task through and say so",
                 "set `verify_carrier` to `false`"),
                ("README.zh-CN.md", "续跑计时器是默认项，且强制执行",
                 "给主会话派了活",
                 "两者都放行并说明原因",
                 "把 `verify_carrier` 设为 `false`")):
            text = (REPO_ROOT / name).read_text(encoding="utf-8")
            with self.subTest(doc=name):
                self.assertIn(feature, text)
                self.assertIn("`verify_carrier`", text)
                self.assertIn("wake --pre-task", text)
                self.assertIn(counted, text)
                self.assertIn(waiver, text)
                self.assertIn(carrier_off, text)

    def test_troubleshooting_explains_the_timer_refusals(self):
        text = (REPO_ROOT / "docs" / "troubleshooting.md").read_text(
            encoding="utf-8")
        self.assertIn(
            "`reserve` refused: the task has no resume timer armed", text)
        self.assertIn("no process carrying the carrier", text)
        self.assertIn(
            "the turn is held: work outstanding and no resume timer armed",
            text)
        self.assertIn("a task without a timer gets its own", text)
        self.assertIn(
            "holds the turn until a new timer is armed, while a timer can "
            "still be planned", text)

        self.assertIn(
            "once the reviewer's completion or failure notice has arrived", text)

    def test_readmes_state_what_a_continue_counts(self):
        # 「手动继续不计」只对等待中的任务成立：进行中的任务跑不带载体的
        # --resume 会像唤醒一样计数——两份 README 的配置行都按这个口径写
        self.assertIn(
            "a resume counts only when it hands the main session work; a "
            "continue that brings a waiting task back never does",
            (REPO_ROOT / "README.md").read_text(encoding="utf-8"))
        self.assertIn(
            "只有给主会话派了活的续跑才计一次；把等待中的任务续起来不计",
            (REPO_ROOT / "README.zh-CN.md").read_text(encoding="utf-8"))
        # 命令表的 wake 行与特性条目按同一个规则写：给主会话派了活才计数——
        # 任务计时器的唤醒行，或对进行中的任务不带载体的 --resume
        for anchor in ("a resume counts only when it hands the main session work",
                       "the task's timer's wake line, or `--resume` without "
                       "`--carrier` on an active task",
                       "only the timer the task armed can book a wake",
                       "a wake counts as a resume only when it hands the "
                       "main session work"):
            with self.subTest(anchor=anchor):
                self.assertIn(
                    anchor,
                    (REPO_ROOT / "README.md").read_text(encoding="utf-8"))
        for anchor in ("只有给主会话派了活的续跑才计一次",
                       "只有任务自己武装的计时器才能记一次唤醒",
                       "唤醒只有真的给主会话派了活才算一次续跑",
                       "任务计时器的唤醒行，或对进行中的任务不带 "
                       "`--carrier` 的 `--resume`"):
            with self.subTest(anchor=anchor):
                self.assertIn(
                    anchor,
                    (REPO_ROOT / "README.zh-CN.md").read_text(
                        encoding="utf-8"))
        # 被终审否掉的旧说法不许回来：续跑不再只认任务武装的载体
        for retired in ("a resume counts only when the carrier the task armed",
                        "only the timer the task armed counts, and only a wake",
                        "only a wake that hands the main session work counts;"):
            with self.subTest(retired=retired):
                self.assertNotIn(
                    retired,
                    (REPO_ROOT / "README.md").read_text(encoding="utf-8"))
        for retired in ("只有任务武装的载体唤醒时",
                        "只有任务自己武装的计时器才计入",
                        "只有唤醒给主会话派了活才计一次"):
            with self.subTest(retired=retired):
                self.assertNotIn(
                    retired,
                    (REPO_ROOT / "README.zh-CN.md").read_text(
                        encoding="utf-8"))

    def test_architecture_states_the_enforcement(self):
        text = (REPO_ROOT / "docs" / "architecture.md").read_text(
            encoding="utf-8")
        for anchor in ("`continuity.py`", "`timer_probe.py`", "`wake_patrol`",
                       "closed vocabulary of thirteen events",
                       "dispatches nothing and ends no turn",
                       "not exercised on a live host",
                       "takes that timer over; from then on the same line",
                       "A manual task asks none of this",
                       "judges by the ledger",
                       "while a timer can still be planned",
                       "`record_wake_resumed`"):
            with self.subTest(anchor=anchor):
                self.assertIn(anchor, text)

    def test_document_tables_are_well_formed(self):
        # 未转义竖线 = 前面不是反斜杠的竖线；表格 = 连续以 | 开头的行
        for name in self.DOCS:
            lines = (REPO_ROOT / name).read_text(
                encoding="utf-8").splitlines()
            header = None
            tables = 0
            for number, line in enumerate(lines, 1):
                if not line.startswith("|"):
                    header = None
                    continue
                pipes = len(re.findall(r"(?<!\\)\|", line))
                if header is None:
                    header, tables = pipes, tables + 1
                    continue
                self.assertEqual(
                    pipes, header,
                    "%s:%d has %d unescaped pipes, its header has %d"
                    % (name, number, pipes, header))
            with self.subTest(doc=name):
                self.assertGreater(tables, 0)


if __name__ == "__main__":
    unittest.main()
