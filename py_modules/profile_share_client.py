"""共享游戏启动配置服务端客户端（Web 1.10.0）。

服务端接口约定：

- ``POST {base}/api/profiles/share``
  JSON ``{device_id, game_id, platform, emulator, author, launch_args,
  emulator_args, env, proton_tool, notes}`` → ``{ok, id, status, message}``
- ``GET  {base}/api/profiles/game/{game_id}?platform=&limit=20``
  → ``{ok, items, total}``
- ``GET  {base}/api/profiles/{id}`` → 单条 approved profile
- ``POST {base}/api/profiles/{id}/download`` JSON ``{device_id}`` → ``{ok, downloads}``
- ``POST {base}/api/profiles/{id}/report`` JSON ``{device_id, reason}``
  → ``{ok, message, duplicate?}``
- ``POST {base}/api/profiles/{id}/rate`` JSON ``{device_id, rating}``
  → ``{ok, rating_avg, rating_count, my_rating, message?}``（rating 1-5）

``base`` 与 ``community_client`` 一致：由目录 CSV 地址
（设置项 ``catalog_url`` 或 ``config.DEFAULT_CATALOG_CSV_URL``）取
``scheme://netloc`` 推导；TLS/超时风格也与共享社区保持一致。

所有函数都是“尽力而为”：网络错误、超时、404、非法 JSON/响应统一返回
``None``，由 ``TianyiService`` 决定回退/提示，不向调用方抛异常。例外：

- 写操作被服务端 403 封禁 → 抛 ``community_client.CommunityBannedError``；
- 分享接口 400 参数校验失败 → 抛 ``ProfileShareError``（带服务端可读 message），
  便于上层把“启动参数过长/字段非法”等具体原因显示给用户。

分享/下载/举报的请求体只从白名单字段构造，本机 profile 里的
``device_id``/路径字段不会被透传；env 提交前再次剔除危险 key（服务端也过滤）。
"""

from __future__ import annotations

import asyncio
from typing import Any, Dict, Optional
from urllib.parse import quote

import aiohttp

import community_client
import game_profiles
from community_client import CommunityBannedError
from tianyi_client import build_tls_context

REQUEST_TIMEOUT_SECONDS = community_client.REQUEST_TIMEOUT_SECONDS
DEFAULT_LIST_LIMIT = 20
MAX_AUTHOR_LENGTH = 40
MAX_REPORT_REASON = 200
DEFAULT_REPORT_REASON = "用户举报"
BANNED_MESSAGE = community_client.BANNED_MESSAGE


class ProfileShareError(Exception):
    """共享启动配置接口错误（400 校验失败等）。

    ``status`` 为 HTTP 状态码；无状态错误为 0。
    """

    def __init__(self, message: str, status: int = 0):
        text = str(message or "").strip() or "共享启动配置校验失败"
        super().__init__(text)
        self.message = text
        self.status = int(status or 0)


def _resolve_base(base_url: str = "") -> str:
    """与共享社区一致的 base 解析（显式 base > 目录地址 > 内置默认地址）。"""
    return community_client._api_base(str(base_url or "").strip())


def _game_endpoint(base: str, game_id: str) -> str:
    encoded = quote(str(game_id or "").strip(), safe="")
    return f"{base.rstrip('/')}/api/profiles/game/{encoded}"


def _profile_endpoint(base: str, profile_id: str) -> str:
    encoded = quote(str(profile_id or "").strip(), safe="")
    return f"{base.rstrip('/')}/api/profiles/{encoded}"


def _clean_text(value: Any, limit: int) -> str:
    """去掉 NUL 并截断；只用于纯文本字段，不负责 shell 转义。"""
    text = str(value if value is not None else "").replace("\x00", "")
    return text[: max(0, int(limit))]


def _clean_author(value: Any) -> str:
    text = " ".join(_clean_text(value, MAX_AUTHOR_LENGTH).split())
    return text or "匿名玩家"


def _clean_reason(value: Any) -> str:
    text = " ".join(_clean_text(value, MAX_REPORT_REASON).split())
    return text or DEFAULT_REPORT_REASON


def _share_body(profile: Any, device_id: str) -> Dict[str, Any]:
    """从任意 profile 输入构造服务端分享请求体（只含白名单字段）。"""
    source = profile if isinstance(profile, dict) else {}
    game_id = str(source.get("game_id") or "").strip()
    # 复用本地存储的字段规范化（长度/非法字符/Proton 工具等）。
    shared = game_profiles.normalize_profile(source, game_id)
    return {
        "device_id": str(device_id or "").strip(),
        "game_id": shared["game_id"] or game_id,
        "platform": _clean_text(source.get("platform") or "pc", 20).strip().lower() or "pc",
        "emulator": _clean_text(source.get("emulator") or "", 60).strip(),
        "author": _clean_author(source.get("author")),
        "launch_args": shared["launch_args"],
        "emulator_args": shared["emulator_args"],
        # 服务端已过滤危险 env，客户端再过滤一次。
        "env": game_profiles.sanitize_env(shared.get("env")),
        "proton_tool": shared["proton_tool"],
        "notes": shared["notes"],
    }


async def _payload_json(response: Any) -> Optional[Any]:
    try:
        return await response.json(content_type=None)
    except asyncio.CancelledError:
        raise
    except Exception:
        return None


def _error_message(payload: Any, default: str) -> str:
    if isinstance(payload, dict):
        for key in ("message", "error", "msg"):
            text = str(payload.get(key) or "").strip()
            if text:
                return text
    return default


