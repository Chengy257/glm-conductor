#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""GLM Conductor v3.2 可选独立工作区层（worktree，create-only）。

职责：
    用原生命令 `git worktree add <path> -b <branch>` 为任务建立独立
    工作区：路径 = <主检出的父目录>/<主检出目录名>-conductor-<task_id>，
    分支名 = conductor/<task_id>。路径或分支已存在 → ValueError（消息
    点名，绝不覆盖、绝不复用）。没有任何删除、合并、自动清理入口
    ——创建成功后的清理只能由用户手动做（`git worktree list` 查看，
    `git worktree remove` + 删分支）。

    子进程纪律复用 delivery.spawn_git：参数数组（不经 shell）、
    -c core.quotepath=false、单次超时取 delivery.effective_git_timeout()
    （共享截止期注册时被钳制；预算耗尽时 spawn_git 改抛
    delivery.DeliveryError，原样上抛）。

依赖：
    仅 Python 3 标准库（os / pathlib）+ runtime.delivery /
    runtime.writer_guard / runtime.messages；3.7 兼容语法，零第三方依赖。
"""

import os
import pathlib
import re

from runtime import delivery, messages, writer_guard

# worktree 路径后缀与分支前缀（create-only：永不覆盖、永不复用、永不回收）
PATH_SUFFIX = "-conductor-"
BRANCH_PREFIX = "conductor/"

WORKTREE_KEYS = ("path", "branch")

# 后缀词汇（task_id / name）：字母数字开头，仅含字母数字、点、下划线
# 与连字符，且不得含 ".."——后缀直接进 worktree 路径与分支名，拒绝
# 任何能越出主检出父目录的形态（检查在任何 git 调用之前；锚点 \Z：
# `$` 也匹配尾换行之前）
_SUFFIX_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*\Z")


def _valid_suffix(value) -> bool:
    """后缀词汇校验：非空 str、匹配 _SUFFIX_RE 且不含 ".."。"""
    return (isinstance(value, str) and value != ""
            and _SUFFIX_RE.match(value) is not None
            and ".." not in value)


def create(repo_root, task_id, *, name=None) -> dict:
    """为任务建立独立工作区，返回 {"path", "branch"}（恰两键）。

    - task_id / name：非空 str，字母数字开头、仅含字母数字、点、下划
      线与连字符，且不得含 ".."（后缀直接进 worktree 路径与分支名，
      拒绝任何能越出主检出父目录的形态；检查在任何 git 调用之前）；
      name 给出时作为路径后缀与分支名尾段覆盖 task_id（缺省用
      task_id）；非法 → ValueError（消息点名参数）；
    - 主检出根取 writer_guard.canonical_root（git 顶层优先），路径 =
      <父目录>/<目录名>-conductor-<后缀>，绝对路径正斜杠形式；
    - 预检：路径已存在（lexists，含悬空链接）→ ValueError；分支已存
      在（`git rev-parse --verify refs/heads/<branch>` 成功）→
      ValueError；两项预检都过才发 `git worktree add`；
    - `git worktree add` 非零返回码 → ValueError（消息点名命令、返回
      码与 stderr 摘要）；git 缺失 / 超时 / 观测预算耗尽时
      delivery.DeliveryError 原样上抛。
    """
    if not _valid_suffix(task_id):
        raise ValueError(messages.WORKTREE_TASK_ID_INVALID % (task_id,))
    if name is not None and not _valid_suffix(name):
        raise ValueError(messages.WORKTREE_NAME_INVALID % (name,))
    main_root = writer_guard.canonical_root(repo_root)
    suffix = name if name is not None else task_id
    branch = BRANCH_PREFIX + suffix
    parent = os.path.dirname(main_root)
    base_name = os.path.basename(main_root)
    path = pathlib.Path(parent) / ("%s%s%s" % (base_name, PATH_SUFFIX, suffix))
    path_posix = path.as_posix()
    # 预检 1：路径已存在（绝不覆盖、绝不复用）
    if os.path.lexists(str(path)):
        raise ValueError(messages.WORKTREE_PATH_EXISTS % path_posix)
    # 预检 2：分支已存在（rev-parse --verify 成功即已存在）
    code, _stdout, _stderr = delivery.spawn_git(
        main_root,
        ["rev-parse", "--verify", "--quiet", "refs/heads/" + branch],
        "worktree branch existence probe")
    if code == 0:
        raise ValueError(messages.WORKTREE_BRANCH_EXISTS
                         % (branch, path_posix))
    # 建立（原生 `git worktree add`；本模块唯一的写子进程）
    code, _stdout, stderr = delivery.spawn_git(
        main_root,
        ["worktree", "add", path_posix, "-b", branch],
        "worktree add")
    if code != 0:
        stderr_summary = stderr.decode("utf-8", errors="replace").strip()
        raise ValueError(messages.WORKTREE_CREATE_FAILED
                         % (path_posix, branch, code, main_root,
                            stderr_summary[:200]))
    return {"path": path_posix, "branch": branch}
