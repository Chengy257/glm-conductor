#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""runtime.workflow（v3.2 编译器 3）单元测试。

运行：
    cd <repo_root> && PYTHONUTF8=1 python3 -m unittest tests.test_workflow_compiler -v

覆盖：
    - compiler.compile_workflow：同输入两次编译字节全等（确定性红线，
      含输入顺序无关的更强形态）；阶段名用用户的语言——显式 label、
      缺省取 objective 折叠空白后的前 40 个字符，落在词中间时退到词
      边界、多块 " / " 连接、同名阶段
      追加 " (n)"；两层结果契约——WorkerResult（恰六字段）与
      NodeResult（恰八字段）两个接口逐行出现，三个联合类型常量的取值；
      依赖成功门只对有批内依赖的块生成（status 与 gate 两个条件都在，
      gaps 逐条记每个不满足的上游；depends_on 重复同一 id 时顺序去重，
      依赖判定与 skipped gap 各只生成一次），无依赖块不生成；gate 四
      分支的生成代码（通过记序号 / 耗尽 / world.run 抛出 / 无门
      not_applicable）——三个终态分支 break 前 report；门输出经 typeof
      守卫读取（绝不裸 slice，非字符串按空串）；重试 ask 包在自己的
      try / catch（retryError）里保住节点结果（gate "failed"、本次
      序号、一条 gap 与一条 gate 失败）；生成源零 ?? / ?.；worker ask
      抛出的兜底；成员兜底 catch（带门块恰四对 catch：首问 + 成员 +
      world.run + 重试）；每阶段
      Promise.all 成员为异步箭头函数；重试复用同一个 worker 且覆盖六
      个自述字段；终段 gate 行与聚合 return；空 DAG：零 phase / report
      / artifact 调用；max_gate_attempts 的钳制与非法值拒绝；
      restrictions 的追加与形状校验；门安全校验（空白 / 元字符 /
      shell 解释器名 sh / bash / dash / zsh / cmd / powershell / pwsh /
      csh / tcsh / ksh / fish / ash / busybox，后缀剥除后同判）与
      max_attempts 非法值 →
      WorkflowCompileError；生成源禁词扫描（Date.now / Math.random /
      permit / lease / receipt，大小写不敏感）；注释边界卫生（非法 id
      编译期拒绝 + hostile label 折叠 + 代码位转义 + _ts_ident 无歧义
      编码单测 + _ts_string 转义 U+2028 / U+2029 行分隔符）；
    - persona：v3 人设锚点与禁词；build_ask 的 WorkerResult 六字段
      契约、「gate 由工作流在你返回之后运行、你不报告 gate、返回前
      自己跑完 local_check」声明与 restrictions 追加；build_retry_ask
      返回三键且含节点 id 与命令全文；
    - 导入冒烟：runtime.workflow 及两个子模块可独立导入，包级重导出
      与子模块同源。

