#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""GLM Conductor v3.2 Git 交付身份观测层（delivery observation）。

职责：
    单一共享观测入口 observe(repo_root, base_head=None)：一次只读 Git
    观测把仓库当前交付状态表达为 Git 原生事实（对象号 / mode / 路径 /
    状态码），比较用清单相等（compare），不哈希文件字节。四层：
      - committed：起始 HEAD（base_head）→ 当前 HEAD 的已提交净变化；
      - index：HEAD → 暂存条目；
      - worktree：暂存条目 → 工作区文件；
      - untracked：非忽略的未跟踪文件（只有 worktree 一侧）。
    每层一条记录对应「一个路径在一层上的状态」，恰含十二键：path /
    layer / status / orig_path / head_mode / head_oid / index_mode /
    index_oid / worktree_mode / worktree_oid / type / target；不适用
    的一侧为 None。facts 按 (path, layer) 排序；同一 (path, layer) 至
    多一条记录。

    Git 子进程纪律：全部命令用参数数组（不经 shell）、-c
    core.quotepath=false、UTF-8 errors="replace" 解码、单次超时受共享
    单调截止期钳制（预算耗尽不发起子进程、直接抛 DeliveryError）；
    全程只读——hash-object 不带 -w、无 stash、不写对象库。

    守卫回合内的观测共享：begin_status_sharing() 开启后「仓库根 +
    base_head」相同的调用复用同一次整段 observe 结果（同一观测瞬点，
    安全复用），回合结束 end_status_sharing() 清空缓存。预算与共享实
    现自 ownership 收敛到这里（单一实现），ownership 原名再导出，现有
    消费者不受影响。

依赖：
    仅 Python 3 标准库（os / subprocess / stat / time / datetime），
    零第三方依赖，`python3 -S` 可运行。

比较口径：
    交付身份 = head + branch + facts 清单相等（compare）；验收、终
    审、完成守卫消费同一观测入口，任何 Git 可见变化（内容 / mode /
    路径 / 分支 / HEAD）都改变身份。
