"""目录链接健康公共查询客户端（Web ``/api/catalog/link-health``）。

Web 侧提供只读、无鉴权的公共端点（与共享社区接口同源，由目录 CSV 地址推导
API base）：

    GET {api_base}/api/catalog/link-health?game_id=<id>
    → 200 {"ok": true, "game_id": "123",
           "items": [{"server": "t", "status": "ok",
                      "checked_at": "2026-12-17T10:00:00Z",
                      "imported_at": 1797000000}],
           "fetched_at": 1797000000}

本模块只负责“读取 + 校验 + 缓存”：

- 短超时（默认 8 秒）请求，复用插件统一 TLS 上下文；
- 严格校验响应：只保留 ``server/status/checked_at/imported_at`` 四个字段，
  不透传 ``error`` / ``url`` 等服务端额外字段；status 必须在白名单内；
- 内存 TTL 缓存：成功 5 分钟、失败 45 秒；LRU 上限 200 条；
- 网络/404/超时/坏 JSON/字段不合法一律降级成 ``available: false`` 的结构化
  结果，不向调用方抛异常（``asyncio.CancelledError`` 仍向上传播）。

本层不读写目录、不触发下载/安装，也不依赖 UI/Decky 运行时。
"""

from __future__ import annotations

import asyncio
import math
import re
import time
from collections import OrderedDict
from datetime import datetime, timezone
from typing import Any, Callable, Dict, List, Optional, Tuple

import aiohttp

from tianyi_client import build_tls_context

LINK_HEALTH_PATH = "/api/catalog/link-health"
REQUEST_TIMEOUT_SECONDS = 8.0
CACHE_TTL_SECONDS = 300.0
FAILURE_CACHE_TTL_SECONDS = 45.0
CACHE_MAX_ENTRIES = 200

MAX_GAME_ID_LENGTH = 200
MAX_HEALTH_ITEMS = 24
MAX_CHECKED_AT_LENGTH = 64
MAX_MESSAGE_LENGTH = 200
MAX_EPOCH_SECONDS = 4102444800  # 2100-01-01T00:00:00Z，防止异常大数进入 UI

# 与 Web 公共契约及前端 GameDetailModal 状态映射保持一致。unknown/unsupported
# 也属于“非健康、可能失效”的状态；missing_pwd（链接可打开但目录缺少提取码，
# Web 1.85.2 起 checker 会输出）同样是合法状态，不能丢弃（具体颜色/文案由前端按严重度处理）。
HEALTH_STATUSES = frozenset(
    {
        "ok",
        "alive_pwd_unverified",
        "empty",
        "error",
        "pwd_invalid",
        "missing_pwd",
        "dead",
        "blocked",
        "unknown",
        "unsupported",
    }
)
HEALTH_SERVERS = ("t", "b", "q", "x")
_SERVER_ALIASES = {
    "t": "t",
    "tianyi": "t",
    "189": "t",
    "cloud189": "t",
    "cloud.189.cn": "t",
    "b": "b",
    "baidu": "b",
    "pan": "b",
    "pan.baidu.com": "b",
    "q": "q",
    "quark": "q",
    "quark.cn": "q",
    "pan.quark.cn": "q",
    "x": "x",
    "xunlei": "x",
    "xunlei.com": "x",
    "pan.xunlei.com": "x",
}

_CONTROL_RE = re.compile(r"[\x00-\x1f\x7f]")
_SERVER_RE = re.compile(r"^[a-z0-9_-]{1,16}$")
_RETRY_AFTER_RE = re.compile(r"^\d{1,5}$")

_MSG_INVALID_GAME_ID = "游戏 ID 无效"
_MSG_NO_BASE = "未配置目录地址，无法查询链接健康"
_MSG_TIMEOUT = "链接健康查询超时"
_MSG_BAD_JSON = "链接健康响应解析失败"
_MSG_BAD_SHAPE = "链接健康响应格式无效"
_MSG_NETWORK = "链接健康服务暂时不可用"
_MSG_RATE_LIMITED = "链接健康查询被限流，请稍后再试"


def now_epoch() -> int:
    """当前 Unix 秒（整数）。"""
    return int(time.time())


def normalize_game_id(value: Any) -> str:
    """规范化并校验 game_id：空、控制字符或超过 200 字符返回空串。

    Web 单游戏端点：空/控制字符/>200 字符视为非法（400）。这里保持一致，
    使非法 id 在发请求前就退回可读错误，不浪费网络请求。
    """
    if value is None or isinstance(value, bool):
        return ""
    text = str(value).strip()
    if not text or len(text) > MAX_GAME_ID_LENGTH:
        return ""
    if _CONTROL_RE.search(text):
        return ""
    return text


