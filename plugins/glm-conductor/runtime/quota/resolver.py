#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""GLM Conductor 运行时额度窗口观测层。

包外公共入口恰两个：
    resolve_window(repo_root, *, now=None) -> dict
        恒返回恰五键 {"status", "remaining_percent", "reset_at",
        "source", "family"}，绝不抛异常。family 是应答所属的 provider
        家族（"zai" / "bigmodel"），没有数据时为 None——status /
        doctor 用它说明这个额度窗口属于哪个账户家族；
    cached_reset_at(repo_root, *, now=None) -> str | None
        只读缓存文件的下一个额度重置时刻（绝不凭证 / 绝不网络 /
        绝不写盘），给必须保持离线的调用方的 reset_at 提示面。

四级层级（顺序即优先级，逐级降级）：

    1. fresh cache    本地缓存存在、属于当前凭证身份且距上次抓取
                      ≤ CACHE_TTL_FRESH_SECONDS（300 秒）→ 直接采信
                      缓存 status，绝不发网络（缓存来自未来时最多
                      CLOCK_SKEW_TOLERANCE_SECONDS 秒的负年龄仍按
                      新鲜处理，更远的未来视为过期、重新抓取）；
    2. provider fetch 缓存缺失 / 过期 → 解析凭证并经 provider 抓取
                      → parser.evaluate 四态 → 原子写缓存 → 采信
                      provider 结果；
    3. stale cache    provider 链路任何一环失败（无凭证 / 网络 /
                      解析 / 写盘）→ 回退本地缓存（不论多旧）；
    4. UNKNOWN        无缓存可用 → status="UNKNOWN"（fail-open，
                      不阻塞派发）。

纪律（本模块的硬边界）：
    - 绝不重试网络：provider 探测按 _PROVIDER_ORDER 装配顺序
      （zai → bigmodel，任一成功即用）逐个尝试一轮后立即放弃，不对
      同一 provider 二次尝试；zcode-provider 来源的凭据只发给
      PROVIDER_NAMES_BY_CREDENTIAL_SOURCE 允许的探测名（env / None
      等未收录来源不过滤、保持装配序），过滤后无可用探测也绝不换用
      被排除的 provider，按降级链直落 stale 缓存 / UNKNOWN；
    - 异常绝不外泄：QuotaProviderError 只取 kind 分类、其余异常只取
      类型名进内部降级原因——绝不透传异常文本（可能携带 URL / 响应
      体）；resolve_window 本身恒不抛；
    - 凭证安全：返回 dict 与缓存文件绝不含凭证材料（key 只在 provider
      构造内部用作 Authorization 头，本模块不落盘、不拼进任何字符串）；
    - 缓存绑定凭证身份：缓存文件记录 16-hex 非秘密指纹
      provider_identity_hash（sha256("来源:凭证") 前缀截断，不含也不
      可还原凭证材料；它是防止跨账户复用缓存的手段，不是交付身份哈
      希）；fresh / stale 两层复用一律要求缓存指纹 == 当前指纹——异
      身份 / 无指纹缓存既不当新鲜快照也不充当 stale 回退（降级链直落
      UNKNOWN，fail-open 不虚构）；
    - 绝不虚构数据：无缓存且 provider 不可用 → UNKNOWN，其余键 None。

测试注入纪律（全部测试零真实网络）：
    provider 构造经模块级工厂 _build_providers(api_key)（测试
    monkeypatch 本函数注入 fake provider）；凭证解析经模块级
    resolve_credential 名字（测试 monkeypatch 注入，或注入
    (None, None) 模拟无凭证）。

依赖：
    仅 Python 3.7 标准库（json / os / datetime / hashlib）+
    runtime.durable_io（缓存原子写），零第三方依赖。