"""

import os
import re
import stat
import subprocess
import time
from datetime import datetime, timezone

# 默认 git 子进程超时（秒）；可由环境变量 GLM_CONDUCTOR_GIT_TIMEOUT 覆盖（范围 1.0~30.0 秒）
DEFAULT_GIT_TIMEOUT_SECONDS = 3.0
GIT_TIMEOUT_ENV_VAR = "GLM_CONDUCTOR_GIT_TIMEOUT"

# git 对象号合法格式：完整 40 位（sha1）或 64 位（sha256）十六进制
# （大小写均可）。base_head 进入 git 的修订参数位，必须是对象号或
# None——绝不允许选项样式的字符串在选项位置注入子命令参数
# （delivery 不导入 runtime.state，本模块自持同一模式）
_GIT_OID_RE = re.compile(r"^(?:[0-9a-fA-F]{40}|[0-9a-fA-F]{64})$")


class DeliveryError(Exception):
    """Git 交付观测的结构性错误（非 git 目录、未合并冲突、脏子模块、
    git 调用失败、观测预算耗尽等）——明确阻塞，不静默忽略。"""


# —— 共享单调截止期与观测共享（Stop 完成守卫 opt-in） ——
#
# Stop 完成守卫（hooks/stop_gate.py）在本进程内注册共享单调截止期后，
# 单次 git 子进程超时 = min(env 配置值, 距截止期剩余总预算)——env 调大
# 也绝不击穿钩子 timeoutMs=5000 总预算。同一守卫回合内同仓库根复用同
# 一次整段 observe 结果（拒绝 3s+3s+3s 串行叠加）；回合结束即注销。
# 未注册 / 未开启（CLI / 直接调用）时行为与历史完全一致。

_DEADLINE = None  # time.monotonic 绝对值或 None（未注册）
_STATUS_SHARING = False  # 守卫回合内的观测共享开关
_SHARED_OBSERVATION = {}  # (normcase 仓库根, base_head) -> 整次 observe 结果 dict


def get_git_timeout() -> float:
    """获取 git 子进程超时（秒）。默认 3.0s；支持环境变量覆盖（1.0~30.0s）。"""
    raw = os.environ.get(GIT_TIMEOUT_ENV_VAR)
    if raw is not None and raw.strip() != "":
        try:
            val = float(raw)
            if 1.0 <= val <= 30.0:
                return val
        except (ValueError, TypeError):
            pass
    return DEFAULT_GIT_TIMEOUT_SECONDS


def set_git_deadline(deadline) -> None:
    """注册共享单调截止期（time.monotonic 绝对值；None 注销）。

    仅 Stop 完成守卫进程调用：注册后 observe 的单次 git 超时被
    effective_git_timeout() 钳制在剩余总预算内；预算耗尽时不发起子进
    程、直接抛 DeliveryError（结构性错误，走调用方降级路径）。
    """
    global _DEADLINE
    _DEADLINE = deadline


def clear_git_deadline() -> None:
    """注销共享单调截止期（等价 set_git_deadline(None)；幂等）。"""
    set_git_deadline(None)


def effective_git_timeout() -> float:
    """单次 git 子进程超时（秒）= min(env 配置值, 距共享截止期剩余预算)。

    未注册截止期时恒等于 get_git_timeout()；已注册且剩余预算更小时
    取剩余预算——绝不因 env 调大而击穿守卫总预算。返回值可能 ≤0
    （预算已尽），调用方必须先于 spawn 拒绝。
    """
    timeout = get_git_timeout()
    if _DEADLINE is not None:
        remaining = _DEADLINE - time.monotonic()
        if remaining < timeout:
            timeout = remaining
    return timeout


def begin_status_sharing() -> None:
    """开启观测共享（Stop 完成守卫回合入口；幂等）。

    开启后「仓库根 + base_head」相同的首次 observe 发起真实 git 观测
    并缓存整段结果，其后相同键调用直接复用缓存（同一观测瞬点，安全
    复用——求值全程在同一守卫回合内完成）；仅钩子进程开启，CLI / 直
    接调用方零影响。缓存键为规范仓库根 + base_head（None 与各对象号
    各自成键）——无基线调用与各基线调用各观测一次，任一侧已提交的
    越界改动都不会被另一侧的缓存隐藏。
    """
    global _STATUS_SHARING
    _STATUS_SHARING = True


def end_status_sharing() -> None:
    """关闭并丢弃观测共享缓存（守卫回合 finally 注销；幂等）。"""
    global _STATUS_SHARING
    _STATUS_SHARING = False
    _SHARED_OBSERVATION.clear()


# —— 只读 git 子进程纪律 ——

def spawn_git(repo_root, args, purpose, input_bytes=None):
    """发起一次只读 git 子进程，返回 (returncode, stdout, stderr)。

    公开面：worktree.py 等消费方复用同一套子进程纪律（参数数组、
    core.quotepath=false、共享超时预算），不复制子进程纪律。

    纪律：命令恒为参数数组（不经 shell）、-c core.quotepath=false、
    cwd=repo_root、单次超时 = effective_git_timeout()；预算耗尽不发起
    子进程、直接抛 DeliveryError；git 可执行不存在 / 超时同样抛
    DeliveryError。返回码交由调用方判定（rev-parse HEAD / symbolic-ref
    的「期望失败」探测不视为错误）。
    """
    timeout = effective_git_timeout()
    if timeout <= 0:
        raise DeliveryError(
            "git observation budget exhausted (shared Stop completion-gate"
            " deadline has passed); skipping %s (repo=%s)"
            % (purpose, repo_root))
    command = ["git", "-c", "core.quotepath=false"] + list(args)
    try:
        proc = subprocess.run(
            command, cwd=str(repo_root), input=input_bytes,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=timeout)
    except FileNotFoundError as exc:
        raise DeliveryError(
            "git call failed: git executable not found (%s)" % exc) from exc
    except subprocess.TimeoutExpired as exc:
        raise DeliveryError(
            "git call failed: %s timed out (>%.1f s, repo=%s; if the"
            " repository is very large or has many dirty files, adjust the"
            " threshold via the GLM_CONDUCTOR_GIT_TIMEOUT environment"
            " variable)"
            % (purpose, timeout, repo_root)) from exc
    return proc.returncode, proc.stdout, proc.stderr


def _run_git(repo_root, args, purpose, input_bytes=None):
    """同 spawn_git，但非零返回码即 DeliveryError（消息含 returncode
    与 stderr 摘要前 200 字符，格式对齐旧 ownership 实现）。"""
    code, stdout, stderr = spawn_git(repo_root, args, purpose, input_bytes)
    if code != 0:
        stderr_summary = stderr.decode("utf-8", errors="replace").strip()
        raise DeliveryError(
            "git call failed: %s returned returncode=%d (repo=%s);"
            " stderr: %s"
            % (purpose, code, repo_root, stderr_summary[:200]))
    return stdout


def _decode(bytes_value) -> str:
    """子进程输出解码：UTF-8 errors="replace"（文件名不因编码丢真）。"""
    return bytes_value.decode("utf-8", errors="replace")


def is_conductor_internal(path) -> bool:
    """path（正斜杠相对路径）是否在编排器自身的 .glm-conductor 目录下。

    该目录自身及其下路径一律不算用户仓库改动——observe 的 facts 过滤与
    ownership.scope_report 的候选过滤共用这一条规则。
    """
    return path == ".glm-conductor" or path.startswith(".glm-conductor/")


def _copy_observation(observation) -> dict:
    """观测结果复制（facts 数组与每条事实 dict 都换新；调用方改动不
    污染共享缓存。十二键的值都是标量，dict 浅复制足够）。"""
    return {
        "head": observation["head"],
        "branch": observation["branch"],
        "facts": [dict(fact) for fact in observation["facts"]],
        "observed_at": observation["observed_at"],
    }


def _cache_key(repo_root, base_head) -> "tuple":
    """共享观测缓存键：(normcase 后的规范化绝对仓库根, base_head)。

    base_head 参与键（None 与各对象号各自成键）：无基线调用与各基线
    调用各观测一次——否则先发生的无基线调用会把已提交的越界改动对
    后续 base 基线观测隐藏（committed 层缺失）。
    """
    return (os.path.normcase(os.path.abspath(str(repo_root))), base_head)


# —— porcelain v2 -z / diff --raw -z 解析 ——

def _check_submodule_flags(sub, path) -> None:
    """子模块标志含 M（已修改内容）或 U（含未跟踪内容）→ DeliveryError。

    子模块工作区内容不是本仓库对象，无法用对象号表达——明确阻塞，
    不静默忽略。C 标志（指针移动）可用对象号表达，放行到各层记录
    （工作区侧全零对象号会在 hash-object 批处理处显式阻塞，见
    _observe_impl）。
    """
    if sub.startswith("S") and ("M" in sub[1:] or "U" in sub[1:]):
        raise DeliveryError(
            "submodule with modified or untracked content is not supported"
            " by delivery observation; content-level submodule state cannot"
            " be expressed as object ids (path=%r)" % (path,))


def _parse_status_v2(text):
    """解析 git status --porcelain=v2 -z --untracked-files=all 输出。

    返回 (changed, untracked)：changed 为路径列表（rename / copy 只收
    新路径；源路径由各层 diff --raw 侧记录为 orig_path）；untracked 为
    未跟踪路径集合。未合并冲突条目（u 记录）、子模块标志含 M / U、
    带尾斜杠的未跟踪路径（嵌套 Git 仓库）→ DeliveryError，消息点名
    路径。
    """
    entries = text.split("\0")
    changed = []
    untracked = set()
    index = 0
    total = len(entries)
    while index < total - 1:
        entry = entries[index]
        index += 1
        if entry == "":
            continue
        if entry.startswith("1 "):
            # 1 <XY> <sub> <mH> <mI> <mW> <hH> <hI> <path>
            parts = entry.split(" ", 8)
            if len(parts) != 9:
                raise DeliveryError(
                    "unsupported git status record: %r" % (entry,))
            sub, path = parts[2], parts[8]
            _check_submodule_flags(sub, path)
            changed.append(path)
        elif entry.startswith("2 "):
            # 2 <XY> <sub> <mH> <mI> <mW> <hH> <hI> <X><score> <path>
            # + NUL 分隔的 origPath 段（实测 git 2.47：path 在前、orig 在后）
            parts = entry.split(" ", 9)
            if len(parts) != 10:
                raise DeliveryError(
                    "unsupported git status record: %r" % (entry,))
            if index >= total - 1:
                raise DeliveryError(
                    "truncated git status rename record: %r" % (entry,))
            index += 1  # origPath 段已消费（changed 只收新路径）
            sub, path = parts[2], parts[9]
            _check_submodule_flags(sub, path)
            changed.append(path)
        elif entry.startswith("u "):
            # u <XY> <sub> <m1> <m2> <m3> <mW> <h1> <h2> <h3> <path>
            parts = entry.split(" ", 10)
            if len(parts) != 11:
                raise DeliveryError(
                    "unsupported git status record: %r" % (entry,))
            raise DeliveryError(
                "unmerged (conflict) entries are not supported by delivery"
                " observation; resolve the conflict first (path=%r)"
                % (parts[10],))
        elif entry.startswith("? "):
            parts = entry.split(" ", 1)
            if len(parts) != 2 or parts[1] == "":
                raise DeliveryError(
                    "unsupported git status record: %r" % (entry,))
            if parts[1].endswith("/"):
                # 含 .git 的未跟踪目录（嵌套 Git 仓库）：hash-object 读
                # 目录必败且只能报 git 原始错误——在此明确阻塞并给出处
                # 置指引，不静默忽略
                raise DeliveryError(
                    "untracked nested git repository is not supported by"
                    " delivery observation (path=%r); remove it, add it to"
                    " .gitignore, or convert it to a submodule and retry"
                    % (parts[1],))
            untracked.add(parts[1])
        elif entry.startswith("! "):
            # 被忽略条目（仅 --ignored 才出现；防御性跳过）
            continue
        else:
            raise DeliveryError(
                "unsupported git status record: %r" % (entry,))
    return changed, untracked


def _parse_raw_diff(text, purpose):
    """解析 git diff --raw -z --full-index --no-abbrev 输出。

    每条记录 → (src_mode, dst_mode, src_oid, dst_oid, status, path,
    orig_path)。status 为单字母（R/C 的 score 数字剥离）。实测 git
    2.47：R/C 记录的字段顺序是 origPath 在前、path 在后（与 porcelain
    v2 相反）。
    """
    records = []
    fields = text.split("\0")
    index = 0
    total = len(fields)
    while index < total - 1:
        record = fields[index]
        index += 1
        if record == "":
            continue
        if not record.startswith(":"):
            raise DeliveryError(
                "unsupported git diff --raw record (%s): %r"
                % (purpose, record))
        body = record[1:].split(" ")
        if len(body) != 5:
            raise DeliveryError(
                "unsupported git diff --raw record (%s): %r"
                % (purpose, record))
        src_mode, dst_mode, src_oid, dst_oid, status = body
        if index >= total - 1:
            raise DeliveryError(
                "truncated git diff --raw record (%s): %r"
                % (purpose, record))
        if status[0] in ("R", "C"):
            # R/C：origPath 段在前、path 段在后（与 porcelain v2 相反）
            if index + 1 >= total - 1:
                raise DeliveryError(
                    "truncated git diff --raw rename record (%s): %r"
                    % (purpose, record))
            orig_path = fields[index]
            path = fields[index + 1]
            index += 2
        else:
            orig_path = None
            path = fields[index]
            index += 1
        records.append((src_mode, dst_mode, src_oid, dst_oid,
                        status[0], path, orig_path))
    return records


# —— 事实记录 ——

def _fact(path, layer, status, orig_path, head_mode, head_oid,
          index_mode, index_oid, worktree_mode, worktree_oid,
          ftype, target) -> dict:
    """构造恰含十二键的事实记录（合同 2.3 形状；不适用的一侧为 None）。"""
    return {
        "path": path,
        "layer": layer,
        "status": status,
        "orig_path": orig_path,
        "head_mode": head_mode,
        "head_oid": head_oid,
        "index_mode": index_mode,
        "index_oid": index_oid,
        "worktree_mode": worktree_mode,
        "worktree_oid": worktree_oid,
        "type": ftype,
        "target": target,
    }


def _normal_mode(mode):
    """raw 侧 mode 归一：全零（000000）→ None（该侧不适用）。"""
    if mode == "000000":
        return None
    return mode


def _normal_oid(oid):
    """raw 侧对象号归一：全零 → None（该侧不适用；兼容 sha1/sha256 长度）。"""
    if oid.strip("0") == "":
        return None
    return oid


def _symlink_target(repo_root, path) -> str:
    """符号链接目标：os.readlink；不支持符号链接的文件系统上回退为读
    文件文本（读取失败 → DeliveryError，不静默吞掉）。"""
    full = os.path.join(str(repo_root), path)
    try:
        return os.readlink(full)
    except (OSError, NotImplementedError, ValueError):
        try:
            with open(full, "rb") as handle:
                return handle.read().decode("utf-8", errors="replace")
        except OSError as exc:
            raise DeliveryError(
                "failed to read symlink target (path=%r, repo=%s): %s"
                % (path, repo_root, exc)) from exc


def _type_and_target(head_mode, index_mode, worktree_mode,
                     head_oid, index_oid):
    """type 判定与 symlink 目标来源选择（本函数不读文件系统、不发起
    git 调用；实际取值延后，见 _observe_impl 的目标落值步骤）。

    type：head / index / worktree 三侧 mode 任一为 120000 → symlink；
    否则任一侧为 160000 → gitlink；否则 file。不变量：任何一条事实
    记录里 target 非空当且仅当 type == "symlink"。

    target 来源按优先级取第一个可得者，随 (ftype, source) 返回：
      - ("fs",)：worktree 侧是 symlink → 读工作区文件系统（不支持
        symlink 的文件系统上回退读文件文本，见 _symlink_target）；
      - ("blob", oid)：worktree 侧不是 symlink 时，index 侧是 symlink →
        index 侧对象号的 blob 内容；否则 HEAD 侧是 symlink → HEAD 侧
        对象号的 blob 内容（一次 cat-file --batch 批量取，只读）。
      - None：type 非 symlink（target 为 None）。
    """
    if (head_mode == "120000" or index_mode == "120000"
            or worktree_mode == "120000"):
        # worktree 侧链接 → index 侧 blob → HEAD 侧 blob（取值链不变）
        if worktree_mode == "120000":
            return "symlink", ("fs",)
        if index_mode == "120000":
            return "symlink", ("blob", index_oid)
        # 仅 HEAD 侧是 symlink：target 取 HEAD 侧对象号的 blob 内容
        return "symlink", ("blob", head_oid)
    if (head_mode == "160000" or index_mode == "160000"
            or worktree_mode == "160000"):
        return "gitlink", None
    return "file", None


def _fetch_blob_texts(repo_root, oids) -> dict:
    """一次 git cat-file --batch 批量取对象内容（只读，无 -w）。

    stdin 逐行喂对象号（去重保序，None 跳过），输出按 --batch 格式逐
    条解析：<oid> SP <type> SP <size> NUL <content> LF。缺失 / 歧义对
    象、类型非 blob、输出截断 → DeliveryError。返回 {请求对象号: 文本}。
    """
    ordered = []
    seen = set()
    for oid in oids:
        if oid is not None and oid not in seen:
            seen.add(oid)
            ordered.append(oid)
    if not ordered:
        return {}
    payload = "".join(oid + "\n" for oid in ordered).encode("utf-8")
    stdout = _run_git(repo_root, ["cat-file", "--batch"],
                      "cat-file --batch", input_bytes=payload)
    results = {}
    pos = 0
    for oid in ordered:
        newline = stdout.find(b"\n", pos)
        if newline < 0:
            raise DeliveryError(
                "git cat-file --batch output truncated (repo=%s)"
                % (repo_root,))
        header = _decode(stdout[pos:newline])
        fields = header.split(" ")
        if len(fields) != 3 or fields[1] != "blob":
            raise DeliveryError(
                "git cat-file --batch: expected a blob object for %s,"
                " got %r (repo=%s)" % (oid, header, repo_root))
        try:
            size = int(fields[2])
        except ValueError as exc:
            raise DeliveryError(
                "unsupported git cat-file --batch record for %s (repo=%s)"
                % (oid, repo_root)) from exc
        start = newline + 1
        end = start + size
        if end > len(stdout) or stdout[end:end + 1] != b"\n":
            raise DeliveryError(
                "git cat-file --batch output truncated for %s (repo=%s)"
                % (oid, repo_root))
        results[oid] = _decode(stdout[start:end])
        pos = end + 1
    return results


def _hash_paths(repo_root, paths) -> dict:
    """批量求工作区文件的真实对象号（不带 -w，只读）。返回 {path: oid}。

    --stdin-paths 以换行分隔路径：文件名里含换行 / 回车的路径无法
    安全地进批（会破坏逐行配对），这一类逐个用 `git hash-object --
    <path>`（参数数组不经 shell，"--" 后参数不再是选项位）求值；
    其余路径保持一次批调用（--stdin-paths，无名字含换行时恒一次
    git 调用，输出顺序与输入一致）。结果键序 = 输入顺序，每个输入
    路径恰一条记录。
    """
    ordered = list(paths)
    if not ordered:
        return {}
    plain = [p for p in ordered if "\n" not in p and "\r" not in p]
    odd = [p for p in ordered if "\n" in p or "\r" in p]
    results = {}
    if plain:
        payload = "".join(p + "\n" for p in plain).encode("utf-8")
        stdout = _run_git(repo_root, ["hash-object", "--stdin-paths"],
                          "hash-object --stdin-paths", input_bytes=payload)
        lines = [line for line in _decode(stdout).splitlines() if line != ""]
        if len(lines) != len(plain):
            raise DeliveryError(
                "git hash-object returned %d oids for %d paths (repo=%s)"
                % (len(lines), len(plain), repo_root))
        results.update(zip(plain, lines))
    for path in odd:
        # --stdin-paths is newline-separated: a name with a line break in
        # it cannot travel in the batch, so each one is asked for on its own
        stdout = _run_git(repo_root, ["hash-object", "--", path],
                          "hash-object (single path)")
        oid = _decode(stdout).strip()
        if oid == "" or "\n" in oid:
            raise DeliveryError(
                "git hash-object returned no single oid for a path (repo=%s)"
                % (repo_root,))
        results[path] = oid
    return {path: results[path] for path in ordered}


def _empty_tree_oid(repo_root) -> str:
    """空树对象号（hash-object -t tree --stdin，只读；sha1/sha256 仓库
    通用）。仅 unborn 仓库的 index 层比较使用。"""
    stdout = _run_git(repo_root, ["hash-object", "-t", "tree", "--stdin"],
                      "hash-object -t tree --stdin", input_bytes=b"")
    return _decode(stdout).strip()


# —— 观测入口 ——

def _require_oid(value, what):
    """校验修订号参数为完整 git 对象号或 None（零 git 调用的纯校验）。

    base_head 进入 git 的修订参数位（observe 的 committed 层 diff 与
    commit_summary 的 log）；非 None 且非完整对象号（40 / 64 位十六
    进制）→ DeliveryError——绝不发起 git 子进程。"""
    if value is None:
        return None
    if isinstance(value, str) and _GIT_OID_RE.match(value):
        return value
    raise DeliveryError(
        "delivery: %s must be a full git object id (40 or 64 hex digits)"
        " or null, got %.80r" % (what, value))


def observe(repo_root, base_head=None) -> dict:
    """观测当前交付身份（只读；单一共享入口）。

    返回合同 2.3 形状：{"head", "branch", "facts", "observed_at"}；
    facts 按 (path, layer) 排序，每条记录恰含十二键。base_head 给出且
    与当前 HEAD 不同（head 非 None）时才产生 committed 层事实。
    base_head 非 None 且不是完整 git 对象号（40 / 64 位十六进制）→
    DeliveryError（在任何 git 调用之前拒绝）。

    只读纪律：全部 git 调用无 -w、无 stash、不写对象库；工作区侧全零
    对象号用一次 hash-object --stdin-paths（无 -w）批量求真。

    错误（DeliveryError，明确阻塞不静默）：非 git 目录、未合并冲突、
    未跟踪嵌套 Git 仓库（带尾斜杠的未跟踪路径）、子模块标志含 M / U
    （内容无法用对象号表达）、子模块指针移动的工作区侧对象号不可得
    （hash-object 读目录失败）、git 失败 / 超时、预算耗尽、base_head
    非对象号。

    观测共享：begin_status_sharing() 开启后「仓库根 + base_head」相同
    的调用复用整段缓存结果，键为 (normcase(abspath(root)), base_head)。
    """
    base_head = _require_oid(base_head, "base_head")
    if _STATUS_SHARING:
        key = _cache_key(repo_root, base_head)
        cached = _SHARED_OBSERVATION.get(key)
        if cached is not None:
            return _copy_observation(cached)
    result = _observe_impl(repo_root, base_head)
    if _STATUS_SHARING:
        _SHARED_OBSERVATION[_cache_key(repo_root, base_head)] = result
        return _copy_observation(result)
    return result


def _observe_impl(repo_root, base_head):
    root = str(repo_root)
    # 步骤 1：head 与 branch（期望失败探测：unborn / detached 不算错误）
    code, stdout, _stderr = spawn_git(
        root, ["rev-parse", "HEAD"], "rev-parse HEAD")
    head = _decode(stdout).strip() if code == 0 else None
    code, stdout, _stderr = spawn_git(
        root, ["symbolic-ref", "-q", "--short", "HEAD"],
        "symbolic-ref HEAD")
    branch = _decode(stdout).strip() if code == 0 else None
    # 步骤 2：status（同时校验仓库性——非 git 目录在此显式报错）
    changed, untracked = _parse_status_v2(_decode(_run_git(
        root, ["status", "--porcelain=v2", "-z", "--untracked-files=all"],
        "status --porcelain=v2")))
    facts = []
    # symlink 目标来源待落值清单：(fact dict, source)。blob 类来源延后
    # 到目标落值步骤用一次 cat-file --batch 批量取（一次观测最多一次
    # 这样的调用，没有需要取的对象号时不发起）
    pending = []
    # 步骤 3：committed 层（仅当 base_head 给出、head 非 None 且两者不同）
    if base_head is not None and head is not None and base_head != head:
        raw = _decode(_run_git(
            root,
            ["diff", "--raw", "-z", "--full-index", "--no-abbrev",
             "--find-renames", str(base_head), str(head), "--"],
            "diff --raw (committed layer)"))
        for (src_mode, dst_mode, src_oid, dst_oid, status, path,
                orig_path) in _parse_raw_diff(raw, "committed"):
            head_mode = _normal_mode(src_mode)
            head_oid = _normal_oid(src_oid)
            index_mode = _normal_mode(dst_mode)
            index_oid = _normal_oid(dst_oid)
            ftype, source = _type_and_target(
                head_mode, index_mode, None, head_oid, index_oid)
            fact = _fact(
                path, "committed", status, orig_path,
                head_mode, head_oid, index_mode, index_oid,
                None, None, ftype, None)
            facts.append(fact)
            pending.append((fact, source))
    # 步骤 4：index 层（HEAD → index；unborn 仓库与空树比较）
    cached_args = ["diff", "--cached", "--raw", "-z", "--full-index",
                   "--no-abbrev", "--find-renames"]
    if head is None:
        cached_args.append(_empty_tree_oid(root))
    raw = _decode(_run_git(
        root, cached_args, "diff --cached --raw (index layer)"))
    for (src_mode, dst_mode, src_oid, dst_oid, status, path,
            orig_path) in _parse_raw_diff(raw, "index"):
        head_mode = _normal_mode(src_mode)
        head_oid = _normal_oid(src_oid)
        index_mode = _normal_mode(dst_mode)
        index_oid = _normal_oid(dst_oid)
        ftype, source = _type_and_target(
            head_mode, index_mode, None, head_oid, index_oid)
        fact = _fact(
            path, "index", status, orig_path,
            head_mode, head_oid, index_mode, index_oid,
            None, None, ftype, None)
        facts.append(fact)
        pending.append((fact, source))
    # 步骤 5：worktree 层（index → 工作区）；全零工作区侧对象号先收集，
    # 稍后用一次 hash-object --stdin-paths 批量求真（D 条目与符号链接
    # 除外：前者的工作区侧不适用，后者对象号恒 None、target 记链接目标；
    # gitlink 的工作区侧全零 → hash-object 读目录失败 → 显式阻塞）
    raw = _decode(_run_git(
        root,
        ["diff", "--raw", "-z", "--full-index", "--no-abbrev",
         "--find-renames"],
        "diff --raw (worktree layer)"))
    prepared_worktree = []
    hash_paths = []
    for (src_mode, dst_mode, src_oid, dst_oid, status, path,
            orig_path) in _parse_raw_diff(raw, "worktree"):
        index_mode = _normal_mode(src_mode)
        index_oid = _normal_oid(src_oid)
        worktree_mode = _normal_mode(dst_mode)
        worktree_oid = _normal_oid(dst_oid)
        if worktree_mode is None or worktree_mode == "120000":
            # D 条目（工作区侧不适用）与符号链接：对象号恒 None
            worktree_oid = None
        elif worktree_oid is None:
            hash_paths.append(path)
        ftype, source = _type_and_target(
            None, index_mode, worktree_mode, None, index_oid)
        prepared_worktree.append((path, status, orig_path, index_mode,
                                  index_oid, worktree_mode, worktree_oid,
                                  ftype, source))
    # 步骤 6：untracked 层（lstat 定 mode / type；常规文件进 hash 批）
    prepared_untracked = []
    for path in sorted(untracked):
        full = os.path.join(root, path)
        try:
            stats = os.lstat(full)
        except OSError as exc:
            raise DeliveryError(
                "failed to stat untracked path (path=%r, repo=%s): %s"
                % (path, root, exc)) from exc
        if stat.S_ISLNK(stats.st_mode):
            mode = "120000"
            ftype, target = "symlink", _symlink_target(root, path)
        elif os.name == "nt":
            mode = "100644"
            ftype, target = "file", None
            hash_paths.append(path)
        elif stats.st_mode & 0o111:
            mode = "100755"
            ftype, target = "file", None
            hash_paths.append(path)
        else:
            mode = "100644"
            ftype, target = "file", None
            hash_paths.append(path)
        prepared_untracked.append((path, mode, ftype, target))
    # 一次批量 hash-object（不带 -w）覆盖 worktree + untracked 两层
    oids = _hash_paths(root, hash_paths)
    for (path, status, orig_path, index_mode, index_oid, worktree_mode,
            worktree_oid, ftype, source) in prepared_worktree:
        if worktree_mode is not None and worktree_mode != "120000" \
                and worktree_oid is None:
            if path not in oids:
                raise DeliveryError(
                    "git hash-object returned no oid for %r (repo=%s)"
                    % (path, root))
            worktree_oid = oids[path]
        fact = _fact(
            path, "worktree", status, orig_path,
            None, None, index_mode, index_oid,
            worktree_mode, worktree_oid, ftype, None)
        facts.append(fact)
        pending.append((fact, source))
    for (path, mode, ftype, target) in prepared_untracked:
        if ftype == "file":
            if path not in oids:
                raise DeliveryError(
                    "git hash-object returned no oid for %r (repo=%s)"
                    % (path, root))
            oid = oids[path]
        else:
            oid = None
        facts.append(_fact(
            path, "untracked", "?", None,
            None, None, None, None, mode, oid, ftype, target))
    # 目标落值：blob 类来源一次 cat-file --batch 批量取（只读，无 -w），
    # fs 类来源读工作区文件系统；source None 的记录 target 保持 None
    blob_oids = [source[1] for _fact, source in pending
                 if source is not None and source[0] == "blob"]
    blobs = _fetch_blob_texts(root, blob_oids)
    for fact, source in pending:
        if source is None:
            continue
        if source[0] == "fs":
            fact["target"] = _symlink_target(root, fact["path"])
        else:
            if source[1] not in blobs:
                raise DeliveryError(
                    "git cat-file returned no blob for %r (repo=%s)"
                    % (source[1], root))
            fact["target"] = blobs[source[1]]
    # facts 按 (path, layer) 排序；observed_at 为 UTC ISO8601 毫秒
    # `.glm-conductor` 目录自身及其下路径一律不出现在 facts（编排器
    # 自身账本，不属于用户仓库改动；与 git_touched_files 豁免同口径）
    facts = [fact for fact in facts
             if not is_conductor_internal(fact["path"])]
    facts.sort(key=lambda item: (item["path"], item["layer"]))
    return {
        "head": head,
        "branch": branch,
        "facts": facts,
        "observed_at": datetime.now(timezone.utc).isoformat(
            timespec="milliseconds"),
    }


def compare(a, b) -> bool:
    """两个 observe 结果是否为同一交付：facts / head / branch 相同
    （observed_at 忽略）。清单相等口径：路径、层、状态码、对象号、
    mode、type、target 全等。"""
    return (a["head"] == b["head"]
            and a["branch"] == b["branch"]
            and a["facts"] == b["facts"])


def commit_summary(repo_root, base_head, limit=50) -> list:
    """基线到当前 HEAD 的已提交摘要（只读）。

    返回 [{"oid", "subject"}]，最多 limit 条，新的在前（git log 缺省
    顺序）。limit 为 int（bool 除外）时：count = max(int(limit), 0)，
    log 恒带 -n <count>（由 git 侧截断，不再整段打印后 Python 侧切
    片）；count == 0 → 空清单，不发起任何 git 调用。其余 limit（如
    None）：不带 -n（无界），返回前按 entries[:limit] 截断。
    base_head 为 None → 空清单；非 None 且不是完整 git 对象号
    （40 / 64 位十六进制）→ DeliveryError（在任何 git 调用之前拒绝）；
    解析失败（非零返回码，含基线不可解析 / 超出仓库历史）→ 空清单。
    格式串用 %H%x00%s%x00（NUL 分隔），不与 -z 混用。主题为空的提交
    保留为 {"oid": oid, "subject": ""}，只有空对象号跳过（L11：不再
    丢弃空主题提交）。"""
    base_head = _require_oid(base_head, "base_head")
    if base_head is None:
        return []
    count = None
    if isinstance(limit, int) and not isinstance(limit, bool):
        count = max(int(limit), 0)
        if count == 0:
            return []
    args = ["log"]
    if count is not None:
        args += ["-n", str(count)]
    args += ["--format=%H%x00%s%x00", "%s..HEAD" % base_head, "--"]
    code, stdout, _stderr = spawn_git(
        repo_root, args, "commit summary (git log base..HEAD)")
    if code != 0:
        return []
    fields = _decode(stdout).split("\x00")
    entries = []
    for index in range(0, max(0, len(fields) - 1), 2):
        oid = fields[index]
        subject = fields[index + 1]
        if oid == "":
            continue
        entries.append({"oid": oid, "subject": subject})
    if count is not None:
        return entries
    return entries[:limit]
