#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""runtime.state v3 任务状态层单元测试。

运行：
    cd <repo_root> && PYTHONUTF8=1 python3 -m unittest tests.test_state -v

覆盖：
    - 路径函数与 normalize_task_id（只认 task_id；缺失 / 空 / 非法
      格式报错）；
    - validate_state：缺任一必填键报错；各键规则正例与反例（blocks
      节点错误前缀、workflow_runs 元素多键 / 少键、validation 与
      review 键集不匹配、resume.count > max、strict + final_review=
      False 交叉约束、worker_model 无 '/'）；
    - new_task_state 初始形状（resume 三种来源：None / 部分键 dict /
      完整 dict；blocks 非 list 抛 TypeError）；
    - 仓库根绑定三函数；
    - save_state / load_state 往返、JSON 损坏抛 ValueError、目录与
      内容 task_id 不一致拒绝；
    - update_task_state：缺失且 allow_missing=False 报错、mutate 返
      回非 dict 报错、非法迁移被拒、同态幂等放行、终态不可变；
    - discover_tasks 四分类，含「未知 status 归入 corrupt」。

仅 Python 3 标准库（unittest + tempfile），零第三方依赖。
"""

import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "plugins" / "glm-conductor"))

from runtime import messages, state, work_unit  # noqa: E402


# —— 测试夹具 ——

VALID_MODEL = "account:team-a/GLM-5.3-Flash"


def demo_node(node_id="build", deps=()):
    """构造合法静态节点（经 work_unit.new_node 正门）。"""
    return work_unit.new_node(
        node_id, "实现 %s 节点" % node_id,
        depends_on=deps, ownership=("src/%s.py" % node_id,))


class TempRepoTest(unittest.TestCase):
    """提供每测试隔离的临时仓库根。"""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.repo = self._tmp.name


def make_state(**overrides):
    """构造合法 v3 全字段 state（overrides 逐键覆盖）。"""
    st = state.new_task_state(
        "w1-demo-task", "验证 v3 状态层", repository_root="C:/glm-under-test",
        blocks=[demo_node("build"), demo_node("check", ("build",))],
        worker_model=VALID_MODEL)
    for key, value in overrides.items():
        st[key] = value
    return st


# —— 1. 路径函数与任务标识归一 ——

class TestPathFunctions(TempRepoTest):

    def test_path_layout(self):
        expected = (Path(self.repo) / ".glm-conductor" / "tasks"
                    / "tid-1" / "state.json")
        self.assertEqual(state.state_path(self.repo, "tid-1"), expected)
        self.assertEqual(state.task_dir(self.repo, "tid-1"),
                         expected.parent)
        self.assertEqual(state.tasks_root(self.repo),
                         Path(self.repo) / ".glm-conductor" / "tasks")

    def test_normalize_task_id_ok(self):
        self.assertEqual(state.normalize_task_id({"task_id": "ok-1"}), "ok-1")

    def test_normalize_task_id_rejects(self):
        for bad in ({}, {"CONTINUITY_ID": "legacy"}, {"TASK_ID": "upper"},
                    {"task_id": ""}, {"task_id": 42}, {"task_id": None},
                    "not-a-dict", 7, None):
            with self.assertRaises(ValueError, msg=repr(bad)):
                state.normalize_task_id(bad)


# —— 2. validate_state —— 

class TestValidateState(TempRepoTest):

    def test_full_schema_valid(self):
        """全字段构造 → 零错误。"""
        self.assertEqual(state.validate_state(make_state()), [])

    def test_each_missing_required_key_reported(self):
        """缺任一必填键恰报一条缺键错误。"""
        for key in ("task_id", "goal", "repository", "blocks", "status",
                    "assure", "final_review", "fix_rounds", "workflow_runs",
                    "validation", "review", "resume", "worker_model"):
            st = make_state()
            del st[key]
            errors = state.validate_state(st)
            self.assertIn(
                messages.STATE_MISSING_REQUIRED_KEY % key, errors,
                "missing key %r not reported: %r" % (key, errors))

    def test_status_vocabulary(self):
        for ok in ("active", "waiting_user", "completed", "cancelled",
                   "failed"):
            self.assertEqual(state.validate_state(make_state(status=ok)), [])
        for bad in ("waiting_quota", "blocked", "executing", "", None, 7):
            errors = state.validate_state(make_state(status=bad))
            self.assertEqual(len(errors), 1, repr(errors))
            self.assertIn("status", errors[0])

    def test_assure_vocabulary_and_strict_cross_constraint(self):
        for ok in ("standard", "strict"):
            self.assertEqual(state.validate_state(make_state(assure=ok)), [])
        errors = state.validate_state(make_state(assure="high"))
        self.assertEqual(len(errors), 1, repr(errors))
        self.assertIn("assure", errors[0])
        # strict + final_review=False → 交叉约束错误
        errors = state.validate_state(
            make_state(assure="strict", final_review=False))
        self.assertEqual(
            errors, [messages.STATE_ASSURE_STRICT_FINAL_REVIEW_REQUIRED])
        # strict + final_review=True → 合法
        self.assertEqual(
            state.validate_state(
                make_state(assure="strict", final_review=True)), [])

    def test_final_review_bool_required(self):
        for bad in (None, 1, 0, "true"):
            errors = state.validate_state(make_state(final_review=bad))
            self.assertEqual(
                errors, [messages.STATE_FINAL_REVIEW_INVALID], repr(bad))
        for ok in (True, False):
            self.assertEqual(
                state.validate_state(make_state(final_review=ok)), [])

    def test_fix_rounds_nonneg_int(self):
        for bad in (-1, True, False, "0", None):
            errors = state.validate_state(make_state(fix_rounds=bad))
            self.assertEqual(
                errors, [messages.STATE_FIX_ROUNDS_INVALID], repr(bad))
        self.assertEqual(state.validate_state(make_state(fix_rounds=0)), [])
        self.assertEqual(state.validate_state(make_state(fix_rounds=3)), [])

    def test_worker_model_shape(self):
        for bad in ("flash", "", None, "a b/c", "a\tb/c", 42):
            errors = state.validate_state(make_state(worker_model=bad))
            self.assertEqual(
                errors, [messages.STATE_WORKER_MODEL_INVALID], repr(bad))
        for ok in ("account:t/m", "prov/model", "a/b/c"):
            self.assertEqual(
                state.validate_state(make_state(worker_model=ok)), [])

    def test_blocks_node_error_prefix_and_graph(self):
        """节点级错误带 blocks[i]. 前缀；整图错误 nodes[i] 改写 blocks[i]。"""
        st = make_state()
        st["blocks"] = [{"id": "x"}]  # 缺 objective
        errors = state.validate_state(st)
        self.assertTrue(
            any(error.startswith("blocks[0].") for error in errors),
            repr(errors))
        dup = [demo_node("x"), demo_node("x2")]
        dup[1]["id"] = "x"
        st["blocks"] = dup
        errors = state.validate_state(st)
        self.assertTrue(
            any(error.startswith("blocks.") for error in errors),
            repr(errors))

    def test_blocks_empty_list_valid(self):
        self.assertEqual(
            state.validate_state(make_state(blocks=[])), [])

    def test_blocks_not_array(self):
        errors = state.validate_state(make_state(blocks={"id": "x"}))
        self.assertEqual(errors, [messages.STATE_BLOCKS_NOT_ARRAY])

    def test_workflow_runs_entries(self):
        good_run = {"run_id": "r1", "kind": "implement",
                    "resumed_from": None,
                    "recorded_at": "2026-01-01T00:00:00.000+00:00"}
        st = make_state(workflow_runs=[good_run])
        self.assertEqual(state.validate_state(st), [])
        # 少键
        st = make_state(workflow_runs=[good_run, {"run_id": "r2"}])
        errors = state.validate_state(st)
        self.assertTrue(
            any("workflow_runs[1]" in error for error in errors), repr(errors))
        # 多键
        extra = dict(good_run, extra_key=1)
        errors = state.validate_state(make_state(workflow_runs=[extra]))
        self.assertTrue(
            any("exactly the keys" in error for error in errors),
            repr(errors))
        # kind 词汇
        bad_kind = dict(good_run, kind="deploy")
        errors = state.validate_state(make_state(workflow_runs=[bad_kind]))
        self.assertTrue(
            any("workflow_runs[0].kind" in error for error in errors),
            repr(errors))
        # run_id / recorded_at 空
        errors = state.validate_state(make_state(workflow_runs=[
            {"run_id": "", "kind": "fix", "resumed_from": None,
             "recorded_at": "x"}]))
        self.assertTrue(
            any("workflow_runs[0].run_id" in error for error in errors),
            repr(errors))
        # resumed_from 空 str 拒绝（None 合法）
        errors = state.validate_state(make_state(workflow_runs=[
            {"run_id": "r", "kind": "fix", "resumed_from": "",
             "recorded_at": "x"}]))
        self.assertTrue(
            any("workflow_runs[0].resumed_from" in error for error in errors),
            repr(errors))
        # 非 dict 元素
        errors = state.validate_state(make_state(workflow_runs=["nope"]))
        self.assertTrue(
            any("workflow_runs[0] must be a JSON object" in error
                for error in errors), repr(errors))

    def test_validation_block(self):
        good = {"status": "passed",
                "change_id": "sha256:" + "0" * 16,
                "summary": "ok", "commands": [],
                "recorded_at": "2026-01-01T00:00:00.000+00:00"}
        self.assertEqual(
            state.validate_state(make_state(validation=good)), [])
        # 键集不匹配（少键 / 多键）
        errors = state.validate_state(make_state(
            validation={"status": None}))
        self.assertTrue(
            any("exactly the keys" in error for error in errors),
            repr(errors))
        errors = state.validate_state(make_state(validation=dict(
            good, extra=1)))
        self.assertTrue(
            any("exactly the keys" in error for error in errors),
            repr(errors))
        # status 词汇
        errors = state.validate_state(make_state(validation=dict(
            good, status="skipped")))
        self.assertTrue(
            any("validation.status" in error for error in errors),
            repr(errors))
        # 字段 None 合法；空 str 拒绝
        errors = state.validate_state(make_state(validation=dict(
            good, change_id=""))
        )
        self.assertTrue(
            any("validation.change_id" in error for error in errors),
            repr(errors))
        # commands 空 str 项拒绝
        errors = state.validate_state(make_state(validation=dict(
            good, commands=["ok", ""]))
        )
        self.assertTrue(
            any("validation.commands[1]" in error for error in errors),
            errors)

    def test_review_block(self):
        good = {"reviewer": "glm-reviewer", "verdict": "ship",
                "change_id": "sha256:" + "0" * 16, "findings": None,
                "round": 0}
        self.assertEqual(
            state.validate_state(make_state(review=good)), [])
        # 键集不匹配
        errors = state.validate_state(make_state(review={"reviewer": None}))
        self.assertTrue(
            any("exactly the keys" in error for error in errors),
            repr(errors))
        # verdict 词汇
        errors = state.validate_state(make_state(review=dict(
            good, verdict="needs-work")))
        self.assertTrue(
            any("review.verdict" in error for error in errors), repr(errors))
        # round 负数 / bool 拒绝；None 合法
        for bad in (-1, True):
            errors = state.validate_state(make_state(review=dict(
                good, round=bad)))
            self.assertTrue(
                any("review.round" in error for error in errors),
                repr(bad))
        self.assertEqual(
            state.validate_state(make_state(review=dict(good, round=None))),
            [])

    def test_review_verdict_pending_is_valid(self):
        """pending 是合法裁决（S2：终审进行中放行依赖该词汇）。"""
        self.assertIn("pending", state.REVIEW_VERDICTS)
        pending = {"reviewer": "glm-reviewer", "verdict": "pending",
                   "change_id": "sha256:" + "0" * 16, "findings": None,
                   "round": 0}
        self.assertEqual(
            state.validate_state(make_state(review=pending)), [])
        # 词汇之外的词仍报错
        errors = state.validate_state(make_state(review=dict(
            pending, verdict="needs-work")))
        self.assertTrue(
            any("review.verdict" in error for error in errors),
            repr(errors))

    def test_resume_block(self):
        good = {"mode": "auto", "max": 2, "count": 1, "carrier_id": "c",
                "wake_at": "w", "armed_at": "t", "wake_state": "armed"}
        self.assertEqual(
            state.validate_state(make_state(resume=good)), [])
        # 键集不匹配
        errors = state.validate_state(make_state(resume={"mode": "manual"}))
        self.assertTrue(
            any("exactly the keys" in error for error in errors),
            repr(errors))
        # mode 词汇
        errors = state.validate_state(make_state(resume=dict(
            good, mode="until_done")))
        self.assertTrue(
            any("resume.mode" in error for error in errors), repr(errors))
        # count > max
        errors = state.validate_state(make_state(resume=dict(
            good, count=3, max=2)))
        self.assertEqual(
            errors, [messages.STATE_RESUME_BUDGET_INVARIANT % (3, 2)])
        # count/max bool 拒绝
        errors = state.validate_state(make_state(resume=dict(
            good, count=True)))
        self.assertTrue(
            any("resume.count" in error for error in errors), repr(errors))
        # wake_state 词汇
        errors = state.validate_state(make_state(resume=dict(
            good, wake_state="waiting"))
        )
        self.assertTrue(
            any("resume.wake_state" in error for error in errors),
            repr(errors))
        # carrier 字段空 str 拒绝、None 合法
        errors = state.validate_state(make_state(resume=dict(
            good, wake_at="")))
        self.assertTrue(
            any("resume.wake_at" in error for error in errors), repr(errors))
        manual = {"mode": "manual", "max": 0, "count": 0,
                  "carrier_id": None, "wake_at": None, "armed_at": None,
                  "wake_state": "none"}
        self.assertEqual(
            state.validate_state(make_state(resume=manual)), [])

    def test_unknown_top_keys_ignored(self):
        st = make_state()
        st["future_key"] = {"whatever": 1}
        self.assertEqual(state.validate_state(st), [])

    def test_non_dict_state(self):
        self.assertEqual(state.validate_state("nope"),
                         [messages.STATE_NOT_OBJECT])


# —— 3. new_task_state ——

class TestNewTaskState(TempRepoTest):

    def test_initial_shape(self):
        st = state.new_task_state(
            "t-new", "goal", repository_root=self.repo, blocks=[],
            worker_model=VALID_MODEL)
        self.assertEqual(st["task_id"], "t-new")
        self.assertEqual(st["status"], "active")
        self.assertEqual(st["assure"], "standard")
        self.assertIs(st["final_review"], True)
        self.assertEqual(st["fix_rounds"], 0)
        self.assertEqual(st["workflow_runs"], [])
        self.assertEqual(
            st["validation"], {"status": None, "change_id": None,
                               "summary": None, "commands": None,
                               "recorded_at": None})
        self.assertEqual(
            st["review"], {"reviewer": None, "verdict": None,
                           "change_id": None, "findings": None,
                           "round": None})
        self.assertEqual(
            st["resume"], {"mode": "manual", "max": 0, "count": 0,
                           "carrier_id": None, "wake_at": None,
                           "armed_at": None, "wake_state": "none"})
        # v3 P1-C：免确认是仓库级配置，任务 schema 不再携带该字段
        self.assertNotIn("auto_approve_workflow", st)
        self.assertEqual(
            st["repository"], {"root": str(Path(self.repo).resolve())})

    def test_resume_from_none(self):
        st = state.new_task_state(
            "t-resume-none", "g", repository_root=self.repo,
            worker_model=VALID_MODEL)
        self.assertEqual(
            st["resume"], {"mode": "manual", "max": 0, "count": 0,
                           "carrier_id": None, "wake_at": None,
                           "armed_at": None, "wake_state": "none"})

    def test_resume_from_partial_dict(self):
        st = state.new_task_state(
            "t-resume-partial", "g", repository_root=self.repo,
            worker_model=VALID_MODEL, resume={"mode": "auto"})
        self.assertEqual(st["resume"]["mode"], "auto")
        self.assertEqual(st["resume"]["max"], 0)
        self.assertEqual(st["resume"]["count"], 0)
        self.assertEqual(st["resume"]["wake_state"], "none")

    def test_resume_from_full_dict(self):
        st = state.new_task_state(
            "t-resume-full", "g", repository_root=self.repo,
            worker_model=VALID_MODEL, resume={"mode": "auto", "max": 3})
        self.assertEqual(st["resume"]["mode"], "auto")
        self.assertEqual(st["resume"]["max"], 3)
        self.assertEqual(st["resume"]["count"], 0)
        self.assertEqual(st["resume"]["carrier_id"], None)
        self.assertEqual(st["resume"]["wake_state"], "none")

    def test_blocks_type_error(self):
        for bad in ("nope", 7, {"id": "x"}):
            with self.assertRaises(TypeError):
                state.new_task_state(
                    "t-bad-blocks", "g", repository_root=self.repo,
                    blocks=bad, worker_model=VALID_MODEL)

    def test_worker_model_keyword_only_required(self):
        with self.assertRaises(TypeError):
            # 缺 worker_model 必填关键字参数
            state.new_task_state("t-no-model", "g", repository_root=self.repo)

    def test_repository_root_required(self):
        with self.assertRaises(TypeError):
            state.new_task_state("t-no-root", "g", worker_model=VALID_MODEL)


# —— 4. 仓库根绑定三函数 ——

class TestRepositoryRootBinding(TempRepoTest):

    def test_bind_read_resolve(self):
        st = {"repository": {}}
        state.bind_repository_root(st, self.repo)
        self.assertEqual(
            st["repository"]["root"], str(Path(self.repo).resolve()))
        self.assertEqual(
            state.bound_repository_root(st),
            str(Path(self.repo).resolve()))
        self.assertEqual(
            state.resolve_repository_root(st, "fallback"),
            str(Path(self.repo).resolve()))

    def test_bound_none_and_fallback(self):
        self.assertIsNone(state.bound_repository_root({}))
        self.assertIsNone(state.bound_repository_root("not-a-dict"))
        self.assertIsNone(state.bound_repository_root(
            {"repository": {"root": ""}}))
        self.assertEqual(
            state.resolve_repository_root({}, "fallback"), "fallback")

    def test_bind_invalid_input(self):
        with self.assertRaises(ValueError):
            state.bind_repository_root({}, "")
        with self.assertRaises(ValueError):
            state.bind_repository_root({}, 42)


# —— 5. save / load 往返 ——

class TestSaveLoad(TempRepoTest):

    def test_roundtrip(self):
        st = make_state()
        st = state.bind_repository_root(st, self.repo)
        path = state.save_state(self.repo, st)
        self.assertEqual(path, state.state_path(self.repo, st["task_id"]))
        loaded = state.load_state(self.repo, st["task_id"])
        self.assertEqual(loaded, st)

    def test_save_invalid_state_rejected(self):
        st = make_state(status="waiting_quota")
        with self.assertRaises(ValueError):
            state.save_state(self.repo, st)

    # make_state 的 task_id 是 w1-demo-task；此用例用 save_state(task_id=...)
    # 的目录一致性闸（P1-9）
    def test_dir_content_id_mismatch_rejected(self):
        st = make_state()
        st = state.bind_repository_root(st, self.repo)
        with self.assertRaises(ValueError):
            state.save_state(self.repo, st, task_id="other-dir-id")

    def test_load_missing_returns_none(self):
        self.assertIsNone(state.load_state(self.repo, "ghost"))

    def test_load_corrupt_raises(self):
        path = state.state_path(self.repo, "corrupt-1")
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b'{"task_id": "corrupt-1", "status": "acti')
        with self.assertRaises(ValueError):
            state.load_state(self.repo, "corrupt-1")


# —— 6. update_task_state ——

class TestUpdateTaskState(TempRepoTest):

    def _write(self, st):
        state.save_state(self.repo, st)

    def test_missing_rejected_without_allow_missing(self):
        with self.assertRaises(ValueError):
            state.update_task_state(self.repo, "ghost", lambda cur: cur)

    def test_missing_allowed_with_allow_missing(self):
        st = make_state()
        st = state.bind_repository_root(st, self.repo)
        result = state.update_task_state(
            self.repo, st["task_id"], lambda cur: st, allow_missing=True)
        self.assertEqual(result["task_id"], st["task_id"])
        self.assertIsNotNone(state.load_state(self.repo, st["task_id"]))

    def test_mutate_non_dict_rejected(self):
        st = make_state()
        st = state.bind_repository_root(st, self.repo)
        state.save_state(self.repo, st)
        with self.assertRaises(ValueError):
            state.update_task_state(self.repo, st["task_id"],
                                    lambda cur: "not-a-dict")

    def test_illegal_transition_rejected(self):
        st = make_state()
        st = state.bind_repository_root(st, self.repo)
        state.save_state(self.repo, st)
        with self.assertRaises(ValueError):
            state.update_task_state(
                self.repo, st["task_id"],
                lambda cur: dict(cur, status="completed-wrong"))

    def test_same_state_idempotent(self):
        st = make_state()
        st = state.bind_repository_root(st, self.repo)
        state.save_state(self.repo, st)
        result = state.update_task_state(
            self.repo, st["task_id"], lambda cur: dict(cur))
        self.assertEqual(result["status"], "active")

    def test_terminal_immutable(self):
        st = make_state(status="completed")
        st = state.bind_repository_root(st, self.repo)
        state.save_state(self.repo, st)  # 首存放行
        with self.assertRaises(ValueError):
            state.update_task_state(
                self.repo, st["task_id"],
                lambda cur: dict(cur, status="active"))


# —— 7. discover_tasks 四分类 ——

class TestDiscoverTasks(TempRepoTest):

    def _write_state(self, task_id, status):
        st = make_state(task_id=task_id, status=status)
        st = state.bind_repository_root(st, self.repo)
        state.save_state(self.repo, st, task_id=task_id)
        return st

    def test_four_buckets(self):
        self._write_state("d-active", "active")
        self._write_state("d-waiting", "waiting_user")
        self._write_state("d-done", "completed")
        self._failed_state = self._write_state("d-failed", "failed")
        # orphaned：目录无 state.json
        state.task_dir(self.repo, "d-orphan").mkdir(parents=True)
        # corrupt：未知 status
        path = state.state_path(self.repo, "d-unknown")
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(json.dumps(
            dict(make_state(task_id="d-unknown"), status="executing"),
            ensure_ascii=False).encode("utf-8"))
        discovery = state.discover_tasks(self.repo)
        active = dict(discovery["active"])
        self.assertEqual(active["d-active"], "active")
        self.assertEqual(active["d-waiting"], "waiting_user")
        terminal = dict(discovery["terminal"])
        self.assertEqual(terminal["d-done"], "completed")
        self.assertEqual(terminal["d-failed"], "failed")
        corrupt_reasons = dict(discovery["corrupt"])
        self.assertIn("d-unknown", corrupt_reasons)
        self.assertEqual(
            corrupt_reasons["d-unknown"], "unknown status: executing")
        self.assertEqual(dict(discovery["orphaned"])["d-orphan"],
                         "no state.json")

    def test_unknown_status_corrupt_reason_format(self):
        path = state.state_path(self.repo, "d-unknown2")
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(json.dumps(
            dict(make_state(task_id="d-unknown2"), status="waiting_quota"),
            ensure_ascii=False).encode("utf-8"))
        discovery = state.discover_tasks(self.repo)
        reasons = dict(discovery["corrupt"])
        self.assertEqual(
            reasons["d-unknown2"], "unknown status: waiting_quota")

    def test_missing_root_all_empty(self):
        discovery = state.discover_tasks(
            str(Path(self.repo) / "nonexistent-root"))
        self.assertEqual(discovery, {"active": [], "terminal": [],
                                     "corrupt": [], "orphaned": []})

    def test_find_active_tasks(self):
        self._write_state("fa-1", "active")
        self._write_state("fa-2", "completed")
        self.assertEqual(state.find_active_tasks(self.repo), ["fa-1"])


if __name__ == "__main__":
    unittest.main()
