"""共享游戏评论服务端客户端。

服务端由 Web 系统提供，接口约定（Web 1.7.0）：

- ``GET    {base}/api/community/game/{game_id}?device_id=...&sort=latest|hot``
- ``POST   {base}/api/community/game/{game_id}/reaction``  JSON ``{"device_id", "reaction"}``
- ``POST   {base}/api/community/game/{game_id}/comments``  JSON ``{"device_id", "author", "text"}``
- ``DELETE {base}/api/community/comments/{comment_id}``    JSON ``{"device_id"}``
- ``POST   {base}/api/community/comments/{comment_id}/like``   JSON ``{"device_id"}``
- ``POST   {base}/api/community/comments/{comment_id}/report`` JSON ``{"device_id", "reason"}``

``base`` 由目录 CSV 地址（设置项 ``catalog_url`` 或
``config.DEFAULT_CATALOG_CSV_URL``）取 ``scheme://netloc`` 推导。

所有函数都是“尽力而为”：网络错误、超时、404、非法 JSON/响应统一返回
``None``，由 ``TianyiService`` 回退到本机评论存储，不向调用方抛异常。
唯一例外是写操作被服务端 403 封禁：此时抛 ``CommunityBannedError``，
让上层停止离线重试并提示用户；其他 4xx/5xx 仍返回 ``None``。
"""

from __future__ import annotations

import asyncio
from typing import Any, Dict, Optional
from urllib.parse import quote, urlparse

import aiohttp

import config
from tianyi_client import build_tls_context

REQUEST_TIMEOUT_SECONDS = 12.0
VALID_REACTIONS = frozenset({"like", "dislike", "none"})
VALID_SORTS = frozenset({"latest", "hot"})
DEFAULT_SORT = "latest"
BANNED_MESSAGE = "该设备已被限制发言"


class CommunityApiError(Exception):
    """共享社区接口错误。

    ``status`` 为 HTTP 状态码；网络不可用/非法响应等无状态错误为 0。
    """

    def __init__(self, message: str, status: int = 0):
        text = str(message or "").strip() or "共享社区请求失败"
        super().__init__(text)
        self.message = text
        self.status = int(status or 0)


class CommunityBannedError(CommunityApiError):
    """写操作被服务端 403 拒绝（设备已封禁/限制发言）。"""

    def __init__(self, message: str = BANNED_MESSAGE, status: int = 403):
        super().__init__(message or BANNED_MESSAGE, status or 403)


def normalize_sort(value: Any) -> str:
    """把前端/服务端的排序参数归一化为 latest|hot。"""
    key = str(value or "").strip().lower()
    return key if key in VALID_SORTS else DEFAULT_SORT


def _base_from_url(value: str) -> str:
    """取 URL 的 scheme://netloc；非法地址返回空串。"""
    try:
        parsed = urlparse(str(value or "").strip())
    except Exception:
        return ""
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        return ""
    return f"{parsed.scheme}://{parsed.netloc}"


def resolve_api_base(catalog_url: str = "") -> str:
    """优先用设置里的目录地址，其次内置默认目录地址。"""
    base = _base_from_url(catalog_url)
    if base:
        return base
    return _base_from_url(str(getattr(config, "DEFAULT_CATALOG_CSV_URL", "") or ""))


def _api_base(base_url: str = "") -> str:
    return _base_from_url(base_url) or resolve_api_base("")


def _game_endpoint(base: str, game_id: str) -> str:
    encoded = quote(str(game_id or "").strip(), safe="")
    return f"{base.rstrip('/')}/api/community/game/{encoded}"


async def _request_json(
    method: str,
    url: str,
    *,
    params: Optional[Dict[str, str]] = None,
    body: Optional[Dict[str, Any]] = None,
    timeout: float = REQUEST_TIMEOUT_SECONDS,
) -> Optional[Dict[str, Any]]:
    """发出请求并返回校验过的 JSON dict。

    403 表示写操作被服务端封禁，抛 ``CommunityBannedError``；
    其他网络/HTTP/JSON 失败返回 ``None``，由上层回退本机。
    """
    if not url:
        return None
    try:
        timeout_obj = aiohttp.ClientTimeout(total=max(1.0, float(timeout)))
        connector = aiohttp.TCPConnector(ssl=build_tls_context())
        async with aiohttp.ClientSession(timeout=timeout_obj, connector=connector) as session:
            async with session.request(method, url, params=params, json=body) as response:
                status = int(getattr(response, "status", 0) or 0)
                if status == 403:
                    message = BANNED_MESSAGE
                    try:
                        error_payload = await response.json(content_type=None)
                    except asyncio.CancelledError:
                        raise
                    except Exception:
                        error_payload = None
                    if isinstance(error_payload, dict):
                        text = str(error_payload.get("message") or "").strip()
                        if text:
                            message = text
                    raise CommunityBannedError(message)
                if status < 200 or status >= 300:
                    return None
                payload = await response.json(content_type=None)
    except asyncio.CancelledError:
        raise
    except CommunityBannedError:
        raise
    except Exception:
        return None
    if not isinstance(payload, dict) or payload.get("ok") is not True:
        return None
    return payload