全部离线：生成源只做断言、绝不执行。
"""

import json
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "plugins" / "glm-conductor"))
from runtime import ownership, work_unit
from runtime.workflow import compiler, persona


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


def compile_sample_with_cap(cap):
    """带编译上限的样例 DAG 编译产物（钳制测试用）。"""
    return compiler.compile_workflow(sample_nodes(), TASK_CONTEXT,
                                     max_gate_attempts=cap)


# —— compiler：确定性 ——

class CompileDeterminismTest(unittest.TestCase):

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

    def test_deterministic_with_cap_and_restrictions(self):
        # 带 max_gate_attempts 与 restrictions 的两次编译也逐字节相同
        context = dict(TASK_CONTEXT)
        context["restrictions"] = ["Do not push.",
                                   "Do not download anything."]
        first = compiler.compile_workflow(sample_nodes(), context,
                                          max_gate_attempts=2)
        second = compiler.compile_workflow(sample_nodes(), context,
                                           max_gate_attempts=2)
        self.assertEqual(first, second)
        self.assertEqual(first.encode("utf-8"), second.encode("utf-8"))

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
        # 生成源不含 Date.now / Math.random / permit / lease /
        # receipt（大小写不敏感，全文含注释）
        source = compile_sample().lower()
        for banned in ("date.now", "math.random") + FORBIDDEN_SOURCE_TOKENS:
            self.assertNotIn(banned, source)


# —— compiler：阶段标签 ——

class CompileStageLabelTest(unittest.TestCase):
    """阶段名用用户的语言：显式 label、objective 折叠空白后前 40 字
    缺省（截在词中间时退到词边界）、" / " 连接、同名阶段 " (n)" 后缀。"""

    def test_phase_name_explicit_label(self):
        source = compile_sample()
        self.assertIn('phase("Auth core / 补齐认证模块的用法文档")', source)
        self.assertIn('phase("补齐认证模块的回归测试")', source)

    def test_phase_name_default_objective_fold_40(self):
        # impl-docs 无 label：缺省标签 = objective 折叠空白后的缺省截取，
        # 作为阶段 1 的第二个标签出现在 " / " 连接里
        source = compile_sample()
        self.assertIn('Auth core / 补齐认证模块的用法文档")', source)

    def test_default_label_folds_whitespace_then_truncates_40(self):
        # 折叠先于截断：objective 含换行 / 制表 / 多空白 → 单空格折叠后
        # 截前 40 字符；第 40 个字符是空白 → 去尾空白收尾
        node = work_unit.new_node(
            "impl-fold", "a  b\n\tc   d  e f g h i j k l m n o p q r s t "
            "u v w x y z",
            ownership=("src/fold/**",))
        source = compiler.compile_workflow([node], TASK_CONTEXT)
        self.assertIn('phase("a b c d e f g h i j k l m n o p q r s t")',
                      source)

    def test_default_label_word_boundary_no_trailing_space(self):
        # 真实宿主实况例：截点落在 "its " 的空格上 → 标签去尾空白收尾，
        # 词不被截断（与 _block_label 直调结果一致）
        node = work_unit.new_node(
            "impl-shout", "Deliver shout(name) in greet.py and its "
            "unittest in test_greet.py",
            ownership=("src/shout/**",))
        self.assertEqual(
            compiler._block_label(node),
            "Deliver shout(name) in greet.py and its")
        source = compiler.compile_workflow([node], TASK_CONTEXT)
        self.assertIn('phase("Deliver shout(name) in greet.py and its")',
                      source)

    def test_default_label_short_objective_returned_as_is(self):
        # objective 折叠后不超过 40 个字符（含恰好 40）→ 原样返回
        for objective in ("short task", "x" * 40):
            node = work_unit.new_node("impl-short", objective,
                                      ownership=("src/short/**",))
            self.assertEqual(compiler._block_label(node), objective)
            source = compiler.compile_workflow([node], TASK_CONTEXT)
            self.assertIn('phase("%s")' % objective, source)

    def test_default_label_cut_exactly_at_word_boundary(self):
        # 第 41 个字符是空白：截点恰在词边界 → 前 40 个字符（去尾空白
        # 后不变）
        objective = "make " + "x" * 35 + " tail words here"
        node = work_unit.new_node("impl-cut", objective,
                                  ownership=("src/cut/**",))
        self.assertEqual(compiler._block_label(node), "make " + "x" * 35)
        source = compiler.compile_workflow([node], TASK_CONTEXT)
        self.assertIn('phase("make ' + "x" * 35 + '")', source)

    def test_default_label_mid_word_cut_backs_to_word_boundary(self):
        # 第 40 与第 41 个字符都不是空白：截在词中间 → 退到这 40 字符里
        # 最后一个空白之前
        objective = "alpha " + "b" * 38 + " tail words here"
        node = work_unit.new_node("impl-mid", objective,
                                  ownership=("src/mid/**",))
        self.assertEqual(compiler._block_label(node), "alpha")
        source = compiler.compile_workflow([node], TASK_CONTEXT)
        self.assertIn('phase("alpha")', source)

    def test_default_label_first_word_over_40_hard_cut(self):
        # 第一个词本身超过 40 个字符 → 硬截前 40 个字符，不加省略号
        node = work_unit.new_node("impl-long", "x" * 50,
                                  ownership=("src/long/**",))
        self.assertEqual(compiler._block_label(node), "x" * 40)
        source = compiler.compile_workflow([node], TASK_CONTEXT)
        self.assertIn('phase("' + "x" * 40 + '")', source)

    def test_explicit_label_not_subject_to_default_truncation(self):
        # 显式 label 不受缺省 40 字规则影响：超过 40 也原样使用
        label = "Custom stage label far beyond the forty character cap"
        node = work_unit.new_node("impl-named", "目标",
                                  ownership=("src/named/**",), label=label)
        self.assertEqual(compiler._block_label(node), label)
        source = compiler.compile_workflow([node], TASK_CONTEXT)
        self.assertIn('phase("%s")' % label, source)

    def test_default_label_double_compile_byte_identical(self):
        # 同一输入编译两次：产物逐字节相同（确定性红线）
        node = work_unit.new_node(
            "impl-shout", "Deliver shout(name) in greet.py and its "
            "unittest in test_greet.py",
            ownership=("src/shout/**",))
        first = compiler.compile_workflow([node], TASK_CONTEXT)
        second = compiler.compile_workflow([node], TASK_CONTEXT)
        self.assertEqual(first, second)
        self.assertEqual(first.encode("utf-8"), second.encode("utf-8"))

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


# —— compiler：两层结果契约 ——

class CompileResultContractTest(unittest.TestCase):
    """两层结果契约：WorkerResult（恰六字段）与 NodeResult（恰八字段）
    两个接口逐行出现；三个联合类型常量是生成源文本的单一出处。"""

    def test_worker_result_interface_six_fields(self):
        source = compile_sample()
        for line in ("interface WorkerResult {",
                     "  node_id: string;",
                     '  status: %s;' % compiler.WORKER_STATUS_UNION,
                     "  changes: string[];",
                     "  local_checks: string[];",
                     "  reassessment: string;",
                     "  gaps: string[];"):
            self.assertIn(line, source)

    def test_node_result_interface_eight_fields(self):
        source = compile_sample()
        for line in ("interface NodeResult {",
                     "  node_id: string;",
                     '  status: %s;' % compiler.STATUS_UNION,
                     '  gate: %s;' % compiler.GATE_UNION,
                     "  gate_attempts: number;",
                     "  changes: string[];",
                     "  local_checks: string[];",
                     "  reassessment: string;",
                     "  gaps: string[];"):
            self.assertIn(line, source)

    def test_union_constants_values(self):
        self.assertEqual(
            compiler.STATUS_UNION,
            '"complete" | "partial" | "blocked" | "failed" | '
            '"skipped_dependency"')
        self.assertEqual(
            compiler.WORKER_STATUS_UNION,
            '"complete" | "partial" | "blocked"')
        self.assertEqual(
            compiler.GATE_UNION,
            '"passed" | "failed" | "error" | "not_applicable"')
        self.assertEqual(compiler.NODE_RESULT_FIELDS,
                         ("node_id", "status", "gate", "gate_attempts",
                          "changes", "local_checks", "reassessment", "gaps"))
        self.assertEqual(compiler.WORKER_RESULT_FIELDS,
                         ("node_id", "status", "changes", "local_checks",
                          "reassessment", "gaps"))

    def test_asks_use_worker_result_generic(self):
        # ask 泛型是 WorkerResult（worker 不报告 gate）；NodeResult 只
        # 出现在脚本合成的结果对象上；样例：三块各一次首问 + 两个带门
        # 块各一次重试
        source = compile_sample()
        self.assertEqual(source.count(".ask<WorkerResult>("), 5)
        self.assertEqual(source.count(".ask<NodeResult>("), 0)


# —— compiler：生成源结构 ——

class CompileStructureTest(unittest.TestCase):
    """每块恰一个 agent 声明；阶段成员是异步箭头函数；ask 在
    Promise.all 内且写入结果映射后 report；含 "-" 的 id 生成合法变量名；
    persona 内嵌；零 CJK 脚手架。"""

    def test_one_agent_declaration_per_block(self):
        source = compile_sample()
        self.assertEqual(source.count('= agent("node-'),
                         len(SAMPLE_NODE_IDS))
        for node_id in SAMPLE_NODE_IDS:
            self.assertIn('const %s = agent("node-%s", persona);'
                          % (compiler._ts_ident("worker", node_id),
                             node_id), source)

    def test_async_arrow_members_with_catch_all(self):
        # 每个阶段成员是异步箭头函数；每块恰一个成员兜底 catch（兄弟块
        # 不受影响），ask 兜底与门 catch 另计
        source = compile_sample()
        self.assertEqual(source.count("(async (): Promise<void> => {"),
                         len(SAMPLE_NODE_IDS))
        # 3 首问兜底 + 3 成员兜底 + 2 门 error 分支 = 8（重试 catch 用
        # retryError，不计入 error 计数，另见门循环加固测试）
        self.assertEqual(source.count("} catch (error) {"), 8)
        self.assertEqual(
            source.count("// Any other failure inside this member is "
                         "caught here so sibling members are unaffected"),
            len(SAMPLE_NODE_IDS))

    def test_ask_inside_promise_all_with_report(self):
        source = compile_sample()
        starts = [m for m in range(len(source))
                  if source.startswith("await Promise.all([", m)]
        # 终点用行首的 "\n]);"（成员内的 report(allResults[...]); 也会
        # 含 "]);" 子串，不能做终点锚）
        ends = [source.index("\n]);", start) for start in starts]
        body = "\n".join(source[s:e] for s, e in zip(starts, ends))
        for node_id in SAMPLE_NODE_IDS:
            self.assertIn("%s.ask<WorkerResult>("
                          % compiler._ts_ident("worker", node_id), body)
            self.assertIn('report(allResults["%s"]);' % node_id, body)
        # 三块各一次首问 + 两个带门块各一次重试，都在 Promise.all 成员内
        self.assertEqual(body.count(".ask<WorkerResult>("), 5)

    def test_hyphen_ids_yield_unambiguous_identifiers(self):
        source = compile_sample()
        self.assertIn("const worker_impl_2dauth = agent(", source)
        self.assertIn("for (let attempt_impl_2dauth = 1; "
                      "attempt_impl_2dauth <= 3; attempt_impl_2dauth++) {",
                      source)
        self.assertIn("gate_impl_2dauth = await world.run(", source)
        self.assertIn("const worker_impl_2ddocs = agent(", source)
        self.assertIn("const worker_impl_2dtests = agent(", source)

    def test_persona_embedded_from_single_source(self):
        source = compile_sample()
        self.assertIn("const persona: string =", source)
        embedded = json.dumps(persona.TEXT_WORKER_PERSONA,
                              ensure_ascii=False)
        self.assertIn(embedded, source)

    def test_compiled_artifact_zero_cjk_scaffold(self):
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


# —— compiler：依赖成功门 ——

class CompileDependencyGateTest(unittest.TestCase):
    """依赖成功门：只对有批内 depends_on 的块生成；status 与 gate 两个
    条件都在；gaps 逐条记每个不满足的上游；skipped_dependency 结果不
    创建 agent、不发 ask；无依赖块不生成这段判定。"""

    def test_dependency_gate_only_for_blocks_with_in_batch_deps(self):
        source = compile_sample()
        self.assertIn(compiler._ts_ident("skippedDeps", "impl-tests"),
                      source)
        self.assertNotIn(compiler._ts_ident("skippedDeps", "impl-auth"),
                         source)
        self.assertNotIn(compiler._ts_ident("skippedDeps", "impl-docs"),
                         source)

    def test_dependency_gate_conditions_and_gaps(self):
        source = compile_sample()
        dep = 'allResults["impl-auth"]'
        self.assertIn('if (%s.status !== "complete" || (%s.gate !== '
                      '"passed" && %s.gate !== "not_applicable")) {'
                      % (dep, dep, dep), source)
        self.assertIn('skippedDeps_impl_2dtests.push("skipped: impl-auth '
                      'status=" + allResults["impl-auth"].status + '
                      '" gate=" + allResults["impl-auth"].gate);', source)
        self.assertIn('const skipped_impl_2dtests: NodeResult = { '
                      'node_id: "impl-tests", status: '
                      '"skipped_dependency", gate: "not_applicable", '
                      'gate_attempts: 0, changes: [], local_checks: [], '
                      'reassessment: "", gaps: skippedDeps_impl_2dtests };',
                      source)
        tail = source[source.index("skippedDeps_impl_2dtests.push("):]
        report_at = tail.index('report(skipped_impl_2dtests);')
        agent_at = tail.index('const worker_impl_2dtests = agent(')
        self.assertLess(report_at, agent_at)

    def test_dependency_gate_comment_mentions_stage_order(self):
        source = compile_sample()
        self.assertIn(compiler.DEPENDENCY_GATE_COMMENT, source)
        self.assertIn("upstream stages finish before this stage", source)

    def test_multiple_dependencies_each_get_a_gap_line(self):
        nodes = [
            work_unit.new_node("impl-base", "改动基座",
                               ownership=("src/base/**",)),
            work_unit.new_node("impl-base2", "改动基座二",
                               ownership=("src/base2/**",)),
            work_unit.new_node("impl-join", "汇合块",
                               depends_on=("impl-base", "impl-base2"),
                               ownership=("src/join/**",)),
        ]
        source = compiler.compile_workflow(nodes, TASK_CONTEXT)
        ident = compiler._ts_ident("skippedDeps", "impl-join")
        self.assertIn('%s.push("skipped: impl-base status=" '
                      '+ allResults["impl-base"].status + " gate=" '
                      '+ allResults["impl-base"].gate);' % ident, source)
        self.assertIn('%s.push("skipped: impl-base2 status=" '
                      '+ allResults["impl-base2"].status + " gate=" '
                      '+ allResults["impl-base2"].gate);' % ident, source)

    def test_duplicate_depends_on_deduplicated_in_order(self):
        # depends_on 重复同一 id：依赖判定与 skipped gap 各只生成一次，
        # 顺序保持首次出现次序（与 dependency._dep_list 同一口径，L15）
        nodes = [
            work_unit.new_node("impl-b", "改动 B", ownership=("src/b/**",)),
            work_unit.new_node("impl-a", "改动 A", ownership=("src/a/**",)),
            work_unit.new_node("impl-join", "汇合块",
                               depends_on=("impl-b", "impl-a", "impl-b"),
                               ownership=("src/join/**",)),
        ]
        source = compiler.compile_workflow(nodes, TASK_CONTEXT)
        self.assertEqual(source.count('if (allResults["impl-b"].status '
                                      '!== "complete"'), 1)
        self.assertEqual(source.count('if (allResults["impl-a"].status '
                                      '!== "complete"'), 1)
        ident = compiler._ts_ident("skippedDeps", "impl-join")
        self.assertEqual(source.count('%s.push("skipped: impl-b status="'
                                      % ident), 1)
        self.assertEqual(source.count('%s.push("skipped: impl-a status="'
                                      % ident), 1)
        b_at = source.index('%s.push("skipped: impl-b status="' % ident)
        a_at = source.index('%s.push("skipped: impl-a status="' % ident)
        self.assertLess(b_at, a_at)

    def test_node_deps_dedup_and_filter_unit(self):
        # 顺序去重 + 剔除非 str / 空串项（缺失 / 非法 → 空清单）
        node = {"depends_on": ["impl-b", "impl-a", "impl-b", "", 7, None]}
        self.assertEqual(compiler._node_deps(node),
                         ["impl-b", "impl-a"])
        self.assertEqual(compiler._node_deps({}), [])
        self.assertEqual(compiler._node_deps({"depends_on": "nope"}), [])

    def test_transitive_propagation_shape(self):
        # 传递依赖由后续阶段的同一判定传播：B 依赖 A、C 依赖 B——B 与 C
        # 各自生成同一判定（运行时 B skipped 后 C 的判定同样不满足）
        nodes = [
            work_unit.new_node("impl-a", "改动 A", ownership=("src/a/**",)),
            work_unit.new_node("impl-b", "改动 B",
                               depends_on=("impl-a",),
                               ownership=("src/b/**",)),
            work_unit.new_node("impl-c", "改动 C",
                               depends_on=("impl-b",),
                               ownership=("src/c/**",)),
        ]
        source = compiler.compile_workflow(nodes, TASK_CONTEXT)
        self.assertIn(compiler._ts_ident("skippedDeps", "impl-b"), source)
        self.assertIn(compiler._ts_ident("skippedDeps", "impl-c"), source)


# —— compiler：门生成 ——

class CompileGateTest(unittest.TestCase):
    """有门的块：world.run 命令名字面量 + 参数数组 + 有界 for 循环 +
    try / catch；门循环在成员体内、首问之后；重试复用同一个 worker 并
    覆盖六个自述字段；四个分支各有生成代码。"""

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

    def test_gate_pass_branch_records_ordinal(self):
        source = compile_sample()
        self.assertIn('if (gate_impl_2dauth.exitCode === 0) {', source)
        self.assertIn('allResults["impl-auth"].gate = "passed";', source)
        self.assertIn('allResults["impl-auth"].gate_attempts = '
                      'attempt_impl_2dauth;', source)

    def test_gate_exhaust_branch_records_limit_and_failure(self):
        source = compile_sample()
        self.assertIn('if (attempt_impl_2dauth === 3) {', source)
        self.assertIn('allResults["impl-auth"].gate = "failed";', source)
        self.assertIn('allResults["impl-auth"].status = "failed";', source)
        self.assertIn('allResults["impl-auth"].gate_attempts = 3;', source)
        self.assertIn('gateFailures.push("impl-auth: exit code " '
                      '+ gate_impl_2dauth.exitCode);', source)
        self.assertIn('gateFailures.push("impl-tests: exit code " '
                      '+ gate_impl_2dtests.exitCode);', source)

    def test_gate_throw_branch_records_error(self):
        source = compile_sample()
        self.assertIn('let gate_impl_2dauth;', source)
        self.assertIn('allResults["impl-auth"].gate = "error";', source)
        self.assertIn('allResults["impl-auth"].status = "failed";', source)
        self.assertIn('gateFailures.push("impl-auth: gate error: " '
                      '+ String(error));', source)
        # world.run 的窄 try：gate error 分支的 catch 在 world.run 之后、
        # 重试提问之前（重试提问的异常归重试自己的 catch (retryError)，
        # 不误记为门错误）
        run_at = source.index('gate_impl_2dauth = await world.run(')
        gate_catch = source.index("        } catch (error) {", run_at)
        retry_at = source.index(
            'retry_impl_2dauth = await '
            'worker_impl_2dauth.ask<WorkerResult>(', run_at)
        self.assertLess(run_at, gate_catch)
        self.assertLess(gate_catch, retry_at)

    def test_no_gate_block_writes_not_applicable(self):
        source = compile_sample()
        self.assertIn('allResults["impl-docs"] = { node_id: '
                      'result_impl_2ddocs.node_id, status: '
                      'result_impl_2ddocs.status, gate: "not_applicable", '
                      'gate_attempts: 0, changes: result_impl_2ddocs.changes'
                      ', local_checks: result_impl_2ddocs.local_checks, '
                      'reassessment: result_impl_2ddocs.reassessment, '
                      'gaps: result_impl_2ddocs.gaps };', source)
        self.assertNotIn("attempt_impl_2ddocs", source)

    def test_retry_ask_reuses_same_worker_and_overwrites_six_fields(self):
        source = compile_sample()
        self.assertIn("await worker_impl_2dauth.ask<WorkerResult>(", source)
        self.assertIn("gateout_impl_2dauth.slice(-2000)", source)
        self.assertIn("gateerr_impl_2dauth.slice(-4000)", source)
        for field in ("node_id", "status", "changes", "local_checks",
                      "reassessment", "gaps"):
            self.assertIn('allResults["impl-auth"].%s = '
                          'retry_impl_2dauth.%s;' % (field, field), source)
        self.assertIn('report(allResults["impl-auth"]);', source)
        self.assertIn("Gate retry", source)
        self.assertIn("gate command: npm test", source)

    def test_gate_inside_member_after_ask(self):
        source = compile_sample()
        join_at = source.index("await Promise.all([")
        ask_at = source.index('result_impl_2dauth = await '
                              'worker_impl_2dauth.ask<WorkerResult>(')
        gate_at = source.index("// Gate for node impl-auth:")
        self.assertLess(join_at, ask_at)
        self.assertLess(ask_at, gate_at)

    def test_two_gates_ascending_id_order(self):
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


# —— compiler：门循环加固（H9 / H10） ——

class CompileGateHardeningTest(unittest.TestCase):
    """门循环加固：三个终态分支（world.run 抛出 / 通过 / 耗尽）在 break
    前 report；门输出经 typeof 守卫读取（绝不裸 slice）；重试 ask 包在
    自己的 try / catch 里，失败时保住节点结果（gate "failed"、本次
    序号、一条 gap 与一条 gate 失败、report 后跳出）；生成源零
    ?? / ?.。"""

    def auth_gate_section(self, source):
        """样例 DAG 里 impl-auth 的门循环段（到下一个成员注释为止）。"""
        start = source.index("// Gate for node impl-auth:")
        return source[start:source.index("// Node impl-docs", start)]

    def test_terminal_branches_report_before_break(self):
        source = compile_sample()
        gate = self.auth_gate_section(source)
        # gate error 分支：report 紧贴 break 前
        self.assertIn('gateFailures.push("impl-auth: gate error: " '
                      '+ String(error));\n'
                      '          report(allResults["impl-auth"]);\n'
                      "          break;", gate)
        # 通过分支：report 紧贴 break 前
        self.assertIn('allResults["impl-auth"].gate_attempts = '
                      'attempt_impl_2dauth;\n'
                      '          report(allResults["impl-auth"]);\n'
                      "          break;", gate)
        # 耗尽分支：report 紧贴 break 前
        self.assertIn('gateFailures.push("impl-auth: exit code " '
                      '+ gate_impl_2dauth.exitCode);\n'
                      '          report(allResults["impl-auth"]);\n'
                      "          break;", gate)

    def test_gate_section_report_count(self):
        # 门循环段的 report：三个终态分支 + 重试 catch + 六字段覆盖后，
        # 共 5 处
        source = compile_sample()
        gate = self.auth_gate_section(source)
        self.assertEqual(gate.count('report(allResults["impl-auth"]);'), 5)

    def test_gate_output_read_through_typeof_guards(self):
        source = compile_sample()
        gate = self.auth_gate_section(source)
        self.assertIn('const gateout_impl_2dauth: string = typeof '
                      'gate_impl_2dauth.stdout === "string" ? '
                      'gate_impl_2dauth.stdout : "";', gate)
        self.assertIn('const gateerr_impl_2dauth: string = typeof '
                      'gate_impl_2dauth.stderr === "string" ? '
                      'gate_impl_2dauth.stderr : "";', gate)
        # 守卫行在 log 之后、重试 try 之前；裸 slice 不复存在
        log_at = gate.index('log("Gate failed for node impl-auth')
        guard_out_at = gate.index("const gateout_impl_2dauth")
        guard_err_at = gate.index("const gateerr_impl_2dauth")
        retry_try_at = gate.index("let retry_impl_2dauth: WorkerResult;")
        self.assertLess(log_at, guard_out_at)
        self.assertLess(guard_out_at, guard_err_at)
        self.assertLess(guard_err_at, retry_try_at)
        self.assertNotIn("gate_impl_2dauth.stdout.slice", gate)
        self.assertNotIn("gate_impl_2dauth.stderr.slice", gate)

    def test_retry_ask_inside_own_try_catch(self):
        source = compile_sample()
        gate = self.auth_gate_section(source)
        self.assertIn("let retry_impl_2dauth: WorkerResult;", gate)
        self.assertIn("retry_impl_2dauth = await worker_impl_2dauth"
                      ".ask<WorkerResult>(", gate)
        self.assertIn("        } catch (retryError) {", gate)
        for line in (
                '          allResults["impl-auth"].gate = "failed";',
                '          allResults["impl-auth"].status = "failed";',
                '          allResults["impl-auth"].gate_attempts = '
                'attempt_impl_2dauth;',
                '          allResults["impl-auth"].gaps.push("gate '
                'retry could not run: " + String(retryError));',
                '          gateFailures.push("impl-auth: gate retry '
                'error: " + String(retryError));',
                '          report(allResults["impl-auth"]);',
                "          break;"):
            self.assertIn(line, gate)
        # catch (retryError) 在 ask 之后、六字段覆盖之前
        ask_at = gate.index("retry_impl_2dauth = await")
        catch_at = gate.index("} catch (retryError) {")
        overwrite_at = gate.index('allResults["impl-auth"].node_id = '
                                  'retry_impl_2dauth.node_id;')
        self.assertLess(ask_at, catch_at)
        self.assertLess(catch_at, overwrite_at)

    def test_retry_ask_text_expression_unchanged(self):
        # ask 表达式仍是 prefix + 输出尾 + separator + 输出尾 + suffix
        # （两路输出都在时，运行时求值逐字节同旧——out / err 只是经
        # typeof 守卫兜底了非字符串形态）
        source = compile_sample()
        retry = persona.build_retry_ask(sample_nodes()[0], TASK_CONTEXT)
        gate = self.auth_gate_section(source)
        expected = (
            compiler._ts_string(retry["prefix"])
            + " + gateout_impl_2dauth.slice(-2000) + "
            + compiler._ts_string(retry["separator"])
            + " + gateerr_impl_2dauth.slice(-4000) + "
            + compiler._ts_string(retry["suffix"]))
        self.assertIn(expected, gate)

    def test_no_nullish_or_optional_chain_in_source(self):
        # 生成源不出现 ?? / ?.（宿主编译器的支持面未验证；防空值一律
        # 显式条件，如 typeof 守卫）
        source = compile_sample()
        self.assertNotIn("??", source)
        self.assertNotIn("?.", source)


# —— compiler：worker ask 兜底 ——

class CompileWorkerAskFallbackTest(unittest.TestCase):
    """worker ask 抛出 / 被拒（含结果校验失败）→ failed 结果兜底并跳过
    门；成员兜底 catch 覆盖其余一切异常。"""

    def test_ask_throw_fallback_shape(self):
        source = compile_sample()
        self.assertIn('const failed_impl_2dauth: NodeResult = { node_id: '
                      '"impl-auth", status: "failed", gate: '
                      '"not_applicable", gate_attempts: 0, changes: [], '
                      'local_checks: [], reassessment: "", gaps: '
                      '["worker failed: " + String(error)] };', source)
        self.assertIn('allResults["impl-auth"] = failed_impl_2dauth;',
                      source)
        self.assertIn("report(failed_impl_2dauth);", source)

    def test_fallback_skips_gate_loop(self):
        source = compile_sample()
        ask_catch = source.index("      } catch (error) {")
        gate_comment = source.index("// Gate for node impl-auth:")
        between = source[ask_catch:gate_comment]
        self.assertIn("return;", between)
        self.assertIn('allResults["impl-auth"] = failed_impl_2dauth;',
                      between)

    def test_member_catch_all_fallback(self):
        source = compile_sample()
        self.assertIn(compiler.MEMBER_CATCH_COMMENT, source)
        after = source[source.index(compiler.MEMBER_CATCH_COMMENT):]
        self.assertIn('allResults["impl-auth"] = failed_impl_2dauth;',
                      after)

    def test_no_gate_block_has_two_catch_pairs(self):
        # 无门块恰两对 catch（首问兜底 + 成员兜底）；带门块多门循环的两
        # 对（world.run 的 error + 重试的 retryError），共四对
        source = compile_sample()
        plain = source[source.index("// Node impl-docs (actor label"):]
        plain = plain[:plain.index("// == Stage 2")]
        self.assertEqual(plain.count("} catch (error) {"), 2)
        gated = source[source.index("// Node impl-auth (actor label"):]
        gated = gated[:gated.index("// Node impl-docs")]
        self.assertEqual(gated.count("} catch (error) {"), 3)
        self.assertEqual(gated.count("} catch (retryError) {"), 1)


# —— compiler：max_gate_attempts 钳制 ——

class CompileMaxGateAttemptsTest(unittest.TestCase):
    """max_gate_attempts：块显式值优先但不超过编译上限；非法值拒绝。"""

    def test_block_explicit_3_cap_2_clamps_to_2(self):
        source = compile_sample_with_cap(2)
        self.assertIn("attempt_impl_2dauth <= 2", source)
        self.assertIn("attempt_impl_2dtests <= 2", source)

    def test_block_explicit_3_cap_5_keeps_3(self):
        source = compile_sample_with_cap(5)
        self.assertIn("attempt_impl_2dauth <= 3", source)
        self.assertIn("attempt_impl_2dtests <= 2", source)

    def test_cap_none_keeps_block_values(self):
        source = compile_sample_with_cap(None)
        self.assertIn("attempt_impl_2dauth <= 3", source)
        self.assertIn("attempt_impl_2dtests <= 2", source)

    def test_cap_invalid_values_rejected(self):
        for value in (0, 6, True, "3", 2.5):
            with self.assertRaises(compiler.WorkflowCompileError):
                compiler.compile_workflow(sample_nodes(), TASK_CONTEXT,
                                          max_gate_attempts=value)
        # 边界值 1 与 5 合法
        for value in (1, 5):
            compiler.compile_workflow(sample_nodes(), TASK_CONTEXT,
                                      max_gate_attempts=value)

    def test_cap_boundary_values_compile(self):
        # cap=5：impl-auth 显式 3 → min(3, 5) = 3；impl-tests 缺省 2 → 2
        source = compile_sample_with_cap(5)
        self.assertIn("attempt_impl_2dauth <= 3", source)
        self.assertIn("attempt_impl_2dtests <= 2", source)
        # cap=1：两块都钳到 1
        source = compile_sample_with_cap(1)
        self.assertIn("attempt_impl_2dauth <= 1", source)
        self.assertIn("attempt_impl_2dtests <= 1", source)


# —— compiler：restrictions ——

class CompileRestrictionsTest(unittest.TestCase):
    """task_context["restrictions"]：逐条出现在每块 ask 文本末尾；形状
    不对 → WorkflowCompileError；缺省（键缺失 / 空列表）不加这一段。"""

    def test_restrictions_appended_to_every_ask(self):
        context = dict(TASK_CONTEXT)
        context["restrictions"] = ["Do not push.",
                                   "Do not download anything."]
        source = compiler.compile_workflow(sample_nodes(), context)
        self.assertEqual(source.count("- Do not push."), 3)
        self.assertEqual(source.count("- Do not download anything."), 3)
        self.assertEqual(source.count("Policy restrictions"), 3)

    def test_restrictions_absent_no_section(self):
        source = compile_sample()
        self.assertNotIn("Policy restrictions", source)
        ask = persona.build_ask(sample_nodes()[0], TASK_CONTEXT)
        self.assertNotIn("Policy restrictions", ask)

    def test_restrictions_shape_rejected(self):
        for bad in ("nope", 7, ["ok", ""], ["ok", 7], [None], {"a": 1}):
            context = dict(TASK_CONTEXT)
            context["restrictions"] = bad
            with self.assertRaises(compiler.WorkflowCompileError):
                compiler.compile_workflow(sample_nodes(), context)

    def test_build_ask_restrictions_section_at_end(self):
        context = dict(TASK_CONTEXT)
        context["restrictions"] = ["Do not push."]
        ask = persona.build_ask(sample_nodes()[0], context)
        self.assertIn("Policy restrictions", ask)
        lines = ask.splitlines()
        self.assertEqual(lines[-1], "- Do not push.")

    def test_build_ask_empty_restrictions_no_section(self):
        context = dict(TASK_CONTEXT)
        context["restrictions"] = []
        ask = persona.build_ask(sample_nodes()[0], context)
        self.assertNotIn("Policy restrictions", ask)


# —— compiler：终段与空 DAG ——

class CompileFinalSectionTest(unittest.TestCase):
    """终段 artifact.markdown 报告（每块 gate 行）+ 聚合 return；空 DAG
    只生成头部与 return。"""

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

    def test_final_report_gate_line_per_block(self):
        source = compile_sample()
        tail = source[source.index("// == Final report =="):]
        self.assertIn('if (result.gate === "passed") {', tail)
        self.assertIn('reportLines.push("gate: passed (attempt " + '
                      'result.gate_attempts + ")");', tail)
        self.assertIn('} else if (result.gate === "failed") {', tail)
        self.assertIn('reportLines.push("gate: failed");', tail)
        self.assertIn('} else if (result.gate === "error") {', tail)
        self.assertIn('reportLines.push("gate: error");', tail)
        self.assertIn("} else {", tail)
        self.assertIn('reportLines.push("gate: not applicable");', tail)

    def test_final_report_loops_over_all_ids(self):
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
                        "sh.EXE", "bash.cmd", "bash.bat", "bash.com",
                        # csh 族 / ksh / fish / ash / busybox 同判：
                        # 裸名 / 路径前缀 / 后缀（含大写变体）三种形态
                        "csh", "tcsh", "ksh", "fish", "ash", "busybox",
                        "/bin/csh", "/usr/bin/tcsh", "/bin/ksh",
                        "/usr/bin/fish", "/bin/ash", "/bin/busybox",
                        "csh.exe", "tcsh.bat", "ksh.com", "fish.EXE",
                        "ash.exe", "busybox.exe"):
            with self.assertRaises(compiler.WorkflowCompileError):
                compiler.compile_workflow(
                    [node_dict({"gate": [command, "-c", "x"]})],
                    TASK_CONTEXT)

    def test_new_interpreter_lookalikes_pass(self):
        """非解释器名不被新名单误伤：fishy / ashtray / busybox-ng（含新
        名作子串或前缀，但整段不恰等）照样编译进 world.run。"""
        for command in ("fishy", "ashtray", "busybox-ng"):
            source = compiler.compile_workflow(
                [node_dict({"gate": [command, "check"]})], TASK_CONTEXT)
            self.assertIn('world.run("%s", ["check"], '
                          "{ output: { tail: 16384 } });" % command, source)

    def test_suffixed_non_interpreter_passes(self):
        source = compiler.compile_workflow(
            [node_dict({"gate": ["npm.cmd", "run", "lint"]})], TASK_CONTEXT)
        self.assertIn('world.run("npm.cmd", ["run", "lint"], '
                      "{ output: { tail: 16384 } });", source)

    def test_safe_gate_passes_and_lands_in_source(self):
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
        for value in (1, 5):
            source = compiler.compile_workflow(
                [node_dict({"gate": ["npm", "test"],
                            "max_attempts": value})], TASK_CONTEXT)
            self.assertIn("attempt_impl_2dx <= %d" % value, source)


# —— compiler：注释边界卫生 与 id 派生变量名 ——

class CompileCommentSanitizationTest(unittest.TestCase):
    """节点 id 格式由 validate_node 把关（非法 id 编译期拒绝）；合法 id
    进入生成源 // 注释前经 _comment_text 折叠空白；代码位经 _ts_string
    转义保留原文；变量名经 _ts_ident 无歧义编码。"""

    HOSTILE_OBJECTIVE = "bad\n objective\ttext"

    def hostile_source(self):
        nodes = [work_unit.new_node("impl-hostile", self.HOSTILE_OBJECTIVE,
                                    ownership=("src/h/**",))]
        return compiler.compile_workflow(nodes, TASK_CONTEXT)

    def test_invalid_node_id_rejected_at_compile(self):
        for bad_id in ("a_b", "-a", "a b", "a.b", "bad\nid", "a/b"):
            node = {"id": bad_id, "objective": "目标", "depends_on": [],
                    "ownership": ["src/h/**"]}
            with self.assertRaises(compiler.WorkflowCompileError) as caught:
                compiler.compile_workflow([node], TASK_CONTEXT)
            self.assertIn("node.id", str(caught.exception))

    def test_ts_ident_encoding_unambiguous(self):
        self.assertEqual(compiler._ts_ident("worker", "a-b"),
                         "worker_a_2db")
        self.assertEqual(compiler._ts_ident("worker", "a_b"),
                         "worker_a_5fb")
        self.assertEqual(compiler._ts_ident("worker", "impl-auth"),
                         "worker_impl_2dauth")
        self.assertEqual(compiler._ts_ident("worker", "n1"),
                         "worker_n1")
        ids = ["a-b", "a_b", "a2db", "a b", "a.b", "a_2db", "aBd"]
        derived = [compiler._ts_ident("worker", node_id)
                   for node_id in ids]
        self.assertEqual(len(set(derived)), len(derived))

    def test_ts_string_escapes_line_separators(self):
        # U+2028 / U+2029 在 JSON 字符串里合法、在 ES2019 之前的
        # JavaScript 字符串字面量里非法 → 单独转义（spec 验证锚）
        self.assertEqual(compiler._ts_string("x\u2028y\u2029"),
                         '"x\\u2028y\\u2029"')
        # 其余转义行为不变（引号 / 反斜杠 / 换行）
        self.assertEqual(compiler._ts_string("abc"), '"abc"')
        self.assertEqual(compiler._ts_string('a"b\\c\nd'),
                         '"a\\"b\\\\c\\nd"')

    def test_ts_string_escapes_through_compile(self):
        # 端到端：objective 带两个行分隔符 → 生成源里只有 \u2028 /
        # \u2029 转义形态，无裸字符
        node = work_unit.new_node(
            "impl-sep", "before\u2028after\u2029end",
            ownership=("src/sep/**",))
        source = compiler.compile_workflow([node], TASK_CONTEXT)
        self.assertNotIn("\u2028", source)
        self.assertNotIn("\u2029", source)
        self.assertIn("before\\u2028after\\u2029end", source)

    def test_hostile_label_folds_in_comments(self):
        source = self.hostile_source()
        self.assertIn('phase("bad objective text")', source)
        self.assertIn(compiler.NODE_COMMENT_TEMPLATE
                      % ("impl-hostile", "impl-hostile"), source)
        self.assertIn('allResults["impl-hostile"]', source)
        self.assertIn("const worker_impl_2dhostile = agent(", source)
        for char in ("\r", "\x0b", "\x0c", "\t"):
            self.assertNotIn(char, source)

    def test_plain_node_id_comment_output_unchanged(self):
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
        nodes = [
            work_unit.new_node("impl-wide", "范围歧义的目标",
                               ownership=("**",)),
        ]
        with self.assertRaises(ownership.OwnershipConflictError):
            compiler.compile_workflow(nodes, TASK_CONTEXT)

    def test_overlapping_scopes_serialized_not_error(self):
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
    """v3 人设锚点与禁词；build_ask 的 WorkerResult 契约、gate 声明与
    restrictions 追加；build_retry_ask 三键含节点 id 与命令全文。"""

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
        self.assertNotIn("routing decisions",
                         persona.TEXT_WORKER_PERSONA)

    def test_persona_gate_retry_discipline(self):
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

    def test_build_ask_worker_result_contract(self):
        # 返回契约改为 WorkerResult 六字段，并写明 gate 的归属与
        # local_check 的自跑要求
        ask = persona.build_ask(sample_nodes()[0], TASK_CONTEXT)
        self.assertIn("Result contract (the returned value must strictly "
                      "match the WorkerResult structure):", ask)
        self.assertIn("The workflow runs the gate after you return; you "
                      "do not report gate (the returned value has no gate "
                      "field). Before you return, run every item of the "
                      "local_check yourself and record the results in "
                      "local_checks.", ask)
        self.assertNotIn("NodeResult", ask)

    def test_build_ask_gate_section_declared(self):
        node = sample_nodes()[0]
        ask = persona.build_ask(node, TASK_CONTEXT)
        self.assertIn("- command: npm test", ask)
        self.assertIn("- allowed attempts: 3", ask)

    def test_build_ask_gate_attempts_capped_by_policy(self):
        # ask 文本里的尝试次数套用策略上限：块声明 5、上限 2 →
        # allowed attempts: 2；门循环上界同口径（编译器传同一上限）
        node = work_unit.new_node(
            "impl-capped", "带门块", ownership=("src/capped/**",),
            gate=("npm", "test"), max_attempts=5)
        ask = persona.build_ask(node, TASK_CONTEXT, max_gate_attempts=2)
        self.assertIn("- allowed attempts: 2", ask)
        self.assertNotIn("allowed attempts: 5", ask)
        source = compiler.compile_workflow([node], TASK_CONTEXT,
                                           max_gate_attempts=2)
        self.assertIn(
            "for (let attempt_impl_2dcapped = 1;"
            " attempt_impl_2dcapped <= 2;",
            source)

    def test_build_ask_gate_attempts_uncapped(self):
        # 不传上限 → ask 文本按块声明报告（5）
        node = work_unit.new_node(
            "impl-uncapped", "带门块", ownership=("src/uncapped/**",),
            gate=("npm", "test"), max_attempts=5)
        ask = persona.build_ask(node, TASK_CONTEXT)
        self.assertIn("- allowed attempts: 5", ask)

    def test_build_ask_gate_attempts_default_capped_at_one(self):
        # 块未声明（缺省 2）、上限 1 → allowed attempts: 1；门循环
        # 上界同口径
        node = work_unit.new_node(
            "impl-one", "带门块", ownership=("src/one/**",),
            gate=("npm", "test"))
        ask = persona.build_ask(node, TASK_CONTEXT, max_gate_attempts=1)
        self.assertIn("- allowed attempts: 1", ask)
        source = compiler.compile_workflow([node], TASK_CONTEXT,
                                           max_gate_attempts=1)
        self.assertIn(
            "for (let attempt_impl_2done = 1; attempt_impl_2done <= 1;",
            source)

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


# —— 导入冒烟 ——

class ImportSmokeTest(unittest.TestCase):
    """包可独立导入；包级重导出与子模块同源。"""

    def test_package_and_submodules_importable(self):
        import runtime.workflow as package
        from runtime.workflow import compiler as compiler_module
        from runtime.workflow import persona as persona_module
        self.assertIs(package.compile_workflow,
                      compiler_module.compile_workflow)
        self.assertIs(package.WorkflowCompileError,
                      compiler_module.WorkflowCompileError)
        self.assertIs(package.TEXT_WORKER_PERSONA,
                      persona_module.TEXT_WORKER_PERSONA)
        self.assertIs(package.build_ask, persona_module.build_ask)


if __name__ == "__main__":
    unittest.main()
