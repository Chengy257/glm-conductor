#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""runtime.state v3.2 任务状态层单元测试。

运行：
    cd <repo_root> && PYTHONUTF8=1 python3 -m unittest tests.test_state -v

覆盖：
    - 十五顶层键与全部词汇常量（恰值断言）；
    - 各子校验器的正例与错误消息（repository / policy / roles /
      batches / run / delivery / validation / review / cancel /
      resume / schema / status / fix_rounds / blocks）；
    - repository.start_head 必须是完整 git 对象号（40 / 64 hex）或
      None（H4：非 str 保留旧错，str 非 oid 用新错 NOT_OID）；
    - 批次两条不变量（活预约至多一个；run_id 全任务唯一）+ 逐批不
      变量（released 批次 submit 不得为 unknown）；可选第十键
      script_sha256（None 或 64 位小写 hex；九键旧账本照旧合法）；
      第十键叫别的名字仍报 STATE_BATCH_KEYS_MISMATCH；
    - new_task_state 构造形状、浅拷贝与缺参 / 错型 TypeError；
    - 旧账本（pre-3.2）三态：只读可载入 / 写入口拒绝且 mutate 不被
      应用、盘面字节不变 / 进 needs_migration 桶；
    - save/load 往返、损坏拒绝、非法迁移拒绝、终态不可变；
    - 文件存在而内容是 JSON null → corrupt 而非 missing（fix round 2
      must-fix，_STATE_MISSING 哨兵区分「文件缺失」与「解析为 null」
      ：load_state 抛 not-a-dict ValueError、发现进 corrupt 桶、
      start_task 拒绝且字节不变）；false / 0 / "" / [1, 2] 等其余非
      对象内容口径不变（corrupt）；
    - update_task_state(lock_timeout_seconds=...)：None 缺省不传
      timeout_seconds、非 bool 且 >= 0 的数字转发、非法取值在取锁前
      抛 ValueError(STATE_TX_LOCK_TIMEOUT_INVALID)；
    - discover_tasks 五分类；发现先看 schema 后归一标识（L12：缺
      task_id 的 pre-3.2 旧账本归 needs_migration，schema-3 缺
      task_id 仍归 corrupt，raw 非 dict 归 corrupt 且 reason 无残留
      %s）；
    - is_valid_task_id 直测（M8 的 CLI 入口闸）：字母数字开头、仅含
      字母数字与连字符的 str 为真；空串、连字符开头、下划线、斜杠、
      空格、点开头与反斜杠为假；尾随换行（"a\\n" / "a\\r\\n"）与内嵌
      换行（"a\\nb"）也为假——模式锚点改 \\Z，`$` 曾匹配尾换行之前
      （v3.3.0 清理）；None / 整数 / 浮点 / bool / bytes / list /
      dict 等非 str 取值为假且不抛异常。

