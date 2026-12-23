#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""runtime.work_unit 可选块字段（label / gate / max_attempts）单元测试。

仅 Python 3 标准库（unittest），零第三方依赖、零磁盘 I/O。

覆盖：
    - NODE_OPTIONAL_KEYS 含三个新键；
    - new_node：给出时写入、None 时不写键、gate 复制为新 list、
      非法形状抛 TypeError / ValueError；
    - validate_node：label 非空字符串、gate 数组长度 ≥ 1 且项全为
      非空字符串、max_attempts 整数（bool 不算）1..5；错误前缀
      node.<字段名> 且聚合不短路；
    - validate_node 的 id 格式闸：id 必须匹配
      ^[A-Za-z0-9][A-Za-z0-9-]*\\Z（与 runtime.state 的 task_id 同一
      格式、同一写法的错误消息），编译器据其派生无歧义变量名；
    - validate_node 的 ownership scope 仓库相对规则：parent-directory
      路径段（路径段恰为 ".."，反斜杠写法归一为 "/" 后同判）与
      NUL 字节报错、各有专属消息；a/..b/c.py 等非 ".." 段不受影响，
      绝对路径 / 空数组 / 空串照旧报错。

基础形状（必填四元组 + 可选数组）的既有覆盖在 tests/test_static_node.py，
本文件不重复。运行：
    cd <repo_root> && python3 -m unittest tests.test_work_unit -v