"""

import hashlib
import json
import os
from datetime import datetime, timezone

from runtime import durable_io
from runtime.quota.bigmodel import BigModelQuotaProvider
from runtime.quota.credentials import resolve_credential
from runtime.quota import parser
from runtime.quota.parser import QUOTA_STATUSES, evaluate
from runtime.quota.provider import QuotaProviderError
from runtime.quota.time_utils import _parse_iso_utc
from runtime.quota.zai import ZaiQuotaProvider

# —— 词汇表常量 ——

# 解析来源词汇（返回 dict 的 source 取值，与四级层级一一对应；
# "none" 表示无缓存也无 provider 结果）
QUOTA_SOURCES = ("cache_fresh", "provider", "cache_stale", "none")

# 本地缓存新鲜期（秒）：距上次成功抓取不超过该值即直接采信缓存，
# 绝不发网络（层级 1；过期后走 provider，失败再回退 stale 缓存）
CACHE_TTL_FRESH_SECONDS = 300

# 缓存来自未来时仍按新鲜处理的容差（秒）：文件由快一点的时钟写入 /
# 本机时钟被回拨时，只有这么多的负年龄还算新鲜；更远的未来视为过期，
# 重新抓取（抓取失败时仍按层级 3 充当 stale 回退）
CLOCK_SKEW_TOLERANCE_SECONDS = 60.0

# 缓存文件名（恒在 <repo_root>/.glm-conductor/ 下——与账本同目录，
# 不新增顶层散落文件）
CACHE_FILE_NAME = "quota-cache.json"

# provider 探测顺序：zai 在前 bigmodel 在后，任一成功即用（provider
# 类与凭证形态的对应关系以此为准）
_PROVIDER_ORDER = (("zai", ZaiQuotaProvider), ("bigmodel", BigModelQuotaProvider))

# 凭据来源 → 允许接收这把凭据的 provider 探测名。ZCode 的
# builtin:bigmodel-coding-plan 提供方配置里的密钥只发给 bigmodel；
# 未收录的来源（env / None）不过滤，按 _PROVIDER_ORDER 逐个探测
PROVIDER_NAMES_BY_CREDENTIAL_SOURCE = {"zcode-provider": ("bigmodel",)}

# 应答家族词汇：缓存文件 provider 键 / provider 探测名只认这两值，
# 其余一律按未知家族（family=None）处理
_KNOWN_FAMILIES = ("zai", "bigmodel")


# —— 测试注入点：模块级 provider 工厂 ——

def _build_providers(api_key):
    """按探测顺序构造 [(name, provider)]（测试 monkeypatch 本函数）。

    provider 超时 / 响应上限等参数一律取各 provider 类的默认值。
    """
    return [(name, cls(api_key)) for name, cls in _PROVIDER_ORDER]


# —— 时间助手 ——

def _normalize_now(now):
    """归一 now 注入参数：None → 当前 UTC；datetime / ISO 串 → 时刻。

    now 仅供调用方注入参考时刻使用；非法输入 → ValueError（英文）。
    本函数只在 resolve_window 的降级包裹内被调用，异常绝不外泄。
    """
    if now is None:
        return datetime.now(timezone.utc)
    if isinstance(now, datetime):
        if now.tzinfo is None:
            return now.replace(tzinfo=timezone.utc)
        return now
    moment = _parse_iso_utc(now)
    if moment is None:
        raise ValueError(
            "quota resolver: now must be a datetime or ISO8601 string,"
            " got %r" % (now,))
    return moment


def _format_iso_ms_z(moment):
    """aware datetime → UTC ISO8601 毫秒精度 Z 形式字符串
    （"2026-08-31T05:00:00.123Z"），作为缓存 fetched_at 的落盘形式。"""
    moment = moment.astimezone(timezone.utc)
    return "%s.%03dZ" % (moment.strftime("%Y-%m-%dT%H:%M:%S"),
                         moment.microsecond // 1000)


# —— provider 身份指纹（缓存绑定凭证身份；指纹派生单一真相源） ——

def _provider_identity_hash(api_key):
    """凭证 → provider 身份指纹（16-hex，非秘密，可落盘 / 落日志）。

    派生口径：sha256("credential:<key>" / 无凭证占位 "none:") 前缀
    截断 16 位十六进制——哈希不可逆，绝不含凭证材料本体。缓存指纹
    与本函数产出的一致性由 tests/test_quota_window.py 的身份绑定
    测试防守（断言缓存指纹 == resolver._provider_identity_hash 对
    同一凭证的产出）。
    """
    material = "%s:%s" % ("none" if api_key is None else "credential",
                          api_key or "")
    return hashlib.sha256(material.encode("utf-8")).hexdigest()[:16]


# —— 缓存原语（损坏 / 非法一律视为无缓存，绝不因坏缓存炸调用方） ——

def _cache_path(repo_root) -> str:
    """<repo_root>/.glm-conductor/quota-cache.json 的路径。"""
    return os.path.join(str(repo_root), ".glm-conductor", CACHE_FILE_NAME)


def _load_cache(path):
    """读缓存文件 → dict 或 None。

    文件不存在 / OSError / JSON 损坏 / 非 dict / status 不在
    QUOTA_STATUSES / fetched_at 不可解析 → 一律 None（视为无缓存，
    层级判定按「无缓存」继续）；本函数绝不抛错。
    """
    try:
        with open(path, "r", encoding="utf-8") as handle:
            data = json.load(handle)
    except (OSError, ValueError):
        # OSError：不存在 / 权限等；ValueError：JSONDecodeError /
        # UnicodeDecodeError 的共同基类
        return None
    if not isinstance(data, dict):
        return None
    if data.get("status") not in QUOTA_STATUSES:
        return None
    if _parse_iso_utc(data.get("fetched_at")) is None:
        return None
    return data


def _save_cache(path, payload) -> None:
    """原子写缓存文件（委托 runtime.durable_io.atomic_write_json：
    唯一同目录临时名 + os.replace，UTF-8、缩进 2、sort_keys、固定
    换行；多进程写者经唯一临时名不相撞；PermissionError 等瞬态按原
    语默认有界重试，耗尽后原样上抛——由调用方统一兜底降级，异常不
    外泄给 resolve_window 的调用方）。"""
    durable_io.atomic_write_json(path, payload)


# —— 主入口：四级层级解析 ——

def _resolve_window(repo_root, now):
    """四级层级核心，返回内部四键 {"status", "source", "family",
    "snapshot"}。

    snapshot 仅供本包内部推导 remaining_percent / reset_at 使用，
    绝不透出给 resolve_window 的返回值。family 取 provider 探测名
    （层级 2）或缓存 provider 键（层级 1 / 3，未知值 → None）；
    层级 4 无数据 → None。

    层级 2 的探测名单按凭证来源过滤：source == "zcode-provider" 的
    凭据只发给 PROVIDER_NAMES_BY_CREDENTIAL_SOURCE["zcode-provider"]
    （即 bigmodel）；env / None 等未收录来源不过滤，保持 zai →
    bigmodel 的探测顺序。
    """
    moment = _normalize_now(now)
    evaluated_at = _format_iso_ms_z(moment)
    path = _cache_path(repo_root)
    cache = _load_cache(path)
    cached_status = cache.get("status") if cache else None
    cached_at = _parse_iso_utc(cache.get("fetched_at")) if cache else None

    # —— 凭证与身份指纹（缓存绑定） ——
    # 全流程唯一一次 resolve_credential：解析结果同时喂身份指纹（缓
    # 存归属判定）与层级 2 的 provider 构造，绝不二次解析凭证。解析
    # 上移到层级判定之前：fresh / stale 两层的缓存复用都须先验「缓
    # 存属于当前身份」（指纹只记哈希，绝不落凭证材料）；
    # resolve_credential 是纯本地读取（env / 配置文件，零网络），不
    # 影响层级 1「绝不发网络」的承诺。解析异常不外泄：按无凭证继续。
    try:
        _credential_source, api_key = resolve_credential()
    except Exception:
        _credential_source, api_key = None, None
    identity_hash = _provider_identity_hash(api_key)
    cache_identity = cache.get("provider_identity_hash") if cache else None
    same_identity = cache_identity == identity_hash

    # —— 层级 1：fresh cache（缓存命中即返回，绝不发网络） ——
    # fresh 复用附加身份一致（缓存指纹 == 当前指纹）——异身份 /
    # 无指纹缓存一律不视为本身份的新鲜快照。
    if cache is not None and same_identity:
        age_seconds = (moment - cached_at).total_seconds()
        if (-CLOCK_SKEW_TOLERANCE_SECONDS <= age_seconds
                <= CACHE_TTL_FRESH_SECONDS):
            return {
                "status": cached_status,
                "source": "cache_fresh",
                "family": _cache_family(cache),
                "snapshot": cache.get("snapshot"),
            }

    # —— 层级 2：provider fetch（一轮探测，任何异常降级不外泄） ——
    cause = "unknown"
    snapshot = None
    family = None
    try:
        if not isinstance(api_key, str) or api_key == "":
            cause = "no-credential"  # 无凭证：不构造 provider，直接降级
        else:
            # 凭据来源过滤探测名单：zcode-provider 来源只发 bigmodel；
            # 未收录来源（env / None）→ allowed=None，不过滤
            allowed = (PROVIDER_NAMES_BY_CREDENTIAL_SOURCE.get(
                _credential_source)
                if isinstance(_credential_source, str) else None)
            provider_name = None
            snapshot = None
            for name, provider in _build_providers(api_key):
                if allowed is not None and name not in allowed:
                    continue  # 来源不允许此 provider：跳过，绝不换用
                try:
                    # force=True：本模块每次新建 provider 实例，实例
                    # 缓存本就不可能命中
                    snapshot = provider.fetch(force=True)
                    provider_name = name
                    break
                except QuotaProviderError as exc:
                    cause = exc.kind  # 只取 kind 分类，不透传消息
                except Exception as exc:
                    # 契约外异常只取类型名（绝不透传异常文本，文本可能
                    # 携带 URL / 响应体）
                    cause = type(exc).__name__
            if provider_name is not None:
                cause = None  # 抓取已成功：此后的异常 (写盘失败等) 另立原因
                family = provider_name
                status = evaluate(snapshot)["status"]
                _save_cache(path, {
                    "provider": provider_name,
                    "fetched_at": evaluated_at,
                    "snapshot": snapshot,
                    "status": status,
                    # 缓存绑定：非秘密 16-hex 身份指纹（复用须与本身份一致）
                    "provider_identity_hash": identity_hash,
                })
                return {
                    "status": status,
                    "source": "provider",
                    "family": family,
                    "snapshot": snapshot,
                }
    except Exception as exc:  # OSError / 超时 / 写盘失败等一律降级
        if cause is None or cause == "unknown":
            cause = type(exc).__name__

    # —— 层级 3 / 4：stale cache → UNKNOWN（fail-open，绝不虚构） ——
    # stale 回退同样要求身份一致——异身份 / 无指纹缓存绝不充当本身份
    # 的权威陈旧快照（fetch 失败直落 UNKNOWN，层级 4 fail-open）。
    if cache is not None and same_identity:
        return {
            "status": cached_status,
            "source": "cache_stale",
            "family": _cache_family(cache),
            "snapshot": cache.get("snapshot"),
        }
    return {
        "status": "UNKNOWN",
        "source": "none",
        "family": None,
        "snapshot": None,
    }


def _cache_family(cache):
    """缓存文件的 provider 键 → 家族名；未知 / 缺失 → None。"""
    provider = cache.get("provider") if isinstance(cache, dict) else None
    if provider in _KNOWN_FAMILIES:
        return provider
    return None


def resolve_window(repo_root, *, now=None) -> dict:
    """观测当前额度窗口——恒返回恰五键 dict，绝不抛异常。

    参数：
      - repo_root：仓库 / 账本根（缓存恒读写
        <repo_root>/.glm-conductor/quota-cache.json）；
      - now：参考时刻注入（None → 当前 UTC；datetime / ISO 串），
        供测试注入；同时决定缓存 fetched_at 口径与 reset_at 的
        「未来」判定。

    返回（键冻结，恰五键；绝不含凭证材料）：
      {"status": <QUOTA_STATUSES 四态之一或 None>,
       "remaining_percent": <five_hour 窗余量百分比或 None>,
       "reset_at": <最早未来 reset 的原始观测串或 None>,
       "source": <QUOTA_SOURCES 四值之一或 None>,
       "family": <"zai" / "bigmodel" 或 None>}
    实现：四级层级见模块 docstring；remaining_percent 取 snapshot
    中 kind == "five_hour" 的首个窗口的 remaining_percent（没有则
    None）；reset_at 取 parser.earliest_future_reset_at(
    parser.evaluate(snapshot), now=now)。任何环节失败（含 now 非法）
    → {"status": "UNKNOWN", 其余四键 None}——观测面 fail-open，
    绝不抛给调用方。
    """
    try:
        core = _resolve_window(repo_root, now)
        status = core["status"]
        source = core["source"]
        family = core["family"]
        snapshot = core["snapshot"]
        remaining_percent = None
        reset_at = None
        if isinstance(snapshot, dict):
            windows = snapshot.get("windows")
            if isinstance(windows, list):
                for window in windows:
                    if (isinstance(window, dict)
                            and window.get("kind") == "five_hour"):
                        remaining_percent = window.get("remaining_percent")
                        break
            reset_at = parser.earliest_future_reset_at(
                parser.evaluate(snapshot), now=now)
        return {
            "status": status,
            "remaining_percent": remaining_percent,
            "reset_at": reset_at,
            "source": source,
            "family": family,
        }
    except Exception:
        # 观测面绝不抛异常：任何环节失败 → UNKNOWN / None 降级
        return {
            "status": "UNKNOWN",
            "remaining_percent": None,
            "reset_at": None,
            "source": None,
            "family": None,
        }


def cached_reset_at(repo_root, *, now=None) -> "str | None":
    """只读缓存文件的下一个额度重置时刻 → 原始观测串或 None。

    给必须保持离线的调用方（Stop 钩子只有五秒预算、绝不许发网络）用的
    reset_at 提示面：只经 _cache_path / _load_cache 读
    <repo_root>/.glm-conductor/quota-cache.json 一个文件——缓存有效且
    snapshot 是 dict 时按 resolve_window 同一推导给
    parser.earliest_future_reset_at(parser.evaluate(snapshot), now=now)；
    无缓存 / 缓存损坏 / snapshot 非 dict / 任何异常 → None。绝不解析凭
    证、绝不构造 provider、绝不发网络、绝不写盘。now 原样透传（None /
    datetime / ISO 串，与 resolve_window 的接受口径一致）。需要把观测
    面交给模型（status / remaining）的调用方仍用在线的 resolve_window。
    """
    try:
        cache = _load_cache(_cache_path(repo_root))
        if cache is None or not isinstance(cache.get("snapshot"), dict):
            return None
        return parser.earliest_future_reset_at(
            parser.evaluate(cache["snapshot"]), now=now)
    except Exception:
        return None