仅 Python 3 标准库（unittest + tempfile），零第三方依赖。
"""

import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "plugins" / "glm-conductor"))

from runtime import messages, state, work_unit  # noqa: E402

# —— 测试夹具 ——

VALID_MODEL = "account:team-a/GLM-5.3-Flash"
COMMIT = "0f9e8d7c6b5a4f3e2d1c0b9a8f7e6d5c4b3a2f1e"
TS = "2026-12-17T00:00:00.000+00:00"


def demo_node(node_id, deps=()):
    """构造合法静态节点（经 work_unit.new_node 正门）。"""
    return work_unit.new_node(
        node_id, "实现 %s 节点" % node_id,
        depends_on=deps, ownership=("src/%s.py" % node_id,))


def valid_repository(root, **overrides):
    """构造合法 repository 块（五键，overrides 逐键覆盖）。"""
    repository = {"root": root, "branch": "main", "start_head": COMMIT,
                  "dirty_at_start": [], "worktree": None}
    repository.update(overrides)
    return repository


def valid_policy(**overrides):
    """构造合法 policy 块（十四键 + sources，overrides 逐键覆盖）。"""
    policy = {
        "assure": "standard",
        "final_review": True,
        "max_fix_rounds": 2,
        "max_resumes": 3,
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
        "sources": {key: "default" for key in state.POLICY_KEYS},
    }
    policy.update(overrides)
    return policy


def valid_roles():
    """构造合法 roles 块（恰五键）。"""
    return {
        "worker_model": VALID_MODEL,
        "scout_model": None,
        "reviewer_model": None,
        "effective": {"worker": VALID_MODEL, "scout": "unknown",
                      "reviewer": "unknown"},
        "sources": {"worker": "task", "scout": "default",
                    "reviewer": "default"},
    }


def valid_batch(number=1, block_ids=("b1",), **overrides):
    """构造合法批次 dict（恰九键）。"""
    batch = {
        "batch": number,
        "kind": "implement",
        "blocks": list(block_ids),
        "script": "C:/tmp/wf/workflow-t1-%d.ts" % number,
        "compiled_at": TS,
        "depends_on_batches": [],
        "reservation": "none",
        "submit": "not_submitted",
        "run": None,
    }
    batch.update(overrides)
    return batch


def valid_run(block_ids=("b1",), **overrides):
    """构造「带已接受 run 的合法批次」dict（overrides 覆盖 run 键与
    批次键）。"""
    run = {
        "run_id": "run-1",
        "bound_at": TS,
        "state": "completed",
        "stop_reason": None,
        "source": "host_observed",
        "observed_at": TS,
        "blocks": {block_id: {"status": "complete", "gate": "passed"}
                   for block_id in block_ids},
    }
    batch_number = overrides.pop("batch_number", 1)
    batch_submit = overrides.pop("submit", "accepted")
    batch_reservation = overrides.pop("reservation", "none")
    run.update(overrides)
    return valid_batch(batch_number, block_ids, run=run,
                       submit=batch_submit,
                       reservation=batch_reservation)


def valid_delivery(**overrides):
    """构造合法 delivery dict（恰四键）。"""
    delivery = {"head": COMMIT, "branch": "main", "facts": [],
                "observed_at": TS}
    delivery.update(overrides)
    return delivery


def valid_validation(**overrides):
    """构造合法 validation dict（恰七键）。"""
    validation = {
        "status": "passed",
        "delivery": valid_delivery(),
        "checks": [{"command": "python3 -m unittest tests.test_state",
                    "exit_code": 0, "note": None}],
        "evidence": "run",
        "batches": [1],
        "summary": "all checks passed",
        "recorded_at": TS,
    }
    validation.update(overrides)
    return validation


def valid_review(**overrides):
    """构造合法 review dict（恰七键）。"""
    review = {
        "reviewer": "glm-reviewer",
        "verdict": "ship",
        "delivery": valid_delivery(),
        "findings": None,
        "round": 0,
        "dispatch": {"agent_id": None, "state": "none"},
        "recorded_at": TS,
    }
    review.update(overrides)
    return review


def make_state(**overrides):
    """构造合法 v3.2 全字段 state（overrides 逐键覆盖）。"""
    st = state.new_task_state(
        "w1-demo-task", "验证 v3.2 状态层",
        repository=valid_repository("C:/glm-under-test"),
        policy=valid_policy(), roles=valid_roles(),
        blocks=[demo_node("build"), demo_node("check", ("build",))])
    for key, value in overrides.items():
        st[key] = value
    return st


class TempRepoTest(unittest.TestCase):
    """提供每测试隔离的临时仓库根。"""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.repo = self._tmp.name


# —— 1. 词汇常量 ——

class TestVocabularyConstants(unittest.TestCase):

    def test_new_vocabulary_constants_exact_values(self):
        self.assertEqual(state.SCHEMA_VERSION, 3)
        self.assertEqual(state.BATCH_KINDS, ("implement", "fix"))
        self.assertEqual(state.RESERVATION_STATES,
                         ("none", "reserved", "released"))
        self.assertEqual(state.SUBMIT_STATES,
                         ("not_submitted", "accepted", "rejected",
                          "unknown"))
        self.assertEqual(state.RUN_STATES,
                         ("running", "completed", "errored", "stopped",
                          "unknown"))
        self.assertEqual(state.TERMINAL_RUN_STATES,
                         ("completed", "errored", "stopped"))
        self.assertEqual(state.STOP_REASONS,
                         ("user", "model", "provider", "interrupted",
                          "superseded"))
        self.assertEqual(state.EVIDENCE_SOURCES,
                         ("host_observed", "workflow_reported",
                          "agent_attested", "unknown"))
        self.assertEqual(state.BLOCK_RESULT_STATUSES,
                         ("complete", "partial", "blocked", "failed",
                          "skipped_dependency"))
        self.assertEqual(state.GATE_STATES,
                         ("passed", "failed", "error", "not_applicable"))
        self.assertEqual(state.VALIDATION_EVIDENCE,
                         ("run", "static_only", "not_run"))
        self.assertEqual(state.REVIEW_DISPATCH_STATES,
                         ("none", "dispatched", "interrupted"))
        self.assertEqual(state.POLICY_KEYS, (
            "assure", "final_review", "max_fix_rounds", "max_resumes",
            "max_parallel_workers", "max_gate_attempts", "max_workflow_runs",
            "allow_real_execution", "allow_downloads", "allow_hpc_submit",
            "git_commit", "git_push", "git_merge", "spec_required"))
        self.assertEqual(len(state.POLICY_KEYS), 14)
        self.assertEqual(state.ROLE_MODEL_SOURCES,
                         ("task", "user", "project", "default",
                          "host", "frontmatter", "workspace_agent"))

    def test_kept_vocabulary_constants(self):
        self.assertEqual(state.TASK_STATUSES,
                         ("active", "waiting_user", "completed",
                          "cancelled", "failed"))
        self.assertEqual(state.TERMINAL_STATUSES,
                         ("completed", "cancelled", "failed"))
        self.assertEqual(state.ASSURE_LEVELS, ("standard", "strict"))
        self.assertEqual(state.VALIDATION_STATUSES, ("passed", "failed"))
        self.assertEqual(state.REVIEW_VERDICTS,
                         ("pending", "ship", "fix-first", "rethink"))
        self.assertEqual(state.RESUME_MODES, ("manual", "auto"))
        self.assertEqual(state.WAKE_STATES, ("none", "armed", "fired"))
        self.assertEqual(state.TASK_TRANSITIONS, {
            "active": ("waiting_user", "completed", "cancelled", "failed"),
            "waiting_user": ("active", "completed", "cancelled",
                             "failed")})
        self.assertEqual(state.TASK_ID_KEYS, ("task_id",))
        self.assertEqual(state.TASKS_DIRNAME, ".glm-conductor")
        self.assertEqual(state.STATE_FILENAME, "state.json")

    def test_run_kinds_removed(self):
        self.assertFalse(hasattr(state, "RUN_KINDS"))


# —— 2. validate_state 顶层 ——

class TestValidateState(TempRepoTest):

    def test_full_schema_valid(self):
        self.assertEqual(state.validate_state(make_state()), [])

    def test_each_missing_required_key_reported(self):
        for key in state._REQUIRED_TOP_KEYS:
            st = make_state()
            del st[key]
            errors = state.validate_state(st)
            self.assertIn(
                messages.STATE_MISSING_REQUIRED_KEY % key, errors,
                "missing key %r not reported: %r" % (key, errors))

    def test_non_dict_state(self):
        self.assertEqual(state.validate_state("nope"),
                         [messages.STATE_NOT_OBJECT])

    def test_unknown_top_keys_ignored(self):
        st = make_state()
        st["future_key"] = {"whatever": 1}
        self.assertEqual(state.validate_state(st), [])

    def test_schema_check(self):
        st = make_state()
        del st["schema"]
        errors = state.validate_state(st)
        self.assertIn(messages.STATE_MISSING_REQUIRED_KEY % "schema", errors)
        self.assertIn(
            messages.STATE_SCHEMA_VERSION_MISMATCH % (3, None), errors)
        for bad in (2, "3", True, None, 3.0):
            errors = state.validate_state(make_state(schema=bad))
            self.assertEqual(
                errors,
                [messages.STATE_SCHEMA_VERSION_MISMATCH % (3, bad)],
                repr(bad))

    def test_status_vocabulary(self):
        for ok in ("active", "waiting_user", "completed", "cancelled",
                   "failed"):
            self.assertEqual(state.validate_state(make_state(status=ok)), [])
        for bad in ("waiting_quota", "blocked", "executing", "", None, 7):
            errors = state.validate_state(make_state(status=bad))
            self.assertEqual(len(errors), 1, repr(errors))
            self.assertIn("status", errors[0])

    def test_fix_rounds_nonneg_int(self):
        for bad in (-1, True, False, "0", None):
            errors = state.validate_state(make_state(fix_rounds=bad))
            self.assertEqual(
                errors, [messages.STATE_FIX_ROUNDS_INVALID], repr(bad))
        self.assertEqual(state.validate_state(make_state(fix_rounds=0)), [])
        self.assertEqual(state.validate_state(make_state(fix_rounds=3)), [])


# —— 3. repository ——

class TestRepositoryStartHead(TempRepoTest):
    """start_head 必须是完整 git 对象号（H4）：40 / 64 位十六进制或
    None；非 str 保留旧错 STATE_REPOSITORY_START_HEAD_INVALID，str 非
    对象号用新错 STATE_REPOSITORY_START_HEAD_NOT_OID。"""

    OID40 = COMMIT
    OID64 = ("e3b0c44298fc1c149afbf4c8996fb924"
             "27ae41e4649b934ca495991b7852b855")

    def test_valid_oids_and_none_accepted(self):
        for ok in (None, self.OID40, self.OID40.upper(), self.OID64):
            st = make_state(repository=valid_repository("C:/r",
                                                        start_head=ok))
            self.assertEqual(state.validate_state(st), [], repr(ok))

    def test_non_oid_strings_rejected_with_not_oid_error(self):
        for bad in ("--output=/tmp/evil", "HEAD", "main", "",
                    "0f9e8d7",                      # 7 位
                    COMMIT[:-1],                    # 39 位
                    COMMIT + "e"):                  # 41 位
            st = make_state(repository=valid_repository("C:/r",
                                                        start_head=bad))
            errors = state.validate_state(st)
            self.assertEqual(
                errors,
                [messages.STATE_REPOSITORY_START_HEAD_NOT_OID % bad],
                repr(bad))

    def test_non_string_keeps_invalid_error(self):
        st = make_state(repository=valid_repository("C:/r", start_head=42))
        errors = state.validate_state(st)
        self.assertIn(messages.STATE_REPOSITORY_START_HEAD_INVALID, errors)


class TestRepositoryPolicyRoles(TempRepoTest):

    def test_repository_block(self):
        self.assertEqual(
            state.validate_state(make_state(
                repository=valid_repository("C:/r"))), [])
        errors = state.validate_state(make_state(repository=None))
        self.assertEqual(errors, [messages.STATE_REPOSITORY_NOT_OBJECT])
        broken = valid_repository("C:/r")
        del broken["branch"]
        errors = state.validate_state(make_state(repository=broken))
        self.assertIn(messages.STATE_REPOSITORY_KEYS_MISMATCH
                      % ", ".join(state._REPOSITORY_KEYS), errors)
        extra = valid_repository("C:/r")
        extra["extra"] = 1
        errors = state.validate_state(make_state(repository=extra))
        self.assertIn(messages.STATE_REPOSITORY_KEYS_MISMATCH
                      % ", ".join(state._REPOSITORY_KEYS), errors)
        errors = state.validate_state(make_state(
            repository=valid_repository("")))
        self.assertIn(messages.STATE_REPOSITORY_ROOT_EMPTY, errors)
        errors = state.validate_state(make_state(
            repository=valid_repository("C:/r", branch=42)))
        self.assertIn(messages.STATE_REPOSITORY_BRANCH_INVALID, errors)
        errors = state.validate_state(make_state(
            repository=valid_repository("C:/r", start_head=42)))
        self.assertIn(messages.STATE_REPOSITORY_START_HEAD_INVALID, errors)
        errors = state.validate_state(make_state(
            repository=valid_repository("C:/r", dirty_at_start="x")))
        self.assertIn(messages.STATE_REPOSITORY_DIRTY_NOT_ARRAY, errors)
        errors = state.validate_state(make_state(
            repository=valid_repository("C:/r", dirty_at_start=[42])))
        self.assertIn(
            messages.STATE_REPOSITORY_DIRTY_ITEM_INVALID % 0, errors)
        errors = state.validate_state(make_state(
            repository=valid_repository(
                "C:/r", dirty_at_start=[{"path": "a"}])))
        self.assertIn(
            messages.STATE_REPOSITORY_DIRTY_ITEM_INVALID % 0, errors)
        errors = state.validate_state(make_state(
            repository=valid_repository(
                "C:/r", dirty_at_start=[{"path": "", "layer": "index"}])))
        self.assertIn(
            messages.STATE_REPOSITORY_DIRTY_ITEM_INVALID % 0, errors)
        errors = state.validate_state(make_state(
            repository=valid_repository(
                "C:/r", dirty_at_start=[{"path": "a", "layer": "committed"}])))
        self.assertIn(
            messages.STATE_REPOSITORY_DIRTY_LAYER_FORBIDDEN % 0, errors)
        ok_dirty = valid_repository(
            "C:/r", dirty_at_start=[
                {"path": "a", "layer": "index"},
                {"path": "b", "layer": "worktree"},
                {"path": "c", "layer": "untracked"}])
        self.assertEqual(
            state.validate_state(make_state(repository=ok_dirty)), [])

    def test_repository_worktree(self):
        self.assertEqual(state.validate_state(make_state(
            repository=valid_repository("C:/r", worktree=None))), [])
        wt = {"path": "C:/wt", "branch": None}
        self.assertEqual(state.validate_state(
            make_state(repository=valid_repository("C:/r",
                                                   worktree=wt))), [])
        errors = state.validate_state(make_state(
            repository=valid_repository("C:/r", worktree=42)))
        self.assertIn(messages.STATE_REPOSITORY_WORKTREE_NOT_OBJECT, errors)
        errors = state.validate_state(make_state(
            repository=valid_repository("C:/r", worktree={"path": "p"})))
        self.assertIn(
            messages.STATE_REPOSITORY_WORKTREE_KEYS_MISMATCH
            % ", ".join(state._WORKTREE_KEYS), errors)
        errors = state.validate_state(make_state(
            repository=valid_repository(
                "C:/r", worktree={"path": "", "branch": None})))
        self.assertIn(messages.STATE_REPOSITORY_WORKTREE_PATH_EMPTY, errors)
        errors = state.validate_state(make_state(
            repository=valid_repository(
                "C:/r", worktree={"path": "p", "branch": 7})))
        self.assertIn(
            messages.STATE_REPOSITORY_WORKTREE_BRANCH_INVALID, errors)

    def test_policy_block(self):
        errors = state.validate_state(make_state(policy=None))
        self.assertEqual(errors, [messages.STATE_POLICY_NOT_OBJECT])
        for mutate in ("del", "extra"):
            broken = valid_policy()
            if mutate == "del":
                del broken["max_fix_rounds"]
            else:
                broken["future_flag"] = True
            errors = state.validate_state(make_state(policy=broken))
            self.assertIn(messages.STATE_POLICY_KEYS_MISMATCH
                          % ", ".join(
                              tuple(state.POLICY_KEYS) + ("sources",)),
                          errors)
        for key in ("final_review", "allow_real_execution",
                    "allow_downloads", "allow_hpc_submit", "git_commit",
                    "git_push", "git_merge", "spec_required"):
            for bad in (1, None):
                broken = valid_policy()
                broken[key] = bad
                errors = state.validate_state(make_state(policy=broken))
                self.assertEqual(
                    errors, [messages.STATE_POLICY_BOOL_INVALID % key],
                    repr((key, bad)))
        for key in ("max_fix_rounds", "max_resumes", "max_gate_attempts"):
            for bad in (-1, True):
                broken = valid_policy()
                broken[key] = bad
                errors = state.validate_state(make_state(policy=broken))
                self.assertEqual(
                    errors,
                    [messages.STATE_POLICY_NONNEG_INT_INVALID % key])

        for key in ("max_parallel_workers", "max_workflow_runs"):
            for bad, expect_ok in ((0, False), (True, False), (None, True),
                                   (4, True)):
                broken = valid_policy()
                broken[key] = bad
                errors = state.validate_state(make_state(policy=broken))
                if expect_ok:
                    self.assertEqual(errors, [], repr((key, bad)))
                else:
                    self.assertEqual(
                        errors,
                        [messages.STATE_POLICY_POSITIVE_INT_OR_NULL_INVALID
                         % key], repr((key, bad)))
        errors = state.validate_state(
            make_state(policy=valid_policy(assure="high")))
        self.assertEqual(
            errors, [messages.STATE_ENUM_ERROR
                     % ("policy.assure", "high", "standard, strict")])
        broken = valid_policy(assure="strict", final_review=False)
        errors = state.validate_state(make_state(policy=broken))
        self.assertEqual(
            errors, [messages.STATE_ASSURE_STRICT_FINAL_REVIEW_REQUIRED])
        self.assertEqual(
            state.validate_state(
                make_state(policy=valid_policy(assure="strict",
                                               final_review=True))), [])
        broken = valid_policy()
        broken["sources"]["git_commit"] = "task"
        self.assertEqual(
            state.validate_state(make_state(policy=broken)), [])
        broken["sources"]["git_commit"] = "frontmatter"
        errors = state.validate_state(make_state(policy=broken))
        self.assertEqual(
            errors,
            [messages.STATE_POLICY_SOURCES_VALUE_INVALID
             % ("git_commit", "frontmatter",
                "default, user, project, task")])
        broken = valid_policy()
        del broken["sources"]["git_push"]
        errors = state.validate_state(make_state(policy=broken))
        self.assertIn(
            messages.STATE_POLICY_SOURCES_KEYS_MISMATCH
            % ", ".join(state.POLICY_KEYS), errors)

        errors = state.validate_state(make_state(
            policy=valid_policy(sources=None)))
        self.assertIn(messages.STATE_POLICY_SOURCES_NOT_OBJECT, errors)

    def test_roles_block(self):
        self.assertEqual(
            state.validate_state(make_state(roles=valid_roles())), [])
        errors = state.validate_state(make_state(roles=None))
        self.assertEqual(errors, [messages.STATE_ROLES_NOT_OBJECT])
        broken = valid_roles()
        del broken["scout_model"]
        errors = state.validate_state(make_state(roles=broken))
        self.assertIn(messages.STATE_ROLES_KEYS_MISMATCH
                      % ", ".join(state._ROLES_KEYS), errors)
        for bad in (None, "", 42):
            broken = valid_roles()
            broken["worker_model"] = bad
            errors = state.validate_state(make_state(roles=broken))
            self.assertEqual(
                errors, [messages.STATE_ROLES_WORKER_MODEL_INVALID],
                repr(bad))
        for key in ("scout_model", "reviewer_model"):
            broken = valid_roles()
            broken[key] = 42
            errors = state.validate_state(make_state(roles=broken))
            self.assertEqual(
                errors, [messages.STATE_ROLES_OPTIONAL_MODEL_INVALID % key])
            broken[key] = "account:t/m"
            self.assertEqual(
                state.validate_state(make_state(roles=broken)), [])
        for bad_effective in (None, 42, {"worker": "m"}):
            broken = valid_roles()
            broken["effective"] = bad_effective
            errors = state.validate_state(make_state(roles=broken))
            self.assertTrue(
                any("roles.effective" in error for error in errors),
                repr(errors))
        broken = valid_roles()
        broken["effective"] = {"worker": VALID_MODEL, "scout": "",
                               "reviewer": "unknown"}
        errors = state.validate_state(make_state(roles=broken))
        self.assertEqual(
            errors, [messages.STATE_ROLES_EFFECTIVE_VALUE_INVALID % "scout"])
        for bad_sources in (None, 42):
            broken = valid_roles()
            broken["sources"] = bad_sources
            errors = state.validate_state(make_state(roles=broken))
            self.assertTrue(
                any("roles.sources" in error for error in errors),
                repr(errors))
        broken = valid_roles()
        broken["sources"] = {"worker": "task", "scout": "default",
                             "reviewer": "galaxy"}
        errors = state.validate_state(make_state(roles=broken))
        self.assertEqual(
            errors,
            [messages.STATE_ROLES_SOURCES_VALUE_INVALID
             % ("reviewer", "galaxy",
                "task, user, project, default, host, frontmatter,"
                " workspace_agent")])


# —— 4. blocks ——

class TestBlocks(TempRepoTest):

    def test_blocks_node_error_prefix_and_graph(self):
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


# —— 5. batches ——

class TestBatches(TempRepoTest):

    def _expect_single_error(self, batches):
        st = make_state(
            batches=[batches] if isinstance(batches, dict) else batches)
        errors = state.validate_state(st)
        self.assertEqual(len(errors), 1, repr(errors))
        return errors[0]

    def test_batches_empty_list_valid(self):
        self.assertEqual(state.validate_state(make_state(batches=[])), [])

    def test_batches_not_array_and_item_not_dict(self):
        errors = state.validate_state(make_state(batches="x"))
        self.assertEqual(errors, [messages.STATE_BATCHES_NOT_ARRAY])
        errors = state.validate_state(make_state(batches=[42]))
        self.assertEqual(errors, [messages.STATE_BATCH_ITEM_NOT_OBJECT % 0])

    def test_batch_number_rules(self):
        for bad in (0, -1, True, "1", None):
            error = self._expect_single_error(valid_batch(batch=bad))
            self.assertEqual(
                error, messages.STATE_BATCH_NUMBER_INVALID % 0, repr(bad))
        error = self._expect_single_error(
            [valid_batch(batch=2), valid_batch(batch=1)])
        self.assertEqual(
            error,
            messages.STATE_BATCH_NUMBER_NOT_INCREASING % (1, 1, 2))
        error = self._expect_single_error(
            [valid_batch(batch=1), valid_batch(batch=1)])
        self.assertEqual(
            error,
            messages.STATE_BATCH_NUMBER_NOT_INCREASING % (1, 1, 1))

    def test_batch_field_rules(self):
        error = self._expect_single_error(valid_batch(kind="deploy"))
        self.assertIn("batches[0].kind", error)
        error = self._expect_single_error(valid_batch(blocks=[]))
        self.assertEqual(error, messages.STATE_BATCH_BLOCKS_EMPTY % 0)
        error = self._expect_single_error(valid_batch(blocks=["a", "a"]))
        self.assertEqual(
            error, messages.STATE_BATCH_BLOCKS_DUPLICATE % (0, "a"))
        error = self._expect_single_error(valid_batch(blocks=["a", 1]))
        self.assertEqual(
            error, messages.STATE_BATCH_BLOCKS_ITEM_INVALID % (0, 1))
        error = self._expect_single_error(valid_batch(blocks="x"))
        self.assertEqual(error, messages.STATE_BATCH_BLOCKS_NOT_ARRAY % 0)
        error = self._expect_single_error(valid_batch(script=""))
        self.assertEqual(
            error, messages.STATE_BATCH_FIELD_EMPTY % (0, "script"))
        error = self._expect_single_error(valid_batch(compiled_at=""))
        self.assertEqual(
            error, messages.STATE_BATCH_FIELD_EMPTY % (0, "compiled_at"))
        error = self._expect_single_error(valid_batch(reservation="held"))
        self.assertIn("batches[0].reservation", error)
        error = self._expect_single_error(valid_batch(submit="queued"))
        self.assertIn("batches[0].submit", error)
        error = self._expect_single_error(
            valid_batch(depends_on_batches=[1]))
        self.assertIn("batches[0].depends_on_batches", error)
        error = self._expect_single_error(
            valid_batch(depends_on_batches=[True]))
        error = self._expect_single_error(
            valid_batch(depends_on_batches="x"))
        self.assertEqual(error, messages.STATE_BATCH_DEPS_NOT_ARRAY % 0)
        error = self._expect_single_error(valid_batch(extra_key=1))
        self.assertEqual(
            error, messages.STATE_BATCH_KEYS_MISMATCH % (0, ", ".join(
                state._BATCH_KEYS)))

    def test_batch_deps_below_own_number(self):
        st = make_state(batches=[
            valid_batch(1, ("b1",)),
            valid_batch(2, ("b1",), depends_on_batches=[1])])
        self.assertEqual(state.validate_state(st), [])
        error = self._expect_single_error(
            [valid_batch(1), valid_batch(2, depends_on_batches=[2])])
        self.assertIn("depends_on_batches[0]", error)
        error = self._expect_single_error(
            [valid_batch(1), valid_batch(2, depends_on_batches=[0])])
        self.assertIn("depends_on_batches[0]", error)

    def test_run_facts(self):
        self.assertEqual(
            state.validate_state(make_state(
                batches=[valid_run(("b1",))])), [])
        error = self._expect_single_error(valid_run(("b1",), run_id=""))
        self.assertEqual(
            error,
            messages.STATE_RUN_FIELD_EMPTY % ("batches[0].run", "run_id"))
        error = self._expect_single_error(
            valid_run(("b1",), state="deployed"))
        self.assertIn("batches[0].run.state", error)
        error = self._expect_single_error(
            valid_run(("b1",), stop_reason="user"))
        self.assertEqual(
            error,
            messages.STATE_RUN_STOP_REASON_NULL_REQUIRED
            % ("batches[0].run", "completed", "user"))
        error = self._expect_single_error(
            valid_run(("b1",), state="stopped"))
        self.assertEqual(
            error, messages.STATE_RUN_STOP_REASON_REQUIRED
            % "batches[0].run")
        error = self._expect_single_error(
            valid_run(("b1",), state="stopped", stop_reason="moon"))
        self.assertIn("batches[0].run.stop_reason", error)
        error = self._expect_single_error(
            valid_run(("b1",), source="rumor"))
        self.assertIn("batches[0].run.source", error)
        error = self._expect_single_error(
            valid_run(("b1",), blocks="x"))
        self.assertEqual(
            error, messages.STATE_RUN_BLOCKS_NOT_DICT % "batches[0].run")
        errors = state.validate_state(make_state(batches=[
            valid_run(("b1",), blocks={"b1": {"status": "complete"}})]))
        self.assertIn(
            messages.STATE_RUN_BLOCK_ENTRY_KEYS_MISMATCH
            % ("batches[0].run", "b1"), errors)
        error = self._expect_single_error(
            valid_run(("b1",),
                      blocks={"b2": {"status": "complete",
                                     "gate": "passed"}}))
        self.assertEqual(
            error,
            messages.STATE_RUN_BLOCK_KEY_NOT_IN_BATCH
            % ("batches[0].run", "b2", "b1"))
        error = self._expect_single_error(
            valid_run(("b1",),
                      blocks={"b1": {"status": "great", "gate": "passed"}}))
        self.assertIn("batches[0].run.blocks.b1.status", error)
        error = self._expect_single_error(
            valid_run(("b1",),
                      blocks={"b1": {"status": "complete", "gate": "maybe"}}))
        self.assertIn("batches[0].run.blocks.b1.gate", error)
        error = self._expect_single_error(
            [valid_run(("b1",)),
             valid_run(("b1",), batch_number=2, run_id="run-1")])
        self.assertEqual(
            error,
            messages.STATE_BATCH_RUN_ID_DUPLICATE % ("run-1", 0, 1))
        error = self._expect_single_error(
            valid_run(("b1",), submit="unknown"))
        self.assertEqual(
            error,
            messages.STATE_BATCH_RUN_REQUIRES_ACCEPTED_SUBMIT
            % (0, "unknown"))
        error = self._expect_single_error(
            valid_run(("b1",), submit="rejected"))
        self.assertEqual(
            error,
            messages.STATE_BATCH_RUN_REQUIRES_ACCEPTED_SUBMIT
            % (0, "rejected"))

    def test_active_reservation_invariant(self):
        error = self._expect_single_error(
            [valid_batch(1, ("b1",), reservation="reserved", run=None),
             valid_batch(2, ("b1",), reservation="reserved", run=None)])
        self.assertEqual(
            error,
            messages.STATE_BATCH_ACTIVE_RESERVATION_CONFLICT
            % "batches[0], batches[1]")
        running = {"run_id": "run-2", "bound_at": TS, "state": "running",
                   "stop_reason": None, "source": "host_observed",
                   "observed_at": TS,
                   "blocks": {"b1": {"status": "complete", "gate": "passed"}}}
        error = self._expect_single_error(
            [valid_batch(1, ("b1",), reservation="reserved"),
             valid_batch(2, ("b1",), reservation="reserved",
                         run=running, submit="accepted")])
        self.assertEqual(
            error,
            messages.STATE_BATCH_ACTIVE_RESERVATION_CONFLICT
            % "batches[0], batches[1]")
        released = make_state(batches=[
            valid_batch(1, ("b1",), reservation="released"),
            valid_batch(2, ("b1",), reservation="reserved")])
        self.assertEqual(state.validate_state(released), [])
        finished = make_state(batches=[
            valid_batch(1, ("b1",), reservation="reserved",
                        run=valid_run(("b1",))["run"],
                        submit="accepted")])
        self.assertEqual(state.validate_state(finished), [])

    def test_released_batch_unknown_submit_rejected(self):
        """逐批不变量（H1 兜底）：reservation=released 且 submit=unknown
        是错误（STATE_BATCH_RELEASED_WITH_UNKNOWN_SUBMIT，点名批号）；
        released + not_submitted、released + rejected、reserved +
        unknown（无 run）都不是这条错。"""
        error = self._expect_single_error(
            valid_batch(reservation="released", submit="unknown"))
        self.assertEqual(
            error,
            messages.STATE_BATCH_RELEASED_WITH_UNKNOWN_SUBMIT % 0)
        # released + not_submitted：合法（释放即回到未提交初值）
        self.assertEqual(state.validate_state(make_state(batches=[
            valid_batch(reservation="released")])), [])
        # released + rejected：合法（被拒是已知的提交结果）
        self.assertEqual(state.validate_state(make_state(batches=[
            valid_batch(reservation="released", submit="rejected")])), [])
        # reserved + unknown（无 run）：合法（活预约不变量不覆盖这条
        # 组合——「有 run 必须 accepted」不变量管不到它）
        self.assertEqual(state.validate_state(make_state(batches=[
            valid_batch(reservation="reserved", submit="unknown")])), [])
        # reserved + unknown 带 run：只报「有 run 必须 accepted」
        error = self._expect_single_error(
            valid_run(("b1",), reservation="reserved", submit="unknown"))
        self.assertEqual(
            error,
            messages.STATE_BATCH_RUN_REQUIRES_ACCEPTED_SUBMIT
            % (0, "unknown"))

    def test_batch_script_sha256_optional_key(self):
        """可选第十键 script_sha256（H5）：九键批次（旧版账本）与十键
        批次（digest 为 64 位小写 hex 或 None）都合法；其余取值 →
        STATE_BATCH_SCRIPT_SHA256_INVALID；第九键之外多出的键叫别的
        名字 → STATE_BATCH_KEYS_MISMATCH（错误文本仍列九个必填键）。"""
        digest = "a" * 64
        # 九键批次（本块之前的账本形状）合法
        self.assertEqual(state.validate_state(make_state(
            batches=[valid_batch()])), [])
        # 十键：64 位小写 hex 与 None 都合法
        self.assertEqual(state.validate_state(make_state(
            batches=[valid_batch(script_sha256=digest)])), [])
        self.assertEqual(state.validate_state(make_state(
            batches=[valid_batch(script_sha256=None)])), [])
        # 非法取值：坏串、大写 hex、39 位、非字符串
        for bad in ("abc", "A" * 64, "a" * 39, 7):
            error = self._expect_single_error(
                valid_batch(script_sha256=bad))
            self.assertEqual(
                error,
                messages.STATE_BATCH_SCRIPT_SHA256_INVALID % 0, repr(bad))
        # 第十键叫别的名字 → 键集不匹配（文本仍列九键，点名索引 0）
        error = self._expect_single_error(valid_batch(script_digest="abc"))
        self.assertEqual(
            error,
            messages.STATE_BATCH_KEYS_MISMATCH % (0, ", ".join(
                state._BATCH_KEYS)))


# —— 6. delivery ——

class TestDelivery(TempRepoTest):

    def test_delivery_block(self):
        self.assertEqual(state.validate_state(make_state(delivery=None)), [])
        self.assertEqual(state.validate_state(make_state(
            delivery=valid_delivery())), [])
        errors = state.validate_state(make_state(delivery="x"))
        self.assertEqual(
            errors, [messages.STATE_NOT_OBJECT_PATH % "delivery"])
        broken = valid_delivery()
        del broken["branch"]
        errors = state.validate_state(make_state(delivery=broken))
        self.assertIn(messages.STATE_KEYS_MISMATCH
                      % ("delivery",
                         ", ".join(state._DELIVERY_KEYS)), errors)
        errors = state.validate_state(make_state(
            delivery=valid_delivery(head=42)))
        self.assertIn(messages.STATE_DELIVERY_HEAD_INVALID % "delivery",
                      errors)
        errors = state.validate_state(make_state(
            delivery=valid_delivery(branch=42)))
        self.assertIn(messages.STATE_DELIVERY_BRANCH_INVALID % "delivery",
                      errors)
        errors = state.validate_state(make_state(
            delivery=valid_delivery(facts="x")))
        self.assertIn(
            messages.STATE_DELIVERY_FACTS_NOT_ARRAY % "delivery", errors)
        errors = state.validate_state(make_state(
            delivery=valid_delivery(facts=[42])))
        self.assertIn(
            messages.STATE_DELIVERY_FACT_ITEM_INVALID % ("delivery", 0),
            errors)
        errors = state.validate_state(make_state(
            delivery=valid_delivery(facts=[{"path": ""}])))
        self.assertIn(
            messages.STATE_DELIVERY_FACT_ITEM_INVALID % ("delivery", 0),
            errors)
        errors = state.validate_state(make_state(
            delivery=valid_delivery(observed_at="")))
        self.assertIn(
            messages.STATE_DELIVERY_OBSERVED_AT_EMPTY % "delivery", errors)
        errors = state.validate_state(make_state(
            validation=valid_validation(
                delivery=valid_delivery(head=42))))
        self.assertIn(
            messages.STATE_DELIVERY_HEAD_INVALID % "validation.delivery",
            errors)
        errors = state.validate_state(make_state(
            review=valid_review(delivery=valid_delivery(branch=42))))
        self.assertIn(
            messages.STATE_DELIVERY_BRANCH_INVALID % "review.delivery",
            errors)


# —— 7. validation ——

class TestValidation(TempRepoTest):

    def test_validation_block(self):
        self.assertEqual(state.validate_state(
            make_state(validation=None)), [])
        self.assertEqual(state.validate_state(
            make_state(validation=valid_validation())), [])
        errors = state.validate_state(make_state(validation="x"))
        self.assertEqual(errors, [messages.STATE_VALIDATION_NOT_OBJECT])
        broken = valid_validation()
        del broken["summary"]
        errors = state.validate_state(make_state(validation=broken))
        self.assertIn(messages.STATE_VALIDATION_KEYS_MISMATCH
                      % ", ".join(state._VALIDATION_KEYS), errors)
        errors = state.validate_state(make_state(
            validation=valid_validation(status="skipped")))
        self.assertEqual(
            errors,
            [messages.STATE_VALIDATION_STATUS_INVALID
             % ("skipped", "passed, failed")])
        errors = state.validate_state(make_state(
            validation=valid_validation(delivery=None)))
        self.assertEqual(
            errors, [messages.STATE_VALIDATION_DELIVERY_REQUIRED])
        errors = state.validate_state(make_state(
            validation=valid_validation(checks="x")))
        self.assertIn(messages.STATE_VALIDATION_CHECKS_NOT_ARRAY, errors)
        errors = state.validate_state(make_state(
            validation=valid_validation(checks=[42])))
        self.assertIn(
            messages.STATE_VALIDATION_CHECK_ITEM_INVALID % 0, errors)
        errors = state.validate_state(make_state(
            validation=valid_validation(
                checks=[{"command": "c", "exit_code": 0}])))
        self.assertIn(
            messages.STATE_KEYS_MISMATCH
            % ("validation.checks[0]",
               ", ".join(("command", "exit_code", "note"))), errors)
        errors = state.validate_state(make_state(
            validation=valid_validation(
                checks=[{"command": "", "exit_code": 0, "note": None}])))
        self.assertIn(
            messages.STATE_NONEMPTY_STRING_PATH
            % "validation.checks[0].command", errors)
        for bad in ("0", True):
            errors = state.validate_state(make_state(
                validation=valid_validation(
                    checks=[{"command": "c", "exit_code": bad,
                             "note": None}])))
            self.assertIn(
                messages.STATE_VALIDATION_CHECK_EXIT_CODE_INVALID % 0,
                errors)
        self.assertEqual(state.validate_state(make_state(
            validation=valid_validation(
                checks=[{"command": "c", "exit_code": None,
                         "note": None}]))), [])
        errors = state.validate_state(make_state(
            validation=valid_validation(
                checks=[{"command": "c", "exit_code": 0, "note": 42}])))
        self.assertIn(
            messages.STATE_VALIDATION_CHECK_NOTE_INVALID % 0, errors)
        errors = state.validate_state(make_state(
            validation=valid_validation(evidence="guessed")))
        self.assertEqual(
            errors,
            [messages.STATE_VALIDATION_EVIDENCE_INVALID
             % ("guessed", "run, static_only, not_run")])
        for bad in (0, -1, True, "1"):
            errors = state.validate_state(make_state(
                validation=valid_validation(batches=[bad])))
            self.assertIn(
                messages.STATE_VALIDATION_BATCHES_ITEM_INVALID % 0, errors)
        errors = state.validate_state(make_state(
            validation=valid_validation(batches=[1, 1])))
        self.assertIn(
            messages.STATE_VALIDATION_BATCHES_DUPLICATE % 1, errors)
        self.assertEqual(state.validate_state(make_state(
            validation=valid_validation(batches=[1, 2]))), [])
        errors = state.validate_state(make_state(
            validation=valid_validation(summary=42)))
        self.assertEqual(
            errors, [messages.STATE_VALIDATION_SUMMARY_INVALID])
        errors = state.validate_state(make_state(
            validation=valid_validation(recorded_at="")))
        self.assertEqual(
            errors, [messages.STATE_VALIDATION_RECORDED_AT_EMPTY])


# —— 8. review / cancel ——

class TestReviewCancel(TempRepoTest):

    def test_review_block(self):
        self.assertEqual(state.validate_state(make_state(review=None)), [])
        self.assertEqual(state.validate_state(make_state(
            review=valid_review())), [])
        errors = state.validate_state(make_state(review="x"))
        self.assertEqual(errors, [messages.STATE_REVIEW_NOT_OBJECT])
        broken = valid_review()
        del broken["dispatch"]
        errors = state.validate_state(make_state(review=broken))
        self.assertIn(messages.STATE_REVIEW_KEYS_MISMATCH
                      % ", ".join(state._REVIEW_KEYS), errors)
        for bad in ("", None, 42):
            errors = state.validate_state(make_state(
                review=valid_review(reviewer=bad)))
            self.assertEqual(
                errors, [messages.STATE_REVIEW_REVIEWER_EMPTY], repr(bad))
        errors = state.validate_state(make_state(
            review=valid_review(verdict="needs-work")))
        self.assertEqual(
            errors,
            [messages.STATE_REVIEW_VERDICT_INVALID
             % ("needs-work", "pending, ship, fix-first, rethink")])
        self.assertEqual(state.validate_state(make_state(
            review=valid_review(verdict="pending"))), [])
        errors = state.validate_state(make_state(
            review=valid_review(delivery=None)))
        self.assertEqual(errors, [messages.STATE_REVIEW_DELIVERY_REQUIRED])
        for bad in (42, []):
            errors = state.validate_state(
                make_state(review=valid_review(findings=bad)))
            self.assertEqual(
                errors, [messages.STATE_REVIEW_FINDINGS_INVALID], repr(bad))
        for bad in (-1, True, None):
            errors = state.validate_state(
                make_state(review=valid_review(round=bad)))
            self.assertEqual(
                errors, [messages.STATE_REVIEW_ROUND_INVALID], repr(bad))
        errors = state.validate_state(
            make_state(review=valid_review(dispatch=None)))
        self.assertEqual(
            errors, [messages.STATE_REVIEW_DISPATCH_NOT_OBJECT])
        broken = valid_review()
        broken["dispatch"] = {"agent_id": None}
        errors = state.validate_state(make_state(review=broken))
        self.assertIn(messages.STATE_REVIEW_DISPATCH_KEYS_MISMATCH
                      % ", ".join(state._DISPATCH_KEYS), errors)
        errors = state.validate_state(make_state(
            review=valid_review(dispatch={"agent_id": 42,
                                          "state": "none"})))
        self.assertEqual(
            errors, [messages.STATE_REVIEW_DISPATCH_AGENT_ID_INVALID])
        errors = state.validate_state(make_state(
            review=valid_review(dispatch={"agent_id": "a",
                                          "state": "waiting"})))
        self.assertIn("review.dispatch.state", errors[0])
        errors = state.validate_state(make_state(
            review=valid_review(recorded_at="")))
        self.assertEqual(
            errors, [messages.STATE_REVIEW_RECORDED_AT_EMPTY])

    def test_cancel_block(self):
        self.assertEqual(state.validate_state(make_state(cancel=None)), [])
        self.assertEqual(state.validate_state(make_state(
            cancel={"requested_at": TS, "confirmed_at": None})), [])
        errors = state.validate_state(make_state(cancel="x"))
        self.assertEqual(errors, [messages.STATE_CANCEL_NOT_OBJECT])
        errors = state.validate_state(make_state(
            cancel={"requested_at": TS}))
        self.assertEqual(errors, [messages.STATE_CANCEL_KEYS_MISMATCH
                                  % ", ".join(state._CANCEL_KEYS)])
        errors = state.validate_state(make_state(
            cancel={"requested_at": "", "confirmed_at": None}))
        self.assertEqual(
            errors, [messages.STATE_CANCEL_REQUESTED_AT_EMPTY])
        errors = state.validate_state(make_state(
            cancel={"requested_at": TS, "confirmed_at": 42}))
        self.assertEqual(
            errors, [messages.STATE_CANCEL_CONFIRMED_AT_INVALID])


# —— 9. resume ——

class TestResume(TempRepoTest):

    def test_resume_block(self):
        good = {"mode": "auto", "max": 2, "count": 1, "carrier_id": "c",
                "wake_at": "w", "armed_at": "t", "wake_state": "armed"}
        self.assertEqual(
            state.validate_state(make_state(resume=good)), [])
        errors = state.validate_state(make_state(resume={"mode": "manual"}))
        self.assertIn(messages.STATE_RESUME_KEYS_MISMATCH
                      % ", ".join(state._RESUME_KEYS), errors)
        errors = state.validate_state(make_state(
            resume=dict(good, mode="until_done")))
        self.assertIn("resume.mode", errors[0])
        errors = state.validate_state(make_state(
            resume=dict(good, count=3, max=2)))
        self.assertEqual(
            errors, [messages.STATE_RESUME_BUDGET_INVARIANT % (3, 2)])
        errors = state.validate_state(
            make_state(resume=dict(good, count=True)))
        self.assertIn("resume.count", errors[0])
        errors = state.validate_state(make_state(
            resume=dict(good, wake_state="waiting")))
        self.assertIn("resume.wake_state", errors[0])
        errors = state.validate_state(make_state(
            resume=dict(good, wake_at="")))
        self.assertIn("resume.wake_at", errors[0])
        manual = {"mode": "manual", "max": 0, "count": 0,
                  "carrier_id": None, "wake_at": None, "armed_at": None,
                  "wake_state": "none"}
        self.assertEqual(
            state.validate_state(make_state(resume=manual)), [])


# —— 10. new_task_state ——

class TestNewTaskState(TempRepoTest):

    def test_initial_shape(self):
        st = state.new_task_state(
            "t-new", "goal", repository=valid_repository(self.repo),
            policy=valid_policy(), roles=valid_roles(), blocks=[])
        self.assertEqual(
            list(st.keys()),
            ["schema", "task_id", "goal", "repository", "policy", "roles",
             "blocks", "status", "fix_rounds", "batches", "delivery",
             "validation", "review", "cancel", "resume"])
        self.assertEqual(st["schema"], 3)
        self.assertEqual(st["status"], "active")
        self.assertEqual(st["fix_rounds"], 0)
        self.assertEqual(st["batches"], [])
        self.assertIsNone(st["delivery"])
        self.assertIsNone(st["validation"])
        self.assertIsNone(st["review"])
        self.assertIsNone(st["cancel"])
        self.assertEqual(
            st["resume"], {"mode": "manual", "max": 0, "count": 0,
                           "carrier_id": None, "wake_at": None,
                           "armed_at": None, "wake_state": "none"})
        self.assertEqual(
            st["repository"],
            {"root": str(Path(self.repo).resolve()), "branch": "main",
             "start_head": COMMIT, "dirty_at_start": [], "worktree": None})
        self.assertEqual(st["policy"], valid_policy())
        self.assertEqual(st["roles"], valid_roles())

    def test_top_level_keys_are_shallow_copies(self):
        """构造浅拷贝：顶层键改入参不影响构造结果（嵌套 dict 共享是
        浅拷贝的文档化行为）。"""
        repository = valid_repository(self.repo)
        policy = valid_policy()
        roles = valid_roles()
        st = state.new_task_state(
            "t-copy", "g", repository=repository, policy=policy,
            roles=roles, blocks=[])
        policy["assure"] = "strict"
        roles["worker_model"] = "other"
        repository["branch"] = "changed"
        self.assertEqual(st["policy"]["assure"], "standard")
        self.assertEqual(st["roles"]["worker_model"], VALID_MODEL)
        self.assertEqual(st["repository"]["branch"], "main")

    def test_resume_from_none(self):
        st = state.new_task_state(
            "t-resume-none", "g", repository=valid_repository(self.repo),
            policy=valid_policy(), roles=valid_roles())
        self.assertEqual(
            st["resume"], {"mode": "manual", "max": 0, "count": 0,
                           "carrier_id": None, "wake_at": None,
                           "armed_at": None, "wake_state": "none"})

    def test_resume_from_partial_and_full_dict(self):
        partial = state.new_task_state(
            "t-resume-partial", "g", repository=valid_repository(self.repo),
            policy=valid_policy(), roles=valid_roles(),
            resume={"mode": "auto"})
        self.assertEqual(partial["resume"]["mode"], "auto")
        self.assertEqual(partial["resume"]["max"], 0)
        self.assertEqual(partial["resume"]["count"], 0)
        self.assertEqual(partial["resume"]["wake_state"], "none")
        full = state.new_task_state(
            "t-resume-full", "g", repository=valid_repository(self.repo),
            policy=valid_policy(), roles=valid_roles(),
            resume={"mode": "auto", "max": 3})
        self.assertEqual(full["resume"]["max"], 3)
        self.assertEqual(full["resume"]["carrier_id"], None)
        self.assertEqual(full["resume"]["wake_state"], "none")

    def test_type_errors(self):
        for bad in ("nope", 7, {"id": "x"}):
            with self.assertRaises(TypeError):
                state.new_task_state(
                    "t-bad-blocks", "g",
                    repository=valid_repository(self.repo),
                    policy=valid_policy(), roles=valid_roles(), blocks=bad)
        with self.assertRaises(TypeError):
            state.new_task_state(
                "t-bad-resume", "g", repository=valid_repository(self.repo),
                policy=valid_policy(), roles=valid_roles(), resume="x")
        for name in ("repository", "policy", "roles"):
            kwargs = {"repository": valid_repository(self.repo),
                      "policy": valid_policy(), "roles": valid_roles()}
            kwargs[name] = 42
            with self.assertRaises(TypeError):
                state.new_task_state("t-bad-%s" % name, "g", **kwargs)

    def test_missing_required_keyword_raises_type_error(self):
        for missing in ("repository", "policy", "roles"):
            kwargs = {"repository": valid_repository(self.repo),
                      "policy": valid_policy(), "roles": valid_roles()}
            del kwargs[missing]
            with self.assertRaises(TypeError):
                state.new_task_state("t-no-%s" % missing, "g", **kwargs)


# —— 11. 仓库根绑定 ——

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
        root = state.resolve_repository_root({}, "fallback")
        self.assertEqual(root, "fallback")


# —— 12. save / load ——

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
        self.assertFalse(
            state.state_path(self.repo, "w1-demo-task").exists())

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


# —— 13. update_task_state ——

class TestUpdateTaskState(TempRepoTest):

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
        state.save_state(self.repo, st)
        with self.assertRaises(ValueError):
            state.update_task_state(
                self.repo, st["task_id"],
                lambda cur: dict(cur, status="active"))


# —— 13b. update_task_state 锁等待参数（fix round 2）——


class TestUpdateTaskStateLockTimeout(TempRepoTest):
    """update_task_state(lock_timeout_seconds=...) 三口径：None 缺省
    行为不变（不传 timeout_seconds 给 exclusive_lock）；非 bool 且
    >= 0 的数字原样转发；其余取值在取锁之前抛 ValueError 且
    exclusive_lock 不被调用。"""

    def _record_lock_calls(self):
        """包住 state.exclusive_lock 记录每次调用的关键字参数（记录后
        原样委托真锁）。返回 (记录列表, patcher)。"""
        calls = []
        real_lock = state.exclusive_lock

        def recording_lock(lock_path, **kwargs):
            calls.append(dict(kwargs))
            return real_lock(lock_path, **kwargs)

        return calls, mock.patch.object(state, "exclusive_lock",
                                        side_effect=recording_lock)

    def test_lock_timeout_seconds_forwarded_to_exclusive_lock(self):
        st = make_state()
        st = state.bind_repository_root(st, self.repo)
        state.save_state(self.repo, st)
        calls, patcher = self._record_lock_calls()
        with patcher:
            state.update_task_state(
                self.repo, st["task_id"], lambda cur: dict(cur),
                lock_timeout_seconds=2.5)
            state.update_task_state(
                self.repo, st["task_id"], lambda cur: dict(cur),
                lock_timeout_seconds=0.0)
        self.assertEqual(calls, [{"timeout_seconds": 2.5},
                                 {"timeout_seconds": 0.0}])

    def test_without_parameter_no_timeout_seconds_kwarg(self):
        st = make_state()
        st = state.bind_repository_root(st, self.repo)
        state.save_state(self.repo, st)
        calls, patcher = self._record_lock_calls()
        with patcher:
            state.update_task_state(
                self.repo, st["task_id"], lambda cur: dict(cur))
        self.assertEqual(calls, [{}])

    def test_invalid_lock_timeout_seconds_raise_before_lock(self):
        calls, patcher = self._record_lock_calls()
        with patcher:
            for value in (-1, True, "1"):
                with self.subTest(value=value):
                    with self.assertRaises(ValueError) as cm:
                        state.update_task_state(
                            self.repo, "ghost", lambda cur: cur,
                            lock_timeout_seconds=value)
                    self.assertEqual(
                        str(cm.exception),
                        messages.STATE_TX_LOCK_TIMEOUT_INVALID % (value,))
        self.assertEqual(calls, [])


# —— 14. 旧账本（pre-3.2）三态 ——

def legacy_ledger(repo, task_id, schema_value="__absent__"):
    """构造 v3.1 形状的完整旧账本 dict（schema 键缺失）。"""
    st = {
        "task_id": task_id, "goal": "旧账本", "status": "active",
        "repository": {"root": repo}, "blocks": [],
        "assure": "standard", "final_review": True,
        "fix_rounds": 0, "worker_model": VALID_MODEL,
        "workflow_runs": [],
        "validation": {"status": None, "change_id": None,
                       "summary": None, "commands": None,
                       "recorded_at": None},
        "review": {"reviewer": None, "verdict": None, "change_id": None,
                   "findings": None, "round": None},
        "resume": {"mode": "manual", "max": 0, "count": 0,
                   "carrier_id": None, "wake_at": None, "armed_at": None,
                   "wake_state": "none"},
    }
    if schema_value != "__absent__":
        st["schema"] = schema_value
    return st


def write_legacy_ledger(repo, task_id, schema_value="__absent__"):
    """把旧账本 dict 绕过写入口直接落盘（构造 pre-3.2 盘面用）。"""
    path = state.state_path(repo, task_id)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(json.dumps(legacy_ledger(repo, task_id, schema_value),
                                ensure_ascii=False).encode("utf-8"))
    return path


class TestLegacyLedger(TempRepoTest):

    def test_load_returns_legacy_read_only(self):
        self.assertIsNone(state.load_state(self.repo, "t-legacy-a"))
        write_legacy_ledger(self.repo, "t-legacy-a")
        loaded = state.load_state(self.repo, "t-legacy-a")
        self.assertEqual(loaded["task_id"], "t-legacy-a")
        self.assertNotIn("schema", loaded)
        errors = state.validate_state(loaded)
        self.assertTrue(errors)  # 旧形状按 v3.2 规则校验不通过（预期）

    def test_schema_true_or_two_is_legacy(self):
        for schema_value in (True, 2, "3"):
            task_id = "t-legacy-%s" % str(schema_value).lower()
            write_legacy_ledger(self.repo, task_id, schema_value)
            loaded = state.load_state(self.repo, task_id)
            self.assertEqual(loaded["schema"], schema_value)
            discovery = state.discover_tasks(self.repo)
            bucket = dict(discovery["needs_migration"])
            self.assertIn(task_id, bucket)

    def test_write_entries_refuse_and_keep_bytes(self):
        tid = "t-legacy-refuse"
        write_legacy_ledger(self.repo, tid)
        before = state.state_path(self.repo, tid).read_bytes()
        mutate_calls = []

        def mutate(current):
            mutate_calls.append(current)
            return current

        with self.assertRaises(ValueError) as cm:
            state.update_task_state(self.repo, tid, mutate)
        self.assertIn(
            messages.TASK_NEEDS_MIGRATION % tid, str(cm.exception))
        self.assertEqual(mutate_calls, [])
        with self.assertRaises(ValueError) as cm:
            state.update_task_state(self.repo, tid, mutate,
                                    allow_missing=True)
        self.assertIn(
            messages.TASK_NEEDS_MIGRATION % tid, str(cm.exception))
        with self.assertRaises(ValueError) as cm:
            state.save_state(self.repo, make_state(task_id=tid))
        self.assertIn(
            messages.TASK_NEEDS_MIGRATION % tid, str(cm.exception))
        self.assertEqual(
            state.state_path(self.repo, tid).read_bytes(), before)

    def test_discover_needs_migration_bucket(self):
        write_legacy_ledger(self.repo, "t-legacy-b")
        write_legacy_ledger(self.repo, "t-legacy-a")
        discovery = state.discover_tasks(self.repo)
        bucket = discovery["needs_migration"]
        self.assertEqual([name for name, _reason in bucket],
                         ["t-legacy-a", "t-legacy-b"])
        self.assertEqual(
            bucket[0][1],
            messages.STATE_DISCOVER_NEEDS_MIGRATION % 3)
        self.assertNotIn("t-legacy-a", dict(discovery["active"]))
        self.assertNotIn("t-legacy-a", dict(discovery["corrupt"]))
        st = make_state(task_id="t-fresh")
        st = state.bind_repository_root(st, self.repo)
        state.save_state(self.repo, st)
        discovery = state.discover_tasks(self.repo)
        self.assertEqual([name for name, _reason in
                          discovery["needs_migration"]],
                         ["t-legacy-a", "t-legacy-b"])
        self.assertIn("t-fresh", dict(discovery["active"]))


# —— 15. discover_tasks ——

class TestDiscoverTasks(TempRepoTest):
    """五分类发现；复用旧账本写入 helper。"""

    def _write_state(self, task_id, status):
        st = make_state(task_id=task_id, status=status)
        st = state.bind_repository_root(st, self.repo)
        state.save_state(self.repo, st, task_id=task_id)
        return st

    def test_five_buckets(self):
        self._write_state("d-active", "active")
        self._write_state("d-waiting", "waiting_user")
        self._write_state("d-done", "completed")
        self._write_state("d-failed", "failed")
        state.task_dir(self.repo, "d-orphan").mkdir(parents=True)
        path = state.state_path(self.repo, "d-unknown")
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(json.dumps(
            dict(make_state(task_id="d-unknown"), status="executing"),
            ensure_ascii=False).encode("utf-8"))
        write_legacy_ledger(self.repo, "d-legacy")
        discovery = state.discover_tasks(self.repo)
        self.assertEqual(sorted(discovery.keys()),
                         ["active", "corrupt", "needs_migration",
                          "orphaned", "terminal"])
        active = dict(discovery["active"])
        self.assertEqual(active["d-active"], "active")
        self.assertEqual(active["d-waiting"], "waiting_user")
        terminal = dict(discovery["terminal"])
        self.assertEqual(terminal["d-done"], "completed")
        self.assertEqual(terminal["d-failed"], "failed")
        corrupt = dict(discovery["corrupt"])
        self.assertEqual(corrupt["d-unknown"], "unknown status: executing")
        self.assertEqual(dict(discovery["orphaned"])["d-orphan"],
                         "no state.json")
        self.assertIn("d-legacy", dict(discovery["needs_migration"]))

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

    def test_missing_root_all_buckets_empty(self):
        discovery = state.discover_tasks(
            str(Path(self.repo) / "nonexistent-root"))
        self.assertEqual(discovery, {"active": [], "terminal": [],
                                     "corrupt": [], "orphaned": [],
                                     "needs_migration": []})

    def test_find_active_tasks(self):
        self._write_state("fa-1", "active")
        self._write_state("fa-2", "completed")
        write_legacy_ledger(self.repo, "fa-legacy")
        self.assertEqual(state.find_active_tasks(self.repo), ["fa-1"])

    def test_pre32_ledger_without_task_id_is_needs_migration(self):
        """L12：发现先看 schema 后归一标识——缺 task_id 的 pre-3.2 旧
        账本（无 schema 键）进 needs_migration（现有迁移 reason），
        不进 corrupt。"""
        path = state.state_path(self.repo, "l12-legacy-noid")
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(json.dumps(
            {"goal": "旧账本", "status": "active"},
            ensure_ascii=False).encode("utf-8"))
        discovery = state.discover_tasks(self.repo)
        needs = dict(discovery["needs_migration"])
        self.assertIn("l12-legacy-noid", needs)
        self.assertEqual(
            needs["l12-legacy-noid"],
            messages.STATE_DISCOVER_NEEDS_MIGRATION % 3)
        self.assertNotIn("l12-legacy-noid", dict(discovery["corrupt"]))

    def test_schema3_ledger_without_task_id_stays_corrupt(self):
        """schema-3 账本缺 task_id 仍归 corrupt（不变）。"""
        path = state.state_path(self.repo, "l12-s3-noid")
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(json.dumps(
            {"schema": 3, "status": "active"},
            ensure_ascii=False).encode("utf-8"))
        discovery = state.discover_tasks(self.repo)
        self.assertIn("l12-s3-noid", dict(discovery["corrupt"]))
        self.assertNotIn("l12-s3-noid",
                         dict(discovery["needs_migration"]))

    def test_non_dict_state_json_stays_corrupt_with_not_a_dict_reason(self):
        """state.json 是合法 JSON 但非 dict：仍归 corrupt，reason 用
        not-a-dict 口径（STATE_NORMALIZE_NOT_DICT），且完全格式化——
        无残留 %s。JSON null 同口径（fix round 2 must-fix：文件存在而
        内容是 null 是损坏，不是缺失）；false / 0 / "" 与 [1, 2] 等
        其余非对象内容口径不变。load_state 对每一项都抛 ValueError
        （绝不把 null 报告成「任务缺失」）。"""
        for task_id, content in (
                ("l12-array", b"[1, 2]"),
                ("l12-null", b"null"),
                ("l12-false", b"false"),
                ("l12-zero", b"0"),
                ("l12-empty", b'""')):
            with self.subTest(task_id=task_id):
                path = state.state_path(self.repo, task_id)
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(content)
                discovery = state.discover_tasks(self.repo)
                reasons = dict(discovery["corrupt"])
                self.assertEqual(
                    reasons[task_id],
                    state._short_reason(
                        messages.STATE_DISCOVER_CORRUPT
                        % messages.STATE_NORMALIZE_NOT_DICT))
                self.assertNotIn("%s", reasons[task_id])  # 完整格式化，无残留
                self.assertNotIn(task_id, dict(discovery["orphaned"]))
                with self.assertRaises(ValueError):
                    state.load_state(self.repo, task_id)

    def test_read_state_raw_missing_file_returns_sentinel(self):
        """_read_state_raw 的读盘口径（fix round 2 must-fix）：文件缺
        失 → 模块哨兵 state._STATE_MISSING（不用 None——null 文件解析
        也是 None）；文件存在而内容是 JSON null → None（非对象内容，
        上层按损坏处理）；JSON 撕裂 → ValueError 不变。"""
        self.assertIs(state._read_state_raw(self.repo, "ghost"),
                      state._STATE_MISSING)
        path = state.state_path(self.repo, "l12-null-raw")
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"null")
        self.assertIsNone(state._read_state_raw(self.repo, "l12-null-raw"))
        path.write_bytes(b'{"task_id": "l12-null-raw", broken')
        with self.assertRaises(ValueError):
            state._read_state_raw(self.repo, "l12-null-raw")

    def test_directory_without_state_json_stays_orphaned(self):
        """只有目录、无 state.json：仍归 orphaned，reason 保持
        「no state.json」（must-fix 不改变缺失口径——load_state 返回
        None、发现 orphaned、start_task 可创建）。"""
        state.task_dir(self.repo, "d-plain-orphan").mkdir(parents=True)
        discovery = state.discover_tasks(self.repo)
        self.assertEqual(dict(discovery["orphaned"])["d-plain-orphan"],
                         "no state.json")
        self.assertNotIn("d-plain-orphan", dict(discovery["corrupt"]))
        self.assertIsNone(state.load_state(self.repo, "d-plain-orphan"))


# —— 16. is_valid_task_id ——

class TestIsValidTaskId(unittest.TestCase):
    """task_id 合法格式直测（M8 的 CLI 入口闸）：恰为 _TASK_ID_RE
    匹配的 str——字母数字开头，仅含字母数字与连字符；非 str 取值
    不抛异常、一律 False。无需仓库。"""

    def test_valid_task_ids_accepted(self):
        for ok in ("a", "t1", "a--b", "9lives",
                   "v320-remediation-p0-20261221"):
            self.assertTrue(state.is_valid_task_id(ok), repr(ok))

    def test_invalid_task_ids_rejected(self):
        # 尾随换行与内嵌换行也在内：模式锚点改 \Z（$ 曾匹配尾换行
        # 之前，"a\n" 这样的值曾过入口闸）
        for bad in ("", "-", "a_b", "a/b", "../x", "a b", ".hidden",
                    "a\\b", "a\n", "a\r\n", "a\nb"):
            self.assertFalse(state.is_valid_task_id(bad), repr(bad))

    def test_non_string_values_rejected_without_exception(self):
        for bad in (None, 1, 1.0, True, b"a", ["a"], {"a": 1}):
            self.assertFalse(state.is_valid_task_id(bad), repr(bad))


if __name__ == "__main__":
    unittest.main()
