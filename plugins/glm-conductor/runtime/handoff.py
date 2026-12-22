#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""GLM Conductor v3.2 handoff 导出层（只读；Markdown 与 JSON 同信息）。

职责：
    把之前写在 cli.py 里的任务级 handoff 渲染搬进独立模块并补齐内容：
    Spec（规格引用与迁移说明）、Decisions and authorizations（冻结策略
    逐键带来源）、Git（基线 → 当前 HEAD 的提交摘要与计数）、Models（每
    个角色 requested -> effective 与来源、冲突说明）。build_handoff 返
    回与 Markdown 同信息的对象；render_handoff_markdown 从同一对象渲染
    Markdown——同一 data，两种形态，信息完全一致。

    cli 只负责读状态、现场观测、读 journal 的 task_started（取
    spec_path / spec_blob，没有则 None）、调用这两个函数与输出；本模
    块除角色冲突说明的重新观察外不碰文件系统，全程只读。

    绝不包含凭证；除 policy 键与模型 id 外不含任何配置值；末尾保留
    「handoff 不备份文件」的免责说明。

依赖：
    仅 Python 3 标准库（pathlib）+ runtime.messages / runtime.roles /
    runtime.state；runtime.task 与 runtime.recovery 在 build_handoff
    函数体内接线；3.7 兼容语法，零第三方依赖。