async def fetch_game_community(
    game_id: str,
    device_id: str,
    *,
    base_url: str = "",
    sort: str = DEFAULT_SORT,
    timeout: float = REQUEST_TIMEOUT_SECONDS,
) -> Optional[Dict[str, Any]]:
    """读取共享评论/反应；失败返回 None。sort=latest|hot。"""
    target = str(game_id or "").strip()
    device = str(device_id or "").strip()
    base = _api_base(base_url)
    if not target or not device or not base:
        return None
    return await _request_json(
        "GET",
        _game_endpoint(base, target),
        params={"device_id": device, "sort": normalize_sort(sort)},
        timeout=timeout,
    )


async def react_game_community(
    game_id: str,
    device_id: str,
    reaction: str,
    *,
    base_url: str = "",
    timeout: float = REQUEST_TIMEOUT_SECONDS,
) -> Optional[Dict[str, Any]]:
    """点赞/点踩/取消；失败返回 None。"""
    target = str(game_id or "").strip()
    device = str(device_id or "").strip()
    target_reaction = str(reaction or "").strip().lower()
    base = _api_base(base_url)
    if not target or not device or not base or target_reaction not in VALID_REACTIONS:
        return None
    return await _request_json(
        "POST",
        f"{_game_endpoint(base, target)}/reaction",
        body={"device_id": device, "reaction": target_reaction},
        timeout=timeout,
    )


async def add_game_comment(
    game_id: str,
    device_id: str,
    author: str,
    text: str,
    *,
    base_url: str = "",
    timeout: float = REQUEST_TIMEOUT_SECONDS,
) -> Optional[Dict[str, Any]]:
    """新增共享评论；失败返回 None。"""
    target = str(game_id or "").strip()
    device = str(device_id or "").strip()
    clean_text = str(text or "").strip()
    base = _api_base(base_url)
    if not target or not device or not base or not clean_text:
        return None
    return await _request_json(
        "POST",
        f"{_game_endpoint(base, target)}/comments",
        body={
            "device_id": device,
            "author": str(author or "我").strip() or "我",
            "text": clean_text,
        },
        timeout=timeout,
    )


async def delete_game_comment(
    comment_id: str,
    device_id: str,
    *,
    base_url: str = "",
    timeout: float = REQUEST_TIMEOUT_SECONDS,
) -> Optional[Dict[str, Any]]:
    """删除共享评论；失败返回 None。"""
    target = str(comment_id or "").strip()
    device = str(device_id or "").strip()
    base = _api_base(base_url)
    if not target or not device or not base:
        return None
    encoded = quote(target, safe="")
    return await _request_json(
        "DELETE",
        f"{base.rstrip('/')}/api/community/comments/{encoded}",
        body={"device_id": device},
        timeout=timeout,
    )


async def like_game_comment(
    comment_id: str,
    device_id: str,
    base_url: str = "",
    *,
    timeout: float = REQUEST_TIMEOUT_SECONDS,
) -> Optional[Dict[str, Any]]:
    """点赞/取消点赞共享评论；失败返回 None，403 抛 CommunityBannedError。"""
    target = str(comment_id or "").strip()
    device = str(device_id or "").strip()
    base = _api_base(base_url)
    if not target or not device or not base:
        return None
    encoded = quote(target, safe="")
    return await _request_json(
        "POST",
        f"{base.rstrip('/')}/api/community/comments/{encoded}/like",
        body={"device_id": device},
        timeout=timeout,
    )


async def report_game_comment(
    comment_id: str,
    device_id: str,
    reason: str,
    base_url: str = "",
    *,
    timeout: float = REQUEST_TIMEOUT_SECONDS,
) -> Optional[Dict[str, Any]]:
    """举报共享评论；失败返回 None，403 抛 CommunityBannedError。"""
    target = str(comment_id or "").strip()
    device = str(device_id or "").strip()
    clean_reason = " ".join(str(reason or "").split())[:200] or "用户举报"
    base = _api_base(base_url)
    if not target or not device or not base:
        return None
    encoded = quote(target, safe="")
    return await _request_json(
        "POST",
        f"{base.rstrip('/')}/api/community/comments/{encoded}/report",
        body={"device_id": device, "reason": clean_reason},
        timeout=timeout,
    )
