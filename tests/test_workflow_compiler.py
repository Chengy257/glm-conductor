#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""runtime.workflow（v3.0 编译器 2.0）单元测试（P2-I）。

运行：
    cd <repo_root> && python3 -X utf8 -m unittest tests.test_workflow_compiler -v

覆盖（P2-I §4 最低集 + 补充）：
    - compiler.compile_workflow：同输入两次编译字节全等（确定性红线，
      含输入顺序无关的更强形态）；阶段名用用户的语言——显式 label、
      缺省取 objective 折叠空白后前 40 字符、多块 " / " 连接、同名
      阶段追加 " (n)"；每块恰一个 const worker_<id> = agent(...)
      声明，ask 位于 Promise.all 内且 .then 回调含 report(result)；
      含 "-" 的 id 生成无歧义编码变量名（- → _2d，a-b 与 a_b 不冲突）；
      有门的块——world.run 命令名字面量
      + 参数数组 + for (let attempt_<id> = 1; ...) 循环 + 重试提问
      复用 worker_<id>；门循环位于该阶段 Promise.all 之后且两门按
      id 升序先后出现；终段 artifact.markdown("report", ...) 含
      primary: true 与聚合 return；空 DAG：零 phase / report /
      artifact 调用；门安全校验（空白 / 元字符 / shell 解释器名，
      .exe/.cmd/.bat/.com 后缀剥除后同判）与
      max_attempts 非法值 → WorkflowCompileError；生成源禁词扫描
      （Date.now / Math.random / permit / lease / receipt，大小写
      不敏感）；注释边界卫生（非法 id 格式编译期拒绝 + hostile label
      折叠 + 代码位转义 + _ts_ident 无歧义编码单测）；
    - persona：v3 人设锚点（含门重试纪律、零 "routing decisions"）与
      禁词；build_ask 含 gate 小节（声明与未声明两种）；build_retry_ask
      返回三键且含节点 id 与命令全文；
    - adapter：record_run / load_run 往返；原子写行为；缺失 / 损坏 /
      task_ref 错配 → None；记录字段白名单——零子代理状态镜像；
    - 导入冒烟：runtime.workflow 及三个子模块可独立导入，包级重导出
      与子模块同源。