"""

import sys, unittest
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "plugins" / "glm-conductor"))
from runtime import work_unit
from runtime.workflow import compiler


# —— 测试夹具 ——

TASK_CONTEXT = {
    "task_ref": "T-WU-001",
    "goal": "同步 v3.0 新增块字段",
    "repository": "glm-conductor",
}


def base_node():
    """构造一个只含必填字段 + ownership 的最小合法节点 dict。"""
    return work_unit.new_node("n1", "目标", ownership=("src/**",))


# —— new_node：新字段构造 ——

class NewNodeBlockFieldsTest(unittest.TestCase):
    """new_node 三个新关键字参数：写入 / 缺省不写 / 复制 / 非法形状。"""

    def test_optional_keys_registered(self):
        """NODE_OPTIONAL_KEYS 含 label / gate / max_attempts。"""
        for key in ("label", "gate", "max_attempts"):
            self.assertIn(key, work_unit.NODE_OPTIONAL_KEYS)

    def test_unset_fields_not_written(self):
        """None 缺省：三个新键都不写入返回 dict。"""
        node = base_node()
        self.assertNotIn("label", node)
        self.assertNotIn("gate", node)
        self.assertNotIn("max_attempts", node)

    def test_fields_written_when_given(self):
        """给出时写入：label / gate / max_attempts 全落 dict，gate
        归一为 list。"""
        node = work_unit.new_node(
            "n1", "目标", ownership=("src/**",),
            label="认证门面", gate=("npm", "test"), max_attempts=3)
        self.assertEqual(node["label"], "认证门面")
        self.assertEqual(node["gate"], ["npm", "test"])
        self.assertEqual(node["max_attempts"], 3)
        self.assertIsInstance(node["gate"], list)

    def test_gate_copied_not_aliased(self):
        """gate 入参复制为新的 list：调用方后续修改不影响节点。"""
        gate = ["npm", "test"]
        node = work_unit.new_node("n1", "目标", ownership=("src/**",),
                                  gate=gate)
        gate.append("evil")
        self.assertEqual(node["gate"], ["npm", "test"])

    def test_bad_shapes_raise(self):
        """非法形状：label 非 str / 空串，gate 非 list / 空项，
        max_attempts 非 int / bool / 越界。"""
        with self.assertRaises(TypeError):
            work_unit.new_node("n1", "目标", ownership=("src/**",),
                               label=7)
        with self.assertRaises(ValueError):
            work_unit.new_node("n1", "目标", ownership=("src/**",),
                               label="")
        with self.assertRaises(TypeError):
            work_unit.new_node("n1", "目标", ownership=("src/**",),
                               gate="npm")
        with self.assertRaises(ValueError):
            work_unit.new_node("n1", "目标", ownership=("src/**",),
                               gate=("npm", ""))
        with self.assertRaises(TypeError):
            work_unit.new_node("n1", "目标", ownership=("src/**",),
                               max_attempts="3")
        with self.assertRaises(TypeError):
            work_unit.new_node("n1", "目标", ownership=("src/**",),
                               max_attempts=True)
        with self.assertRaises(ValueError):
            work_unit.new_node("n1", "目标", ownership=("src/**",),
                               max_attempts=0)
        with self.assertRaises(ValueError):
            work_unit.new_node("n1", "目标", ownership=("src/**",),
                               max_attempts=6)


# —— validate_node：id 格式闸 ——

class ValidateNodeIdFormatTest(unittest.TestCase):
    """id 必须匹配 ^[A-Za-z0-9][A-Za-z0-9-]*\\Z（与 task_id 同一格式规则、
    同一写法的错误消息）。"""

    def raw_node(self, node_id):
        """指定 id 的最小节点 dict（绕过 new_node，直接打 validate_node）。"""
        return {"id": node_id, "objective": "目标", "depends_on": [],
                "ownership": ["src/**"]}

    def test_conforming_ids_zero_errors(self):
        """字母 / 数字开头、只含字母数字与 "-" 的 id 合法。"""
        for node_id in ("n1", "a", "9x", "a-b", "A9-x", "impl-auth-2"):
            with self.subTest(node_id=node_id):
                self.assertEqual(
                    work_unit.validate_node(self.raw_node(node_id)), [])

    def test_underscore_id_rejected(self):
        """下划线 id 报格式错误（与 a-b 派生变量名的旧冲突面在此根除）。"""
        errors = work_unit.validate_node(self.raw_node("a_b"))
        self.assertEqual(
            errors,
            [work_unit.NODE_ID_FORMAT_MESSAGE_TEMPLATE % "a_b"])

    def test_leading_hyphen_and_symbol_ids_rejected(self):
        """连字符开头 / 含点 / 含空格 / 含斜杠 / 尾随换行 → 格式错误。"""
        for node_id in ("-a", "a.b", "a b", "a/b", "a.b-c", "节点", "a\n"):
            with self.subTest(node_id=node_id):
                errors = work_unit.validate_node(self.raw_node(node_id))
                self.assertIn(
                    work_unit.NODE_ID_FORMAT_MESSAGE_TEMPLATE % node_id,
                    errors)

    def test_non_string_id_keeps_shape_message(self):
        """非字符串 id 仍报形状错误（node.id must be a non-empty string）。"""
        errors = work_unit.validate_node(self.raw_node(7))
        self.assertIn("node.id must be a non-empty string", errors)

    def test_id_format_error_aggregates_with_other_errors(self):
        """id 格式错误与其它字段错误聚合（不短路）。"""
        node = self.raw_node("a_b")
        node["objective"] = ""
        errors = work_unit.validate_node(node)
        self.assertTrue(
            any(e.startswith("node.id") for e in errors))
        self.assertIn("node.objective must be a non-empty string", errors)

    def test_invalid_id_rejected_at_compile(self):
        """格式非法的 id → 编译器 WorkflowCompileError（validate_node 聚合）。"""
        node = self.raw_node("a_b")
        with self.assertRaises(compiler.WorkflowCompileError) as caught:
            compiler.compile_workflow([node], TASK_CONTEXT)
        self.assertIn("node.id", str(caught.exception))


# —— validate_node：新字段规则 ——

class ValidateLabelTest(unittest.TestCase):
    """label：存在时必须是非空字符串（错误前缀 node.label）。"""

    def test_valid_label_zero_errors(self):
        """合法 label 零错误。"""
        node = base_node()
        node["label"] = "认证门面"
        self.assertEqual(work_unit.validate_node(node), [])

    def test_empty_label_rejected(self):
        """空串 label 报 node.label 错误。"""
        node = base_node()
        node["label"] = ""
        self.assertIn("node.label must be a non-empty string",
                      work_unit.validate_node(node))

    def test_non_string_label_rejected(self):
        """非字符串 label 报 node.label 错误。"""
        node = base_node()
        node["label"] = 7
        self.assertIn("node.label must be a non-empty string",
                      work_unit.validate_node(node))


class ValidateGateTest(unittest.TestCase):
    """gate：数组、长度 ≥ 1、每项非空字符串（错误前缀 node.gate）。"""

    def test_valid_gate_zero_errors(self):
        """合法 gate 零错误。"""
        node = base_node()
        node["gate"] = ["npm", "test"]
        self.assertEqual(work_unit.validate_node(node), [])

    def test_non_array_gate_rejected(self):
        """非数组 gate 报 node.gate must be an array。"""
        node = base_node()
        node["gate"] = "npm test"
        self.assertIn("node.gate must be an array",
                      work_unit.validate_node(node))

    def test_empty_gate_rejected(self):
        """空数组 gate 报 node.gate must not be an empty array。"""
        node = base_node()
        node["gate"] = []
        self.assertIn("node.gate must not be an empty array",
                      work_unit.validate_node(node))

    def test_non_string_item_rejected(self):
        """非字符串项报 node.gate[i]。"""
        node = base_node()
        node["gate"] = ["npm", 7]
        self.assertIn("node.gate[1] must be a non-empty string",
                      work_unit.validate_node(node))


class ValidateMaxAttemptsTest(unittest.TestCase):
    """max_attempts：整数（bool 不算）、1..5（错误前缀 node.max_attempts）。"""

    def test_valid_values_zero_errors(self):
        """1 与 5 边界值合法。"""
        node = base_node()
        node["max_attempts"] = 1
        self.assertEqual(work_unit.validate_node(node), [])
        node["max_attempts"] = 5
        self.assertEqual(work_unit.validate_node(node), [])

    def test_bool_rejected(self):
        """bool 不算整数（True/False → 错误）。"""
        node = base_node()
        node["max_attempts"] = True
        self.assertIn(
            "node.max_attempts must be an integer between 1 and 5",
            work_unit.validate_node(node))

    def test_zero_and_six_rejected(self):
        """0 与 6 越界报错。"""
        node = base_node()
        node["max_attempts"] = 0
        self.assertIn(
            "node.max_attempts must be an integer between 1 and 5",
            work_unit.validate_node(node))
        node["max_attempts"] = 6
        self.assertIn(
            "node.max_attempts must be an integer between 1 and 5",
            work_unit.validate_node(node))


# —— validate_node：ownership scope 仓库相对规则 ——

class ValidateOwnershipScopeTest(unittest.TestCase):
    """ownership scope 的仓库相对规则（评审 H7）：parent-directory 路径段
    与 NUL 字节报错、各有专属消息，聚合不短路；非 ".." 段不受影响。"""

    def ownership_node(self, *scopes):
        """给定 scope 的最小节点 dict（直接打 validate_node）。"""
        return {"id": "n1", "objective": "目标", "depends_on": [],
                "ownership": list(scopes)}

    def test_parent_directory_segments_rejected(self):
        """parent-directory 路径段拒绝：../outside.py（前导段）、
        a/../../outside.py（中间段 + 尾段）、"..\\outside.py"（反斜杠
        形式归一后同判）。"""
        for scope in ("../outside.py", "a/../../outside.py",
                      "..\\outside.py"):
            with self.subTest(scope=scope):
                errors = work_unit.validate_node(self.ownership_node(scope))
                self.assertIn(
                    "node.ownership[0] must be a repo-relative path, got a "
                    "parent-directory segment in %r" % scope, errors)

    def test_dot_dot_lookalikes_pass(self):
        """路径段不恰为 ".." 不受影响：a/..b/c.py、a/b..py、docs/./x.md
        零错误；既有 scope（src/**）照旧合法。"""
        for scope in ("a/..b/c.py", "a/b..py", "docs/./x.md", "src/**"):
            with self.subTest(scope=scope):
                self.assertEqual(
                    work_unit.validate_node(self.ownership_node(scope)), [])

    def test_nul_byte_rejected_with_own_message(self):
        """NUL 字节以专属消息拒绝（不并入绝对路径 / parent-directory）。"""
        errors = work_unit.validate_node(
            self.ownership_node("src/\x00evil.py"))
        self.assertEqual(errors,
                         ["node.ownership[0] must not contain a NUL byte"])

    def test_new_scope_errors_aggregate(self):
        """NUL 字节 + parent-directory + 空串聚合一报（空串属字符串数组
        规则，不因新规则漏报）。"""
        errors = work_unit.validate_node(
            self.ownership_node("src/\x00a.py", "../b.py", ""))
        self.assertIn("node.ownership[0] must not contain a NUL byte", errors)
        self.assertTrue(
            any("got a parent-directory segment" in e for e in errors))
        self.assertIn("node.ownership[2] must be a non-empty string", errors)

    def test_absolute_path_still_rejected(self):
        """绝对路径报错不变（首字符 / 盘符两种形式）。"""
        for scope in ("/etc/passwd", "C:/Windows", "C:\\Windows"):
            with self.subTest(scope=scope):
                errors = work_unit.validate_node(self.ownership_node(scope))
                self.assertTrue(any("got absolute path" in e for e in errors))


class ValidateAggregationTest(unittest.TestCase):
    """多字段同时非法：聚合全部错误，不短路。"""

    def test_all_block_field_errors_aggregated(self):
        """label / gate / max_attempts 同时非法 → 三类错误全在。"""
        node = {"id": "n1", "objective": "目标", "depends_on": [],
                "ownership": ["src/**"], "label": "",
                "gate": [], "max_attempts": True}
        errors = work_unit.validate_node(node)
        self.assertIn("node.label must be a non-empty string", errors)
        self.assertIn("node.gate must not be an empty array", errors)
        self.assertIn(
            "node.max_attempts must be an integer between 1 and 5", errors)
        self.assertGreaterEqual(len(errors), 3)

    def test_block_fields_combine_with_base_errors(self):
        """新字段错误与基础形状错误（如空 ownership）聚合。"""
        node = {"id": "n1", "objective": "目标", "depends_on": [],
                "ownership": [], "gate": "npm", "max_attempts": 6}
        errors = work_unit.validate_node(node)
        self.assertTrue(any(e.startswith("node.ownership") for e in errors))
        self.assertIn("node.gate must be an array", errors)
        self.assertIn(
            "node.max_attempts must be an integer between 1 and 5", errors)


class CompileIntegrationTest(unittest.TestCase):
    """新字段经编译器编译：合法通过、非法抛 WorkflowCompileError。"""

    def test_valid_gated_node_compiles(self):
        """带 label / gate / max_attempts 的节点编译成功，
        world.run 命令名为字符串字面量。"""
        node = work_unit.new_node(
            "impl-x", "目标", ownership=("src/x/**",),
            label="X 验证", gate=("npm", "test"), max_attempts=3)
        source = compiler.compile_workflow([node], TASK_CONTEXT)
        self.assertIn('phase("X 验证")', source)
        self.assertIn('world.run("npm", ["test"], '
                      '{ output: { tail: 16384 } });', source)
        self.assertIn("attempt_impl_2dx <= 3", source)

    def test_parent_directory_scope_rejected_at_compile(self):
        """scope 含 parent-directory 路径段 → WorkflowCompileError（聚合
        消息含专属消息，编译期拦截）。"""
        node = {"id": "impl-x", "objective": "目标", "depends_on": [],
                "ownership": ["../outside.py"], "gate": ["npm", "test"]}
        with self.assertRaises(compiler.WorkflowCompileError) as caught:
            compiler.compile_workflow([node], TASK_CONTEXT)
        self.assertIn("got a parent-directory segment",
                      str(caught.exception))

    def test_invalid_gate_rejected_at_compile(self):
        """非法 gate 形状 → WorkflowCompileError（聚合消息）。"""
        node = work_unit.new_node(
            "impl-x", "目标", ownership=("src/x/**",), gate=[])
        with self.assertRaises(compiler.WorkflowCompileError):
            compiler.compile_workflow([node], TASK_CONTEXT)


if __name__ == "__main__":
    unittest.main()