async def _request_json(
    method: str,
    url: str,
    *,
    params: Optional[Dict[str, str]] = None,
    body: Optional[Dict[str, Any]] = None,
    timeout: float = REQUEST_TIMEOUT_SECONDS,
    raise_validation_error: bool = False,
) -> Optional[Dict[str, Any]]:
    """发出请求并返回校验过的 JSON dict。

    - 403：写操作被服务端封禁，抛 ``CommunityBannedError``；
    - 400 且 ``raise_validation_error``：抛 ``ProfileShareError``（带可读 message）；
    - 其他网络/HTTP/JSON 失败：返回 ``None``。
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
                    payload = await _payload_json(response)
                    message = _error_message(payload, BANNED_MESSAGE)
                    raise CommunityBannedError(message)
                if status == 400 and raise_validation_error:
                    payload = await _payload_json(response)
                    raise ProfileShareError(
                        _error_message(payload, "共享启动配置校验失败"),
                        status,
                    )
                if status < 200 or status >= 300:
                    return None
                payload = await response.json(content_type=None)
    except asyncio.CancelledError:
        raise
    except (CommunityBannedError, ProfileShareError):
        raise
    except Exception:
        return None
    if not isinstance(payload, dict) or payload.get("ok") is not True:
        return None
    return payload


async def share_profile(
    profile: Dict[str, Any],
    device_id: str,
    base_url: str = "",
) -> Optional[Dict[str, Any]]:
    """提交一条共享启动配置；成功返回 ``{ok,id,status,message}``。

    400 参数校验失败抛 ``ProfileShareError``；403 抛 ``CommunityBannedError``；
    网络/非法响应返回 ``None``。
    """
    base = _resolve_base(base_url)
    device = str(device_id or "").strip()
    body = _share_body(profile, device)
    if not base or not device or not body.get("game_id"):
        return None
    return await _request_json(
        "POST",
        f"{base.rstrip('/')}/api/profiles/share",
        body=body,
        raise_validation_error=True,
    )


async def fetch_game_profiles(
    game_id: str,
    base_url: str = "",
    platform: str = "",
) -> Optional[Dict[str, Any]]:
    """读取某游戏的共享启动配置列表；失败返回 None。"""
    base = _resolve_base(base_url)
    target = str(game_id or "").strip()
    if not base or not target:
        return None
    params = {
        "platform": str(platform or "").strip().lower(),
        "limit": str(DEFAULT_LIST_LIMIT),
    }
    return await _request_json("GET", _game_endpoint(base, target), params=params)


async def fetch_shared_profile(profile_id: str, base_url: str = "") -> Optional[Dict[str, Any]]:
    """读取单条 approved 共享配置；404/失败返回 None。"""
    base = _resolve_base(base_url)
    target = str(profile_id or "").strip()
    if not base or not target:
        return None
    return await _request_json("GET", _profile_endpoint(base, target))


async def download_profile(
    profile_id: str,
    device_id: str,
    base_url: str = "",
) -> Optional[Dict[str, Any]]:
    """上报一次“应用/下载”计数；失败返回 None。"""
    base = _resolve_base(base_url)
    target = str(profile_id or "").strip()
    device = str(device_id or "").strip()
    if not base or not target or not device:
        return None
    return await _request_json(
        "POST",
        f"{_profile_endpoint(base, target)}/download",
        body={"device_id": device},
    )


async def report_profile(
    profile_id: str,
    device_id: str,
    reason: str,
    base_url: str = "",
) -> Optional[Dict[str, Any]]:
    """举报一条共享配置；失败返回 None，403 抛 CommunityBannedError。"""
    base = _resolve_base(base_url)
    target = str(profile_id or "").strip()
    device = str(device_id or "").strip()
    if not base or not target or not device:
        return None
    return await _request_json(
        "POST",
        f"{_profile_endpoint(base, target)}/report",
        body={"device_id": device, "reason": _clean_reason(reason)},
    )


def _normalize_rating(rating: Any) -> int:
    """把评分归一化为 1-5 的整数；非法值抛 ``ProfileShareError``（可读）。"""
    if isinstance(rating, bool):
        raise ProfileShareError("评分必须是 1-5 的整数", 0)
    if isinstance(rating, float):
        if not rating.is_integer():
            raise ProfileShareError("评分必须是 1-5 的整数", 0)
        score = int(rating)
    else:
        try:
            score = int(rating)
        except (TypeError, ValueError) as exc:
            raise ProfileShareError("评分必须是 1-5 的整数", 0) from exc
    if score < 1 or score > 5:
        raise ProfileShareError("评分必须是 1-5 的整数", 0)
    return score


async def rate_profile(
    profile_id: str,
    device_id: str,
    rating: int,
    base_url: str = "",
) -> Optional[Dict[str, Any]]:
    """给一条共享配置评 1-5 星。

    - 非法评分抛 ``ProfileShareError``（在发请求前本地校验）；
    - 400 参数/业务校验失败抛 ``ProfileShareError``（带服务端可读 message）；
    - 403 被封禁抛 ``CommunityBannedError``；
    - 网络/非法响应返回 ``None``，由 ``TianyiService`` 决定提示。
    """
    score = _normalize_rating(rating)
    base = _resolve_base(base_url)
    target = str(profile_id or "").strip()
    device = str(device_id or "").strip()
    if not base or not target or not device:
        return None
    return await _request_json(
        "POST",
        f"{_profile_endpoint(base, target)}/rate",
        body={"device_id": device, "rating": score},
        raise_validation_error=True,
    )
