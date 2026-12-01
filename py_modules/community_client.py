"""共享游戏评论服务端客户端。

服务端由 Web 系统提供，接口约定：

- ``GET    {base}/api/community/game/{game_id}?device_id=...``
- ``POST   {base}/api/community/game/{game_id}/reaction``  JSON ``{"device_id", "reaction"}``
- ``POST   {base}/api/community/game/{game_id}/comments``  JSON ``{"device_id", "author", "text"}``
- ``DELETE {base}/api/community/comments/{comment_id}``    JSON ``{"device_id"}``

``base`` 由目录 CSV 地址（设置项 ``catalog_url`` 或
``config.DEFAULT_CATALOG_CSV_URL``）取 ``scheme://netloc`` 推导。

所有函数都是“尽力而为”：网络错误、超时、404、非法 JSON/响应统一返回
``None``，由 ``TianyiService`` 回退到本机评论存储，不向调用方抛异常。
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
    """发出请求并返回校验过的 JSON dict；任何失败都返回 None。"""
    if not url:
        return None
    try:
        timeout_obj = aiohttp.ClientTimeout(total=max(1.0, float(timeout)))
        connector = aiohttp.TCPConnector(ssl=build_tls_context())
        async with aiohttp.ClientSession(timeout=timeout_obj, connector=connector) as session:
            async with session.request(method, url, params=params, json=body) as response:
                status = int(getattr(response, "status", 0) or 0)
                if status < 200 or status >= 300:
                    return None
                payload = await response.json(content_type=None)
    except asyncio.CancelledError:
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
    timeout: float = REQUEST_TIMEOUT_SECONDS,
) -> Optional[Dict[str, Any]]:
    """读取共享评论/反应；失败返回 None。"""
    target = str(game_id or "").strip()
    device = str(device_id or "").strip()
    base = _api_base(base_url)
    if not target or not device or not base:
        return None
    return await _request_json(
        "GET",
        _game_endpoint(base, target),
        params={"device_id": device},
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