def normalize_server(value: Any) -> str:
    """把服务端 server 字段（t/b/q/x 或全称别名）归一化为短码；非法返回空串。"""
    if value is None or isinstance(value, bool):
        return ""
    text = str(value).strip().lower()
    if not text:
        return ""
    text = _SERVER_ALIASES.get(text, text)
    if not _SERVER_RE.match(text):
        return ""
    return text


def normalize_status(value: Any) -> str:
    """状态白名单归一化；未知状态返回空串（由调用方丢弃该条）。"""
    if value is None or isinstance(value, bool):
        return ""
    text = str(value).strip().lower()
    return text if text in HEALTH_STATUSES else ""


def normalize_checked_at(value: Any) -> Optional[str]:
    """校验 checked_at：接受 ISO 时间字符串（或 epoch 秒）或 null；非法返回 None。"""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        stamp = _epoch_seconds(value)
        if stamp <= 0:
            return None
        return datetime.fromtimestamp(stamp, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    text = str(value).strip()
    if not text or len(text) > MAX_CHECKED_AT_LENGTH or _CONTROL_RE.search(text):
        return None
    probe = text[:-1] + "+00:00" if text.endswith(("Z", "z")) else text
    try:
        datetime.fromisoformat(probe)
    except (TypeError, ValueError, OverflowError):
        return None
    return text


def _epoch_seconds(value: Any, default: int = 0) -> int:
    """把 epoch 秒（数字/数字字符串）归一化为非负整数；非法返回 default。"""
    if isinstance(value, bool) or value is None:
        return default
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        return default
    if not math.isfinite(number) or number <= 0:
        return default
    return max(0, min(MAX_EPOCH_SECONDS, int(number)))


def normalize_imported_at(value: Any) -> int:
    """imported_at 为 epoch 秒；非法按 0 处理。"""
    return _epoch_seconds(value, 0)


def normalize_health_item(raw: Any) -> Optional[Dict[str, Any]]:
    """校验单条健康记录，只保留契约允许的 4 个字段。

    返回 ``{server, status, checked_at, imported_at}``；非法记录返回 None。
    不透传服务端可能附带的 error/url/pwd 等字段。
    """
    if not isinstance(raw, dict):
        return None
    server = normalize_server(raw.get("server"))
    status = normalize_status(raw.get("status"))
    if not server or not status:
        return None
    return {
        "server": server,
        "status": status,
        "checked_at": normalize_checked_at(raw.get("checked_at")),
        "imported_at": normalize_imported_at(raw.get("imported_at")),
    }


def normalize_health_items(raw_items: Any) -> List[Dict[str, Any]]:
    """校验 items 列表：最多取前 MAX_HEALTH_ITEMS 条，按 server 去重，丢弃非法项。"""
    if not isinstance(raw_items, (list, tuple)):
        return []
    items: List[Dict[str, Any]] = []
    seen: set[str] = set()
    for raw in list(raw_items)[:MAX_HEALTH_ITEMS]:
        item = normalize_health_item(raw)
        if not item:
            continue
        if item["server"] in seen:
            continue
        seen.add(item["server"])
        items.append(item)
    return items


def _clean_message(value: Any) -> str:
    """服务端 message 只做有限净化/截断（前端不展示它，仅用于日志与可读错误）。"""
    if value is None:
        return ""
    text = _CONTROL_RE.sub(" ", str(value)).strip()
    return text[:MAX_MESSAGE_LENGTH]


def normalize_health_payload(
    payload: Any,
    game_id: str,
    *,
    now: Optional[int] = None,
) -> Dict[str, Any]:
    """校验单游戏响应体。

    成功返回 ``{"ok": True, "items": [...], "fetched_at": int}``；
    失败返回 ``{"ok": False, "message": str}``。
    """
    fallback_now = now_epoch() if now is None else int(now)
    if not isinstance(payload, dict):
        return {"ok": False, "message": _MSG_BAD_SHAPE}
    if payload.get("ok") is not True:
        return {"ok": False, "message": _clean_message(payload.get("message")) or _MSG_BAD_SHAPE}
    expected = normalize_game_id(game_id)
    got = normalize_game_id(payload.get("game_id"))
    if expected and got != expected:
        return {"ok": False, "message": "链接健康响应与请求不匹配"}
    raw_items = payload.get("items")
    if not isinstance(raw_items, list):
        return {"ok": False, "message": _MSG_BAD_SHAPE}
    fetched_at = _epoch_seconds(payload.get("fetched_at"), fallback_now)
    return {
        "ok": True,
        "items": normalize_health_items(raw_items),
        "fetched_at": fetched_at,
    }


def _parse_retry_after(value: Any) -> int:
    """解析 Retry-After 秒数；非纯数字/越界返回 0。"""
    text = str(value or "").strip()
    if not _RETRY_AFTER_RE.match(text):
        return 0
    return max(0, min(300, int(text)))


def _http_failure_message(status: int) -> str:
    if status == 404:
        return "链接健康服务暂不支持该接口（HTTP 404）"
    if status == 429:
        return _MSG_RATE_LIMITED
    return f"链接健康服务返回 HTTP {int(status)}"


async def fetch_game_link_health(
    game_id: str,
    *,
    base_url: str,
    timeout: float = REQUEST_TIMEOUT_SECONDS,
) -> Dict[str, Any]:
    """请求单游戏链接健康端点并校验响应；所有失败均返回 ``ok: False``。

    成功：``{"ok": True, "items": [...], "fetched_at": int}``
    失败：``{"ok": False, "message": str[, "ttl_hint": int]}``
    """
    normalized = normalize_game_id(game_id)
    if not normalized:
        return {"ok": False, "message": _MSG_INVALID_GAME_ID}
    base = str(base_url or "").strip().rstrip("/")
    if not base:
        return {"ok": False, "message": _MSG_NO_BASE}
    url = f"{base}{LINK_HEALTH_PATH}"
    payload: Any = None
    status = 0
    try:
        client_timeout = aiohttp.ClientTimeout(total=max(0.05, float(timeout)))
        connector = aiohttp.TCPConnector(ssl=build_tls_context())
        async with aiohttp.ClientSession(timeout=client_timeout, connector=connector) as session:
            async with session.get(url, params={"game_id": normalized}) as response:
                status = int(getattr(response, "status", 0) or 0)
                if status != 200:
                    result: Dict[str, Any] = {
                        "ok": False,
                        "message": _http_failure_message(status),
                    }
                    if status == 429:
                        retry_after = _parse_retry_after(response.headers.get("Retry-After"))
                        if retry_after > 0:
                            result["ttl_hint"] = retry_after
                    return result
                try:
                    payload = await response.json(content_type=None)
                except asyncio.CancelledError:
                    raise
                except Exception:
                    return {"ok": False, "message": _MSG_BAD_JSON}
    except asyncio.CancelledError:
        raise
    except (asyncio.TimeoutError, TimeoutError):
        return {"ok": False, "message": _MSG_TIMEOUT}
    except aiohttp.ClientError:
        return {"ok": False, "message": _MSG_NETWORK}
    except Exception:
        return {"ok": False, "message": _MSG_NETWORK}
    return normalize_health_payload(payload, normalized)


def _result_items(items: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """缓存返回时复制条目，避免调用方改动内存缓存。"""
    return [dict(item) for item in items]


class CatalogLinkHealthClient:
    """带 TTL + LRU 缓存的链接健康查询客户端。

    - 成功结果缓存 5 分钟；失败结果缓存 45 秒（429 可按 Retry-After 延长）；
    - 缓存 key 为 ``(api_base, game_id)``，切换目录地址后不会串用旧缓存；
    - ``clock`` 可注入（测试用），默认 ``time.time``。
    """

    def __init__(
        self,
        *,
        timeout: float = REQUEST_TIMEOUT_SECONDS,
        cache_ttl: float = CACHE_TTL_SECONDS,
        failure_ttl: float = FAILURE_CACHE_TTL_SECONDS,
        max_entries: int = CACHE_MAX_ENTRIES,
        clock: Optional[Callable[[], float]] = None,
    ) -> None:
        self._timeout = max(0.05, float(timeout))
        self._cache_ttl = max(1.0, float(cache_ttl))
        self._failure_ttl = max(1.0, float(failure_ttl))
        self._max_entries = max(1, int(max_entries))
        self._clock: Callable[[], float] = clock or time.time
        self._cache: "OrderedDict[Tuple[str, str], Tuple[float, Dict[str, Any]]]" = OrderedDict()

    @property
    def cache_size(self) -> int:
        return len(self._cache)

    def clear_cache(self) -> None:
        self._cache.clear()

    def _cache_get(self, key: Tuple[str, str]) -> Optional[Dict[str, Any]]:
        entry = self._cache.get(key)
        if entry is None:
            return None
        expires_at, result = entry
        if expires_at <= float(self._clock()):
            self._cache.pop(key, None)
            return None
        self._cache.move_to_end(key)
        if result.get("available"):
            return {
                "game_id": result.get("game_id", key[1]),
                "items": _result_items(result.get("items") or []),
                "available": True,
                "fetched_at": int(result.get("fetched_at") or 0),
                "cached": True,
            }
        # 失败缓存也返回契约声明的失败形状（不带 cached 字段）。
        return {
            "game_id": result.get("game_id", key[1]),
            "items": [],
            "available": False,
            "fetched_at": int(result.get("fetched_at") or 0),
            "message": str(result.get("message") or ""),
        }

    def _cache_put(self, key: Tuple[str, str], result: Dict[str, Any], ttl: float) -> None:
        expires_at = float(self._clock()) + max(1.0, float(ttl))
        self._cache[key] = (expires_at, result)
        self._cache.move_to_end(key)
        while len(self._cache) > self._max_entries:
            self._cache.popitem(last=False)

    async def get_game_link_health(
        self,
        game_id: str,
        *,
        base_url: str = "",
        fresh: bool = False,
    ) -> Dict[str, Any]:
        """查询单个游戏的链接健康。

        成功：``{game_id, items, available: True, fetched_at, cached: bool}``
        失败：``{game_id, items: [], available: False, fetched_at, message}``
        """
        normalized = normalize_game_id(game_id)
        if not normalized:
            return {
                "game_id": str(game_id or "").strip()[:MAX_GAME_ID_LENGTH],
                "items": [],
                "available": False,
                "fetched_at": now_epoch(),
                "message": _MSG_INVALID_GAME_ID,
            }
        base = str(base_url or "").strip().rstrip("/")
        key = (base, normalized)
        if not fresh:
            hit = self._cache_get(key)
            if hit is not None:
                return hit

        outcome = await self._request_health(normalized, base)
        fetched_at = int(outcome.get("fetched_at") or now_epoch())
        if outcome.get("ok") is True:
            result: Dict[str, Any] = {
                "game_id": normalized,
                "items": _result_items(outcome.get("items") or []),
                "available": True,
                "fetched_at": fetched_at,
                "cached": False,
            }
            self._cache_put(key, result, self._cache_ttl)
            return _result_items_result(result)
        result = {
            "game_id": normalized,
            "items": [],
            "available": False,
            "fetched_at": fetched_at,
            "message": str(outcome.get("message") or _MSG_NETWORK),
        }
        ttl = self._failure_ttl
        hint = outcome.get("ttl_hint")
        try:
            if hint:
                ttl = max(ttl, min(120.0, float(hint)))
        except (TypeError, ValueError):
            pass
        self._cache_put(key, result, ttl)
        return dict(result)

    async def _request_health(self, game_id: str, base: str) -> Dict[str, Any]:
        if not base:
            return {"ok": False, "message": _MSG_NO_BASE, "fetched_at": now_epoch()}
        try:
            outcome = await fetch_game_link_health(game_id, base_url=base, timeout=self._timeout)
        except asyncio.CancelledError:
            raise
        except Exception:
            return {"ok": False, "message": _MSG_NETWORK, "fetched_at": now_epoch()}
        if not isinstance(outcome, dict):
            return {"ok": False, "message": _MSG_BAD_SHAPE, "fetched_at": now_epoch()}
        result = dict(outcome)
        result.setdefault("fetched_at", now_epoch())
        return result


def _result_items_result(result: Dict[str, Any]) -> Dict[str, Any]:
    """返回结果的浅拷贝（items 已复制）。"""
    copied = dict(result)
    copied["items"] = _result_items(result.get("items") or [])
    return copied


_default_client: Optional[CatalogLinkHealthClient] = None


def get_default_client() -> CatalogLinkHealthClient:
    """进程内共享客户端（缓存跨详情打开复用）。"""
    global _default_client
    if _default_client is None:
        _default_client = CatalogLinkHealthClient()
    return _default_client


def reset_default_client() -> None:
    """清空默认客户端及其缓存（测试/目录切换后可用）。"""
    global _default_client
    _default_client = None