"""

import pathlib

from runtime import roles as roles_mod, state

# handoff 免责声明（写进每个任务级 Markdown 的 Uncommitted evidence
# 小节；英文面向用户）
HANDOFF_EVIDENCE_NOTE = (
    "These changes and the .glm-conductor/ ledger are not in Git"
    " history; this handoff does not back up any files — migrate"
    " them separately when switching machines and re-verify in the"
    " new environment. Reservations and timers on the old machine"
    " must not be treated as still valid.")

# Spec 小节的固定说明：块规格文件与账本一样不在 Git 历史里，换机需单独迁移
SPEC_MIGRATION_NOTE = (
    "block spec files under .glm-conductor/specs/<task_id>/ are not in"
    " Git history and must be migrated separately")

# role_conflicts 重新观察时的插件 agents 目录缺省值（本插件自身）
PLUGIN_AGENTS_DIR = str(pathlib.Path(__file__).resolve().parents[1]
                        / "agents")


# —— 容错读助手（缺失写 unknown / none，不猜测） ——

def _show(value):
    """占位呈现：缺失数据写 unknown，不猜测。"""
    if value is None or value == "":
        return "unknown"
    return str(value)


def _dict_of(value):
    """dict 则原样返回，否则空 dict。"""
    return value if isinstance(value, dict) else {}


def _list_of(value):
    """list 则原样返回，否则空 list。"""
    return value if isinstance(value, list) else []


def _worktree_text(worktree):
    """worktree 行：none 或 path (branch)。"""
    if not isinstance(worktree, dict):
        return "none"
    branch = worktree.get("branch")
    if branch:
        return "%s (%s)" % (worktree.get("path"), branch)
    return "%s (unknown)" % worktree.get("path")


def _uncommitted_counts(observed):
    """现场观测里 index / worktree / untracked 三层各多少条；
    观测失败返回 {"error": <原因>}。"""
    if not isinstance(observed, dict) or "error" in observed:
        return observed if isinstance(observed, dict) else {"error": "unknown"}
    counts = {"index": 0, "worktree": 0, "untracked": 0}
    for fact in _list_of(observed.get("facts")):
        if not isinstance(fact, dict):
            continue
        layer = fact.get("layer")
        if layer in counts:
            counts[layer] += 1
    return counts


def _compact_delivery(delivery_block):
    """交付身份的 handoff 呈现形态：facts 换成条数；非 dict 原样返回。"""
    if not isinstance(delivery_block, dict):
        return None
    return {
        "head": delivery_block.get("head"),
        "branch": delivery_block.get("branch"),
        "observed_at": delivery_block.get("observed_at"),
        "facts": len(delivery_block.get("facts") or []),
    }


def _compact_validation(block):
    """验收块的呈现形态：原键保留，delivery 换紧凑形态；None 原样。"""
    if not isinstance(block, dict):
        return None
    view = dict(block)
    view["delivery"] = _compact_delivery(view.get("delivery"))
    return view


def _compact_review(block):
    """终审块的呈现形态：原键保留，delivery 换紧凑形态；None 原样。"""
    if not isinstance(block, dict):
        return None
    view = dict(block)
    view["delivery"] = _compact_delivery(view.get("delivery"))
    return view


def _compact_repository(repository):
    """repository 的呈现形态：去掉 dirty_at_start 清单，另加计数。"""
    view = dict(repository) if isinstance(repository, dict) else {}
    dirty = view.pop("dirty_at_start", None)
    if not isinstance(dirty, list):
        dirty = []
    view["dirty_at_start_count"] = len(dirty)
    return view


# —— 构建（对象形态） ——

def build_handoff(st, observed, spec_ref, commits, *,
                  role_paths=None) -> dict:
    """任务级 handoff 的对象形态（与 Markdown 同信息）。

    st 为任务状态 dict；observed 为现场观测（失败时 {"error": <原因>}）；
    spec_ref 为 None 或 {"path", "blob"}（journal 的 task_started 里
    读出的规格引用，没有则 None）；commits 为 delivery.commit_summary
    的结果（基线 -> 当前 HEAD，新的在前）。

    role_paths 可选 keyword：dict，键可含 agents_dir /
    host_state_path / workspace_agents_dir 任三者；agents_dir 缺省即
    插件自身 agents 目录（PLUGIN_AGENTS_DIR），任一出现的键逐键替换
    自己的缺省值（agents_dir 也在内），未给出的键走 role_conflicts
    自己的缺省解析（环境变量与默认路径）；None（缺省）即只钉
    agents_dir。传真实路径。"""
    from runtime import recovery, task
    roles = _dict_of(st.get("roles"))
    paths = {"agents_dir": PLUGIN_AGENTS_DIR}
    if role_paths:
        for key in ("agents_dir", "host_state_path", "workspace_agents_dir"):
            if key in role_paths:
                paths[key] = role_paths[key]
    return {
        "task_id": st.get("task_id"),
        "goal": st.get("goal"),
        "repository": _compact_repository(_dict_of(st.get("repository"))),
        "policy": _dict_of(st.get("policy")),
        "roles": roles,
        "blocks": task.block_results(st),
        "batches": _list_of(st.get("batches")),
        "validation": _compact_validation(st.get("validation")),
        "review": _compact_review(st.get("review")),
        "cancel": st.get("cancel"),
        "resume": st.get("resume"),
        "next_action": recovery.next_action(st),
        "uncommitted_evidence": _uncommitted_counts(observed),
        "spec": dict(spec_ref) if isinstance(spec_ref, dict) else None,
        "commits": [dict(item) for item in _list_of(commits)],
        "conflicts": roles_mod.role_conflicts(roles, **paths),
    }


# —— 渲染（Markdown 形态；与对象形态同信息） ——

def _effective_model_text(value):
    """生效模型值的呈现形态：恰为 "unknown"（或缺失）时读作「继承会
    话模型、未钉」，其它值原样；handoff 对象形态（JSON）不变。"""
    shown = value if value else "unknown"
    if shown == "unknown":
        return "inherits the session model (not pinned)"
    return shown


def render_handoff_markdown(data):
    """从 build_handoff 的对象渲染任务级 handoff Markdown。

    小节：标题、Goal、Repository、Spec、Git、Policy、Decisions and
    authorizations、Roles、Models、Blocks、Batches、Validation、Review、
    Cancel、Resume、Next action、Uncommitted evidence。"""
    repository = _dict_of(data.get("repository"))
    policy = _dict_of(data.get("policy"))
    roles = _dict_of(data.get("roles"))
    effective = _dict_of(roles.get("effective"))
    role_sources = _dict_of(roles.get("sources"))
    lines = [
        "# Conductor handoff: %s" % data.get("task_id"),
        "",
        "## Goal",
        str(data.get("goal") or "unknown"),
        "",
        "## Repository",
        "root: %s" % _show(repository.get("root")),
        "branch: %s" % _show(repository.get("branch")),
        "start head: %s" % _show(repository.get("start_head")),
        "worktree: %s" % _worktree_text(repository.get("worktree")),
        "",
        "## Spec",
    ]
    spec = data.get("spec")
    if isinstance(spec, dict):
        lines.append("- path: %s" % _show(spec.get("path")))
        lines.append("- blob: %s" % _show(spec.get("blob")))
    else:
        lines.append("- path: none")
        lines.append("- blob: none")
    lines.append("- %s" % SPEC_MIGRATION_NOTE)
    lines.append("")
    lines.append("## Git")
    commits = _list_of(data.get("commits"))
    lines.append("- baseline -> current HEAD: %d commit(s)" % len(commits))
    for item in commits:
        lines.append("- %s %s" % (item.get("oid"), item.get("subject")))
    lines.append("")
    lines.append("## Policy")
    for key in state.POLICY_KEYS:
        lines.append("- %s: %s" % (key, policy.get(key)))
    lines.append("")
    lines.append("## Decisions and authorizations")
    policy_sources = _dict_of(policy.get("sources"))
    for key in state.POLICY_KEYS:
        lines.append("- %s: %s" % (key,
                                   policy_sources.get(key) or "unknown"))
    lines.append("")
    lines.append("## Roles")
    # 未钉模型的角色：effective 行读作「继承会话模型、未钉」（与
    # Models 小节同一口径）；来源缺失才写 unknown
    for slot in ("worker", "scout", "reviewer"):
        lines.append("- effective %s: %s"
                     % (slot,
                        _effective_model_text(effective.get(slot))))
    for slot in ("worker", "scout", "reviewer"):
        lines.append("- source %s: %s" % (slot, role_sources.get(slot)
                                          or "unknown"))
    lines.append("")
    lines.append("## Models")
    for slot in ("worker", "scout", "reviewer"):
        requested = roles.get("%s_model" % slot)
        lines.append("- %s: requested %s -> effective %s (%s)" % (
            slot,
            requested if requested is not None else "default",
            _effective_model_text(effective.get(slot)),
            role_sources.get(slot) or "unknown"))
    for note in _list_of(data.get("conflicts")):
        lines.append("- conflict: %s" % note)
    lines.append("")
    lines.append("## Blocks")
    for item in _list_of(data.get("blocks")):
        if not isinstance(item, dict):
            continue
        if item.get("status") is None:
            lines.append("- %s: not run" % item.get("id"))
        else:
            lines.append("- %s: %s / %s" % (
                item.get("id"), _show(item.get("status")),
                _show(item.get("gate"))))
    lines.append("")
    lines.append("## Batches")
    batches = _list_of(data.get("batches"))
    if batches:
        for batch in batches:
            if not isinstance(batch, dict):
                continue
            run = batch.get("run")
            run = run if isinstance(run, dict) else None
            lines.append(
                "- #%s %s reservation=%s submit=%s run=%s state=%s"
                " stop=%s" % (
                    batch.get("batch"), batch.get("kind"),
                    batch.get("reservation"), batch.get("submit"),
                    run.get("run_id") if run is not None else "none",
                    run.get("state") if run is not None else "none",
                    (run.get("stop_reason") or "none")
                    if run is not None else "none"))
    else:
        lines.append("- none")
    lines.append("")
    lines.append("## Validation")
    validation = data.get("validation")
    if isinstance(validation, dict):
        lines.append("- status: %s" % _show(validation.get("status")))
        lines.append("- evidence: %s" % _show(validation.get("evidence")))
        lines.append("- recorded_at: %s" % validation.get("recorded_at"))
    else:
        lines.append("- none")
    lines.append("")
    lines.append("## Review")
    review = data.get("review")
    if isinstance(review, dict):
        lines.append("- verdict: %s (round %s)" % (
            review.get("verdict"), review.get("round")))
        lines.append("- recorded_at: %s" % review.get("recorded_at"))
    else:
        lines.append("- none")
    lines.append("")
    lines.append("## Cancel")
    cancel = data.get("cancel")
    if isinstance(cancel, dict):
        lines.append("- requested_at: %s; confirmed_at: %s" % (
            cancel.get("requested_at"), cancel.get("confirmed_at")))
    else:
        lines.append("- none")
    lines.append("")
    lines.append("## Resume")
    resume_block = data.get("resume")
    if isinstance(resume_block, dict):
        lines.append(
            "- mode %s; count %s/%s; wake_state %s"
            % (resume_block.get("mode"), resume_block.get("count"),
               resume_block.get("max"), resume_block.get("wake_state")))
    else:
        lines.append("- unknown")
    lines.append("")
    lines.append("## Next action")
    lines.append(str(data.get("next_action")))
    lines.append("")
    lines.append("## Uncommitted evidence")
    counts = data.get("uncommitted_evidence")
    if isinstance(counts, dict) and "error" in counts:
        lines.append("- live observation failed: %s" % counts.get("error"))
    else:
        lines.append("- index layer: %d entries"
                     % counts.get("index", 0))
        lines.append("- worktree layer: %d entries"
                     % counts.get("worktree", 0))
        lines.append("- untracked layer: %d entries"
                     % counts.get("untracked", 0))
    lines.append("- %s" % HANDOFF_EVIDENCE_NOTE)
    return "\n".join(lines)