全部离线：adapter 测试经整替换模块级 RUNS_DIR 注入临时目录（绝不触碰
仓库内真实 .glm-conductor/ 账本）；生成源只做静态断言、绝不执行。
"""

import json
import os
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "plugins" / "glm-conductor"))
from runtime import durable_io, ownership, work_unit
from runtime.workflow import adapter, compiler, persona


# —— 测试夹具 ——

TASK_CONTEXT = {
    "task_ref": "T-U4-001",
    "goal": "为认证模块交付实现、文档与测试",
    "repository": "glm-conductor",
}

# 禁词（生成源与人设文本零命中；均为子串级、大小写不敏感扫描）
FORBIDDEN_SOURCE_TOKENS = ("permit", "lease", "receipt")
FORBIDDEN_PERSONA_TOKENS = ("permit", "receipt")


def sample_nodes():
    """三节点样例 DAG：impl-auth（显式 label + 门，最多 3 次）与
    impl-docs（缺省标签）并行（scope 不相交），impl-tests 依赖
    impl-auth 并带缺省尝试次数的门——预期两个阶段。"""
    return [
        work_unit.new_node(
            "impl-auth", "实现认证模块的签名校验",
            ownership=("src/auth/**",),
            interfaces=("IAuth",),
            constraints=("禁改数据库 schema",),
            local_check=("python3 -m compileall src/auth",),
            label="Auth core", gate=("npm", "test"), max_attempts=3),
        work_unit.new_node(
            "impl-docs", "补齐认证模块的用法文档",
            ownership=("docs/auth/**",)),
        work_unit.new_node(
            "impl-tests", "补齐认证模块的回归测试",
            depends_on=("impl-auth",),
            ownership=("tests/auth/**",),
            gate=("python3", "-m", "pytest", "tests/auth")),
    ]


SAMPLE_NODE_IDS = ("impl-auth", "impl-docs", "impl-tests")


def node_dict(overrides=None):
    """绕过 new_node 构造期校验的原始 dict 夹具（门安全校验测试用）。"""
    node = {"id": "impl-x", "objective": "目标", "depends_on": [],
            "ownership": ["src/x/**"]}
    if overrides:
        node.update(overrides)
    return node


def compile_sample():
    """样例 DAG 的编译产物（多处断言共用）。"""
    return compiler.compile_workflow(sample_nodes(), TASK_CONTEXT)


# —— compiler：确定性 ——

class CompileDeterminismTest(unittest.TestCase):
    """确定性红线：同输入两次编译字节全等；无时间戳 / 随机 / 禁词面。"""

    def test_double_compile_byte_identical(self):
        first = compile_sample()
        second = compiler.compile_workflow(sample_nodes(), TASK_CONTEXT)
        self.assertEqual(first, second)
        self.assertEqual(first.encode("utf-8"), second.encode("utf-8"))

    def test_input_order_independent(self):
        # 更强形态：节点数组顺序不同，编译产物仍逐字节相同
        ordered = compile_sample()
        shuffled = compiler.compile_workflow(
            list(reversed(sample_nodes())), TASK_CONTEXT)
        self.assertEqual(ordered, shuffled)

    def test_no_timestamp_or_random_surface(self):
        # 确定性声明注释锚定；禁词扫描只作用于代码面（非注释行）
        source = compile_sample()
        self.assertIn(compiler.DETERMINISTIC_COMMENT, source)
        code_lines = [line for line in source.splitlines()
                      if not line.lstrip().startswith("//")]
        code_surface = "\n".join(code_lines)
        for banned in ("new Date", "Date.now", "Date(", "Math.random",
                       "created_at", "timestamp"):
            self.assertNotIn(banned, code_surface)

    def test_forbidden_tokens_case_insensitive(self):
        # P2-I §4：生成源不含 Date.now / Math.random / permit / lease /
        # receipt（大小写不敏感，全文含注释）
        source = compile_sample().lower()
        for banned in ("date.now", "math.random") + FORBIDDEN_SOURCE_TOKENS:
            self.assertNotIn(banned, source)


# —— compiler：阶段标签 ——

class CompileStageLabelTest(unittest.TestCase):
    """阶段名用用户的语言：显式 label、objective 前 40 字缺省、
    " / " 连接、同名阶段 " (n)" 后缀。"""

    def test_phase_name_explicit_label(self):
        source = compile_sample()
        self.assertIn('phase("Auth core / 补齐认证模块的用法文档")', source)
        self.assertIn('phase("补齐认证模块的回归测试")', source)

    def test_phase_name_default_objective_fold_40(self):
        # impl-docs 无 label：缺省标签 = objective 折叠空白后前 40 字符，
        # 作为阶段 1 的第二个标签出现在 " / " 连接里
        source = compile_sample()
        self.assertIn('Auth core / 补齐认证模块的用法文档")', source)

    def test_default_label_folds_whitespace_then_truncates_40(self):
        # 折叠先于截断：objective 含换行 / 制表 / 多空白 → 单空格折叠后
        # 取前 40 字符（第 40 个字符恰为 "t" 后的空格）
        node = work_unit.new_node(
            "impl-fold", "a  b\n\tc   d  e f g h i j k l m n o p q r s t "
            "u v w x y z",
            ownership=("src/fold/**",))
        source = compiler.compile_workflow([node], TASK_CONTEXT)
        self.assertIn('phase("a b c d e f g h i j k l m n o p q r s t ")',
                      source)

    def test_phase_name_dedup_suffix(self):
        # 同名阶段：依赖链两个同 label 节点 → 两阶段同名，第二个追加 " (2)"
        nodes = [
            work_unit.new_node("impl-one", "改动一",
                               ownership=("src/one/**",), label="Fix bug"),
            work_unit.new_node("impl-two", "改动二",
                               depends_on=("impl-one",),
                               ownership=("src/two/**",), label="Fix bug"),
        ]
        source = compiler.compile_workflow(nodes, TASK_CONTEXT)
        self.assertIn('phase("Fix bug")', source)
        self.assertIn('phase("Fix bug (2)")', source)

    def test_stage_header_comment_keeps_node_ids(self):
        # 阶段注释头仍列块 id（逗号分隔），阶段标签只进 phase 实参
        source = compile_sample()
        self.assertIn("// == Stage 1: impl-auth, impl-docs ==", source)
        self.assertIn("// == Stage 2: impl-tests ==", source)


# —— compiler：生成源结构 ——

class CompileStructureTest(unittest.TestCase):
    """每块恰一个 agent 声明；ask 在 Promise.all 内；.then 含 report；
    含 "-" 的 id 生成合法变量名；persona 内嵌；零 CJK 脚手架。"""

    def test_one_agent_declaration_per_block(self):
        # 每块恰一个 const worker_<id> = agent("node-<id>", persona) 声明
        #（变量名经 compiler._ts_ident 无歧义编码）
        source = compile_sample()
        self.assertEqual(source.count('= agent("node-'),
                         len(SAMPLE_NODE_IDS))
        for node_id in SAMPLE_NODE_IDS:
            self.assertIn('const %s = agent("node-%s", persona);'
                          % (compiler._ts_ident("worker", node_id),
                             node_id), source)

    def test_ask_inside_promise_all_with_report(self):
        # ask 位于 await Promise.all([ ... ]) 内，.then 回调含
        # report(result)；每块恰一次
        source = compile_sample()
        starts = [m for m in range(len(source))
                  if source.startswith("await Promise.all([", m)]
        ends = [source.index("]);", start) for start in starts]
        body = "\n".join(source[s:e] for s, e in zip(starts, ends))
        for node_id in SAMPLE_NODE_IDS:
            self.assertIn("%s.ask<NodeResult>("
                          % compiler._ts_ident("worker", node_id), body)
            self.assertIn('allResults["%s"] = result; report(result); })'
                          % node_id, body)
        self.assertEqual(body.count(".ask<NodeResult>("),
                         len(SAMPLE_NODE_IDS))

    def test_hyphen_ids_yield_unambiguous_identifiers(self):
        # 含 "-" 的节点 id：变量名经 _ts_ident 无歧义编码（- → _2d），
        # 且与同字符集的其它 id 派生名不冲突
        source = compile_sample()
        self.assertIn("const worker_impl_2dauth = agent(", source)
        self.assertIn("for (let attempt_impl_2dauth = 1; "
                      "attempt_impl_2dauth <= 3; attempt_impl_2dauth++) {",
                      source)
        self.assertIn("const gate_impl_2dauth = await world.run(", source)
        self.assertIn("const worker_impl_2ddocs = agent(", source)
        self.assertIn("const worker_impl_2dtests = agent(", source)

    def test_persona_embedded_from_single_source(self):
        source = compile_sample()
        self.assertIn("const persona: string =", source)
        embedded = json.dumps(persona.TEXT_WORKER_PERSONA,
                              ensure_ascii=False)
        self.assertIn(embedded, source)

    def test_compiled_artifact_zero_cjk_scaffold(self):
        # 编译产物脚手架零非 ASCII：英文夹具的每个字符都必须是 ASCII
        # （节点内容原样保留，不受此约束）
        english_nodes = [
            work_unit.new_node("impl-auth", "implement auth signature",
                               ownership=("src/auth/**",)),
            work_unit.new_node("impl-docs", "write auth docs",
                               ownership=("docs/auth/**",)),
        ]
        source = compiler.compile_workflow(english_nodes, {
            "task_ref": "T-ZERO-CJK",
            "goal": "deliver auth in English",
            "repository": "glm-conductor",
        })
        for ch in source:
            self.assertTrue(ch.isascii(),
                            "non-ascii char: %r" % ch)


# —— compiler：门生成 ——

class CompileGateTest(unittest.TestCase):
    """有门的块：world.run 命令名字面量 + 参数数组 + 有界 for 循环 +
    重试提问复用同一个 worker；门位于该阶段 Promise.all 之后。"""

    def test_world_run_literal_command_and_args(self):
        source = compile_sample()
        self.assertIn('world.run("npm", ["test"], '
                      "{ output: { tail: 16384 } });", source)
        self.assertIn('world.run("python3", ["-m", "pytest", "tests/auth"], '
                      "{ output: { tail: 16384 } });", source)

    def test_gate_loop_bounded_with_default_attempts(self):
        # impl-tests 的门未声明 max_attempts → 缺省 2
        source = compile_sample()
        self.assertIn("for (let attempt_impl_2dtests = 1; "
                      "attempt_impl_2dtests <= 2; attempt_impl_2dtests++) {",
                      source)
        self.assertIn("for (let attempt_impl_2dauth = 1; "
                      "attempt_impl_2dauth <= 3; attempt_impl_2dauth++) {",
                      source)

    def test_retry_ask_reuses_same_worker(self):
        # 重试提问复用 worker_<id>，输出尾部经 stdout/stderr slice 拼接
        source = compile_sample()
        self.assertIn("await worker_impl_2dauth.ask<NodeResult>(", source)
        self.assertIn("gate_impl_2dauth.stdout.slice(-2000)", source)
        self.assertIn("gate_impl_2dauth.stderr.slice(-4000)", source)
        self.assertIn('allResults["impl-auth"] = retry_impl_2dauth;',
                      source)
        self.assertIn("report(retry_impl_2dauth);", source)
        # 重试前缀点名节点 id 与门的命令全文
        self.assertIn("Gate retry", source)
        self.assertIn("gate command: npm test", source)

    def test_gate_failures_push_shape(self):
        source = compile_sample()
        self.assertIn('gateFailures.push("impl-auth: exit code " '
                      "+ gate_impl_2dauth.exitCode);", source)
        self.assertIn('gateFailures.push("impl-tests: exit code " '
                      "+ gate_impl_2dtests.exitCode);", source)

    def test_gate_after_promise_all_in_stage(self):
        # 门循环位于该阶段的 Promise.all 之后
        source = compile_sample()
        join_at = source.index("await Promise.all([")
        gate_at = source.index("// Gate for node impl-auth:")
        self.assertLess(join_at, gate_at)
        # 且下一阶段的 phase 在本阶段门循环之后
        stage2_phase = source.index('phase("补齐认证模块的回归测试")')
        gate_end = source.index("}",
                                source.index("report(retry_impl_2dauth);"))
        self.assertLess(gate_end, stage2_phase)

    def test_two_gates_ascending_id_order(self):
        # 两个带门的块在同一阶段：门循环按 id 升序先后出现
        nodes = [
            work_unit.new_node("impl-a", "改动 A",
                               ownership=("src/a/**",),
                               gate=("npm", "run", "lint")),
            work_unit.new_node("impl-b", "改动 B",
                               ownership=("src/b/**",),
                               gate=("npm", "test")),
        ]
        source = compiler.compile_workflow(nodes, TASK_CONTEXT)
        gate_a = source.index("// Gate for node impl-a:")
        gate_b = source.index("// Gate for node impl-b:")
        self.assertLess(gate_a, gate_b)
        join_at = source.index("await Promise.all([")
        self.assertLess(join_at, gate_a)


# —— compiler：终段与空 DAG ——

class CompileFinalSectionTest(unittest.TestCase):
    """终段 artifact.markdown 报告 + 聚合 return；空 DAG 只生成头部
    与 return。"""

    def test_final_artifact_markdown_report(self):
        source = compile_sample()
        self.assertIn('await artifact.markdown("report", '
                      'reportLines.join("\\n"), '
                      "{ title: goal.slice(0, 60), primary: true });",
                      source)

    def test_final_return_shape(self):
        source = compile_sample()
        self.assertIn("return { nodes: "
                      '[allResults["impl-auth"], allResults["impl-docs"], '
                      'allResults["impl-tests"]], '
                      "gate_failures: gateFailures };", source)

    def test_final_report_loops_over_all_ids(self):
        # 终段按 allIds 升序遍历，reassessment 非空才推送该行
        source = compile_sample()
        tail = source[source.index("// == Final report =="):]
        self.assertIn("for (const nodeId of allIds) {", tail)
        self.assertIn('const result: NodeResult = allResults[nodeId];', tail)
        self.assertIn('if (result.reassessment !== "")', tail)
        self.assertIn('reportLines.push("gate failures: " + '
                      '(gateFailures.length === 0 ? "none" : '
                      'gateFailures.join("; ")));', tail)

    def test_empty_dag_header_and_return_only(self):
        source = compiler.compile_workflow([], TASK_CONTEXT)
        self.assertNotIn("phase(", source)
        self.assertNotIn("report(", source)
        self.assertNotIn("artifact.", source)
        self.assertIn("return { nodes: [], gate_failures: gateFailures };",
                      source)
        self.assertIn("const allIds: string[] = [];", source)

    def test_empty_dag_still_deterministic(self):
        first = compiler.compile_workflow([], TASK_CONTEXT)
        second = compiler.compile_workflow([], TASK_CONTEXT)
        self.assertEqual(first, second)


# —— compiler：门安全校验 ——

class CompileGateSafetyTest(unittest.TestCase):
    """门命令名（gate[0]）编译期安全校验：空白 / 元字符 / shell 解释器
    名 → WorkflowCompileError（消息含节点 id 与命令名）。"""

    def test_gate_shapes_rejected(self):
        # 空数组 / 非字符串项 → validate_node 形状错误聚合抛出
        with self.assertRaises(compiler.WorkflowCompileError):
            compiler.compile_workflow(
                [node_dict({"gate": []})], TASK_CONTEXT)
        with self.assertRaises(compiler.WorkflowCompileError):
            compiler.compile_workflow(
                [node_dict({"gate": ["npm", 7]})], TASK_CONTEXT)

    def test_command_with_whitespace_rejected(self):
        exc = None
        try:
            compiler.compile_workflow(
                [node_dict({"gate": ["npm test"]})], TASK_CONTEXT)
        except compiler.WorkflowCompileError as caught:
            exc = str(caught)
        self.assertIsNotNone(exc)
        self.assertIn("impl-x", exc)
        self.assertIn("npm test", exc)

    def test_command_with_metachar_rejected(self):
        exc = None
        try:
            compiler.compile_workflow(
                [node_dict({"gate": ["npm*", "test"]})], TASK_CONTEXT)
        except compiler.WorkflowCompileError as caught:
            exc = str(caught)
        self.assertIsNotNone(exc)
        self.assertIn("impl-x", exc)
        self.assertIn("npm*", exc)

    def test_shell_interpreters_rejected(self):
        for command in ("bash", "./bash", "PowerShell", "sh", "zsh",
                        "cmd", "pwsh", "C:\\Windows\\System32\\cmd.exe",
                        # Windows 可执行后缀（四个后缀 + 大写变体）
                        "bash.exe", "sh.exe", "pwsh.exe", "powershell.exe",
                        "sh.EXE", "bash.cmd", "bash.bat", "bash.com"):
            with self.assertRaises(compiler.WorkflowCompileError):
                compiler.compile_workflow(
                    [node_dict({"gate": [command, "-c", "x"]})],
                    TASK_CONTEXT)

    def test_suffixed_non_interpreter_passes(self):
        # 后缀剥除只服务解释器黑名单：带 .cmd 的普通命令不受影响
        source = compiler.compile_workflow(
            [node_dict({"gate": ["npm.cmd", "run", "lint"]})], TASK_CONTEXT)
        self.assertIn('world.run("npm.cmd", ["run", "lint"], '
                      "{ output: { tail: 16384 } });", source)

    def test_safe_gate_passes_and_lands_in_source(self):
        # 合法门（无空白 / 无元字符 / 非解释器名）编译通过并落进生成源
        source = compiler.compile_workflow(
            [node_dict({"gate": ["npm", "run", "lint"]})], TASK_CONTEXT)
        self.assertIn('world.run("npm", ["run", "lint"], '
                      "{ output: { tail: 16384 } });", source)

    def test_max_attempts_invalid_values_rejected(self):
        # True / 0 / 6 → validate_node → WorkflowCompileError
        for value in (True, 0, 6):
            with self.assertRaises(compiler.WorkflowCompileError):
                compiler.compile_workflow(
                    [node_dict({"gate": ["npm", "test"],
                                "max_attempts": value})], TASK_CONTEXT)

    def test_max_attempts_boundary_values_compile(self):
        # 1 与 5 边界值合法，循环上界逐字进入生成源
        for value in (1, 5):
            source = compiler.compile_workflow(
                [node_dict({"gate": ["npm", "test"],
                            "max_attempts": value})], TASK_CONTEXT)
            self.assertIn("attempt_impl_2dx <= %d" % value, source)


# —— compiler：注释边界卫生 与 id 派生变量名 ——

class CompileCommentSanitizationTest(unittest.TestCase):
    """节点 id 格式由 validate_node 把关（非法 id 编译期拒绝）；合法 id
    进入生成源 // 注释前经 _comment_text 折叠空白；代码位经 _ts_string
    转义；变量名经 _ts_ident 无歧义编码。"""

    HOSTILE_OBJECTIVE = "bad\n objective\ttext"

    def hostile_source(self):
        nodes = [work_unit.new_node("impl-hostile", self.HOSTILE_OBJECTIVE,
                                    ownership=("src/h/**",))]
        return compiler.compile_workflow(nodes, TASK_CONTEXT)

    def test_invalid_node_id_rejected_at_compile(self):
        # 不匹配 ^[A-Za-z0-9][A-Za-z0-9-]*$ 的 id → validate_node 拒绝 →
        # WorkflowCompileError（聚合消息含格式规则）
        for bad_id in ("a_b", "-a", "a b", "a.b", "bad\nid", "a/b"):
            node = {"id": bad_id, "objective": "目标", "depends_on": [],
                    "ownership": ["src/h/**"]}
            with self.assertRaises(compiler.WorkflowCompileError) as caught:
                compiler.compile_workflow([node], TASK_CONTEXT)
            self.assertIn("node.id", str(caught.exception))

    def test_ts_ident_encoding_unambiguous(self):
        # 无歧义编码：字母与数字原样，其它字符 → "_" + 两位十六进制
        self.assertEqual(compiler._ts_ident("worker", "a-b"),
                         "worker_a_2db")
        self.assertEqual(compiler._ts_ident("worker", "a_b"),
                         "worker_a_5fb")
        self.assertEqual(compiler._ts_ident("worker", "impl-auth"),
                         "worker_impl_2dauth")
        self.assertEqual(compiler._ts_ident("worker", "n1"),
                         "worker_n1")
        # 任意两个不同 node_id 派生出的变量名必不相同（重复声明面根除）
        ids = ["a-b", "a_b", "a2db", "a b", "a.b", "a_2db", "aBd"]
        derived = [compiler._ts_ident("worker", node_id)
                   for node_id in ids]
        self.assertEqual(len(set(derived)), len(derived))

    def test_hostile_label_folds_in_comments(self):
        source = self.hostile_source()
        # 缺省标签 = objective 折叠空白后的前 40 字符 → phase 实参单行
        self.assertIn('phase("bad objective text")', source)
        # 合法 id 原样出现在注释与结果映射键中
        self.assertIn(compiler.NODE_COMMENT_TEMPLATE
                      % ("impl-hostile", "impl-hostile"), source)
        self.assertIn('allResults["impl-hostile"]', source)
        # 变量名：合法 id 经编码（"-" → _2d）
        self.assertIn("const worker_impl_2dhostile = agent(", source)
        # 结构面：生成源零裸控制字符（\r \v \f \t）
        for char in ("\r", "\x0b", "\x0c", "\t"):
            self.assertNotIn(char, source)

    def test_plain_node_id_comment_output_unchanged(self):
        # 无空白 id：折叠是恒等变换
        source = compile_sample()
        self.assertIn(compiler.STAGE_HEADER_COMMENT_TEMPLATE
                      % (1, "impl-auth, impl-docs"), source)
        self.assertIn(compiler.NODE_COMMENT_TEMPLATE
                      % ("impl-auth", "impl-auth"), source)

    def test_hyphen_id_compile_deterministic(self):
        nodes = [work_unit.new_node("impl-hy", "目标",
                                    ownership=("src/h/**",))]
        first = compiler.compile_workflow(nodes, TASK_CONTEXT)
        second = compiler.compile_workflow(nodes, TASK_CONTEXT)
        self.assertEqual(first, second)


# —— compiler：校验与冲突 ——

class CompileValidationTest(unittest.TestCase):
    """形状 / 图 / task_context / 门安全校验失败 → WorkflowCompileError；
    ownership 歧义 → OwnershipConflictError（冲突即抛）。"""

    def test_missing_required_key(self):
        bad = {"id": "impl-x", "depends_on": [], "ownership": ["src/x/**"]}
        with self.assertRaises(compiler.WorkflowCompileError) as caught:
            compiler.compile_workflow([bad], TASK_CONTEXT)
        self.assertIn("node is missing required key objective",
                      str(caught.exception))

    def test_duplicate_ids_rejected(self):
        nodes = [
            work_unit.new_node("impl-a", "目标", ownership=("src/a/**",)),
            work_unit.new_node("impl-a", "目标", ownership=("src/b/**",)),
        ]
        with self.assertRaises(compiler.WorkflowCompileError) as caught:
            compiler.compile_workflow(nodes, TASK_CONTEXT)
        self.assertIn("duplicate id", str(caught.exception))

    def test_missing_dependency_rejected(self):
        nodes = [
            work_unit.new_node("impl-a", "目标", depends_on=("ghost",),
                               ownership=("src/a/**",)),
        ]
        with self.assertRaises(compiler.WorkflowCompileError) as caught:
            compiler.compile_workflow(nodes, TASK_CONTEXT)
        self.assertIn("references unknown id", str(caught.exception))

    def test_cycle_rejected(self):
        nodes = [
            work_unit.new_node("impl-a", "目标", depends_on=("impl-b",),
                               ownership=("src/a/**",)),
            work_unit.new_node("impl-b", "目标", depends_on=("impl-a",),
                               ownership=("src/b/**",)),
        ]
        with self.assertRaises(compiler.WorkflowCompileError) as caught:
            compiler.compile_workflow(nodes, TASK_CONTEXT)
        self.assertIn("cycle", str(caught.exception))

    def test_nodes_must_be_list(self):
        with self.assertRaises(compiler.WorkflowCompileError) as caught:
            compiler.compile_workflow(tuple(sample_nodes()), TASK_CONTEXT)
        self.assertIn("nodes must be an array", str(caught.exception))

    def test_task_context_required_keys(self):
        with self.assertRaises(compiler.WorkflowCompileError) as caught:
            compiler.compile_workflow(sample_nodes(),
                                      {"task_ref": "T-1"})
        self.assertIn("task_context.goal", str(caught.exception))
        self.assertIn("task_context.repository", str(caught.exception))
        with self.assertRaises(compiler.WorkflowCompileError):
            compiler.compile_workflow(sample_nodes(), None)

    def test_ambiguous_ownership_conflict_raises(self):
        # 冲突即抛：歧义模式（匹配一切路径）在 plan_stages 编译期拒绝
        nodes = [
            work_unit.new_node("impl-wide", "范围歧义的目标",
                               ownership=("**",)),
        ]
        with self.assertRaises(ownership.OwnershipConflictError):
            compiler.compile_workflow(nodes, TASK_CONTEXT)

    def test_overlapping_scopes_serialized_not_error(self):
        # scope 明确重叠不是错误：被 plan_stages 确定性串行进相邻两组
        nodes = [
            work_unit.new_node("impl-one", "同文件改动一",
                               ownership=("src/same.ts",)),
            work_unit.new_node("impl-two", "同文件改动二",
                               ownership=("src/same.ts",)),
        ]
        source = compiler.compile_workflow(nodes, TASK_CONTEXT)
        self.assertEqual(source.count("await Promise.all(["), 2)
        self.assertIn("// == Stage 1: impl-one ==", source)
        self.assertIn("// == Stage 2: impl-two ==", source)


# —— persona ——

class PersonaTest(unittest.TestCase):
    """v3 人设锚点（含门重试纪律、零 "routing decisions"）与禁词；
    build_ask 含 gate 小节；build_retry_ask 三键含节点 id 与命令全文。"""

    def test_persona_no_permit_or_receipt(self):
        text = persona.TEXT_WORKER_PERSONA.lower()
        for token in FORBIDDEN_PERSONA_TOKENS:
            self.assertNotIn(token, text)

    def test_persona_migrated_semantics(self):
        text = persona.TEXT_WORKER_PERSONA
        for anchor in ("objective", "ownership", "interfaces", "constraints",
                       "reassessment", "local_check", "redesign",
                       "reassessment request", "structured",
                       "fabricate", "deterministic verification command"):
            self.assertIn(anchor, text)

    def test_persona_no_v2_routing_vocabulary(self):
        # v3 口径：v2 的 "routing decisions" 词汇已去除
        self.assertNotIn("routing decisions",
                         persona.TEXT_WORKER_PERSONA)

    def test_persona_gate_retry_discipline(self):
        # 新增纪律：门失败 → 再次提问 + 输出尾部 → 只修指出的问题
        text = persona.TEXT_WORKER_PERSONA
        self.assertIn("a gate", text)
        self.assertIn("fix only what that output points out", text)

    def test_persona_forbidden_tokens_safe_for_embedding(self):
        text = persona.TEXT_WORKER_PERSONA.lower()
        for token in FORBIDDEN_SOURCE_TOKENS:
            self.assertNotIn(token, text)

    def test_build_ask_sections_complete(self):
        node = sample_nodes()[0]
        ask = persona.build_ask(node, TASK_CONTEXT)
        for section in ("[Node impl-auth]", "objective", "ownership",
                        "interfaces", "constraints", "local_check",
                        "gate (deterministic verification command: "
                        "the script runs it after you return; you may "
                        "also run it yourself first):",
                        "Task context", "Result contract", "node_id",
                        "status", "changes", "local_checks",
                        "reassessment", "gaps",
                        "complete", "partial", "blocked",
                        "T-U4-001", "glm-conductor"):
            self.assertIn(section, ask)

    def test_build_ask_gate_section_declared(self):
        node = sample_nodes()[0]
        ask = persona.build_ask(node, TASK_CONTEXT)
        self.assertIn("- command: npm test", ask)
        self.assertIn("- allowed attempts: 3", ask)

    def test_build_ask_gate_section_undeclared(self):
        bare = work_unit.new_node("impl-bare", "只有必填的目标",
                                  ownership=("src/bare/**",))
        ask = persona.build_ask(bare, TASK_CONTEXT)
        self.assertIn("(this node declares no gate)", ask)
        self.assertNotIn("- command: npm test", ask)

    def test_build_ask_requires_dict_node(self):
        with self.assertRaises(TypeError):
            persona.build_ask("not-a-dict", TASK_CONTEXT)

    def test_build_retry_ask_three_keys_with_id_and_command(self):
        node = sample_nodes()[0]
        retry = persona.build_retry_ask(node, TASK_CONTEXT)
        self.assertEqual(sorted(retry.keys()),
                         ["prefix", "separator", "suffix"])
        self.assertIn("impl-auth", retry["prefix"])
        self.assertIn("npm test", retry["prefix"])
        self.assertIn("impl-auth", retry["suffix"])

    def test_build_retry_ask_requires_fix_inside_ownership(self):
        node = sample_nodes()[0]
        retry = persona.build_retry_ask(node, TASK_CONTEXT)
        self.assertIn("ownership", retry["prefix"])
        self.assertIn("rerun the gate command", retry["prefix"])
        self.assertIn('"partial"', retry["prefix"])
        self.assertIn('"blocked"', retry["prefix"])
        self.assertIn("gaps", retry["prefix"])

    def test_build_retry_ask_deterministic(self):
        node = sample_nodes()[0]
        first = persona.build_retry_ask(node, TASK_CONTEXT)
        second = persona.build_retry_ask(node, TASK_CONTEXT)
        self.assertEqual(first, second)

    def test_build_retry_ask_requires_dict_node(self):
        with self.assertRaises(TypeError):
            persona.build_retry_ask("not-a-dict", TASK_CONTEXT)


# —— adapter ——

class AdapterFixture(unittest.TestCase):
    """公共夹具：临时目录 + 整替换 RUNS_DIR（绝不触碰真实账本）。"""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.runs_dir = os.path.join(self._tmp.name, ".glm-conductor",
                                     "workflow-runs")
        self._original_runs_dir = adapter.RUNS_DIR
        adapter.RUNS_DIR = self.runs_dir
        self.addCleanup(setattr, adapter, "RUNS_DIR",
                        self._original_runs_dir)

    def record_names(self):
        """记录目录内的全部文件名（目录未创建 → 空表；残留断言用）。"""
        if not os.path.isdir(self.runs_dir):
            return []
        return sorted(os.listdir(self.runs_dir))


class AdapterRoundtripTest(AdapterFixture):
    """record / load 往返与可选字段。"""

    def test_roundtrip_minimal_record(self):
        stored = adapter.record_run("T-1", "run-1")
        self.assertEqual(sorted(stored.keys()),
                         sorted(adapter.RECORD_FIXED_FIELDS))
        self.assertEqual(stored["task_ref"], "T-1")
        self.assertEqual(stored["workflow_run_id"], "run-1")
        self.assertTrue(stored["created_at"].endswith("Z"))
        self.assertEqual(adapter.load_run("T-1"), stored)

    def test_optional_fields_persisted(self):
        stored = adapter.record_run(
            "T-2", "run-2", artifact_path=".zcode/workflow-runs/r2.mjs",
            node_map={"impl-auth": "node-impl-auth"})
        self.assertEqual(sorted(stored.keys()),
                         sorted(adapter.RECORD_FIXED_FIELDS
                                + adapter.RECORD_OPTIONAL_FIELDS))
        loaded = adapter.load_run("T-2")
        self.assertEqual(loaded["artifact_path"],
                         ".zcode/workflow-runs/r2.mjs")
        self.assertEqual(loaded["node_map"],
                         {"impl-auth": "node-impl-auth"})

    def test_optional_fields_omitted_when_none(self):
        stored = adapter.record_run("T-3", "run-3", artifact_path=None,
                                    node_map=None)
        self.assertNotIn("artifact_path", stored)
        self.assertNotIn("node_map", stored)

    def test_missing_record_returns_none(self):
        self.assertIsNone(adapter.load_run("never-recorded"))

    def test_corrupt_record_returns_none(self):
        adapter.record_run("T-bad", "run-bad")
        Path(adapter.record_path("T-bad")).write_bytes(b"this is not json")
        self.assertIsNone(adapter.load_run("T-bad"))

    def test_task_ref_mismatch_returns_none(self):
        # 防手挪文件错配：记录内 task_ref 与请求不符 → None
        adapter.record_run("T-real", "run-real")
        path = adapter.record_path("T-real")
        with open(path, "r", encoding="utf-8") as handle:
            record = json.load(handle)
        record["task_ref"] = "T-other"
        Path(path).write_bytes(json.dumps(record).encode("utf-8"))
        self.assertIsNone(adapter.load_run("T-real"))


class AdapterAtomicWriteTest(AdapterFixture):
    """原子写行为：无临时残留、整条替换、单文件。"""

    def test_no_temp_residue_after_write(self):
        adapter.record_run("T-atom", "run-a")
        for name in self.record_names():
            self.assertNotIn(durable_io.TEMP_MARKER, name)

    def test_rewrite_replaces_single_file(self):
        adapter.record_run("T-atom", "run-first")
        adapter.record_run("T-atom", "run-second")
        self.assertEqual(self.record_names(),
                         [os.path.basename(adapter.record_path("T-atom"))])
        self.assertEqual(adapter.load_run("T-atom")["workflow_run_id"],
                         "run-second")

    def test_directory_auto_created(self):
        self.assertFalse(os.path.isdir(self.runs_dir))
        adapter.record_run("T-atom", "run-a")
        self.assertTrue(os.path.isdir(self.runs_dir))


class AdapterNoStateMirroringTest(AdapterFixture):
    """白名单字段之外零落盘：零子代理状态镜像。"""

    def test_record_keys_within_whitelist(self):
        stored = adapter.record_run(
            "T-m", "run-m", artifact_path="a.mjs",
            node_map={"n": "node-n"})
        self.assertEqual(
            sorted(stored.keys()),
            sorted(adapter.RECORD_FIXED_FIELDS
                   + adapter.RECORD_OPTIONAL_FIELDS))

    def test_no_subagent_state_words(self):
        adapter.record_run("T-m", "run-m", node_map={"n": "node-n"})
        with open(adapter.record_path("T-m"), "r", encoding="utf-8") as handle:
            raw = handle.read()
        for banned in ("running", "retry", "token", "health",
                       "attempt", "quota"):
            self.assertNotIn(banned, raw.lower())


class AdapterNamingTest(AdapterFixture):
    """文件名编码：特殊字符不逃逸记录目录、不互相碰撞。"""

    def test_special_chars_stay_inside_runs_dir(self):
        stored = adapter.record_run("../..\\evil/t-ref", "run-x")
        self.assertEqual(self.record_names(),
                         [os.path.basename(adapter.record_path(
                             "../..\\evil/t-ref"))])
        self.assertEqual(adapter.load_run("../..\\evil/t-ref"), stored)

    def test_encoded_refs_do_not_collide(self):
        first = adapter.record_run("a/b", "run-ab")
        second = adapter.record_run("a%2Fb", "run-quoted")
        self.assertNotEqual(adapter.record_path("a/b"),
                            adapter.record_path("a%2Fb"))
        self.assertEqual(len(self.record_names()), 2)
        self.assertEqual(adapter.load_run("a/b"), first)
        self.assertEqual(adapter.load_run("a%2Fb"), second)

    def test_overlong_task_ref_roundtrips(self):
        long_ref = "T-" + "很长的任务引用" * 30
        stored = adapter.record_run(long_ref, "run-long")
        self.assertLessEqual(
            len(os.path.basename(adapter.record_path(long_ref))), 128)
        self.assertEqual(adapter.load_run(long_ref), stored)


class AdapterValidationTest(AdapterFixture):
    """非法输入 → WorkflowRunError，且不产生任何文件。"""

    def test_invalid_inputs_rejected(self):
        with self.assertRaises(adapter.WorkflowRunError):
            adapter.record_run("", "run-1")
        with self.assertRaises(adapter.WorkflowRunError):
            adapter.record_run(None, "run-1")
        with self.assertRaises(adapter.WorkflowRunError):
            adapter.record_run("T-1", "")
        with self.assertRaises(adapter.WorkflowRunError):
            adapter.record_run("T-1", None)
        with self.assertRaises(adapter.WorkflowRunError):
            adapter.record_run("T-1", "run-1", artifact_path="")
        with self.assertRaises(adapter.WorkflowRunError):
            adapter.record_run("T-1", "run-1", node_map=["x"])
        with self.assertRaises(adapter.WorkflowRunError):
            adapter.record_run("T-1", "run-1", node_map={1: "node-1"})
        with self.assertRaises(adapter.WorkflowRunError):
            adapter.load_run("")
        self.assertEqual(self.record_names(), [])


# —— 导入冒烟 ——

class ImportSmokeTest(unittest.TestCase):
    """包可独立导入；包级重导出与子模块同源。"""

    def test_package_and_submodules_importable(self):
        import runtime.workflow as package
        from runtime.workflow import adapter as adapter_module
        from runtime.workflow import compiler as compiler_module
        from runtime.workflow import persona as persona_module
        self.assertIs(package.compile_workflow,
                      compiler_module.compile_workflow)
        self.assertIs(package.WorkflowCompileError,
                      compiler_module.WorkflowCompileError)
        self.assertIs(package.TEXT_WORKER_PERSONA,
                      persona_module.TEXT_WORKER_PERSONA)
        self.assertIs(package.build_ask, persona_module.build_ask)
        self.assertIs(package.record_run, adapter_module.record_run)
        self.assertIs(package.load_run, adapter_module.load_run)
        self.assertIs(package.WorkflowRunError,
                      adapter_module.WorkflowRunError)


if __name__ == "__main__":
    unittest.main()