"""Steam 创意工坊（Steam Workshop）Web API 客户端（纯 async + aiohttp）。

用途：给 QAM「Mod」页的 Steam 工坊弹窗提供后端能力（只浏览，不覆盖安装）：

- :func:`validate_key`：用 ``IPublishedFileService/QueryFiles`` 带 appid 探测
  API Key（Steam 没有公开的 Web API Key validate 接口，能成功查询即视为有效）；
- :func:`list_files`：按 AppID + 关键词 + 页码浏览工坊条目（服务端搜索 / 分页）；
- :func:`get_details`：用 ``ISteamRemoteStorage/GetPublishedFileDetails`` 读取
  条目详情（该接口不需要 Key）；
- :func:`workshop_page_url` / :func:`steam_client_url` /
  :func:`workshop_browse_url`：只构造 ``steamcommunity.com`` 页面地址与
  ``steam://`` 客户端跳转，订阅 / 下载交给 Steam 客户端；
- 规范化函数：把 QueryFiles / 详情响应里的字段收敛成前端可直接渲染的结构。

安全与稳定性约束（与 ``nexus_client`` / ``gamebanana_client`` 对齐）：

- **只访问 ``https://api.steampowered.com`` 的 Web API**；图片只接受 Steam
  用户内容 CDN（``*.steamusercontent.com`` / ``*.steamusercontent-a.akamaihd.net``
  / ``*.steamuserimages-a.akamaihd.net``）；网页地址只构造
  ``https://steamcommunity.com``，拒绝 http、userinfo、非 443 端口，杜绝 SSRF；
- **API Key 只出现在 QueryFiles 的 ``key`` 查询参数与请求头**（Steam Web API
  的官方方式），本模块不写日志、不打印 URL，所有可展示错误统一走
  :class:`SteamWorkshopError` 并做脱敏，绝不回传完整 Key；
- 统一 UA、总超时 / socket 超时、429（遵守 ``Retry-After``）/ 5xx / 网络错误
  指数退避重试；401 / 403 视为 Key 无效；
- 本模块不写任何状态文件、不做任何下载 / 安装，无副作用（无网络缓存的纯函数）。
"""

from __future__ import annotations

import asyncio
import html as _html
import json
import re
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple
from urllib.parse import urlencode, urlsplit, urlunsplit

import aiohttp

from tianyi_client import build_tls_context

__all__ = [
    "SteamWorkshopAuthError",
    "SteamWorkshopError",
    "APP_VERSION",
    "API_BASE",
    "APPLICATION_NAME",
    "DEFAULT_PROBE_APPID",
    "PAGE_SIZE",
    "clear_caches",
    "get_details",
    "list_files",
    "normalize_api_key",
    "normalize_appid",
    "normalize_file_id",
    "normalize_page",
    "normalize_query",
    "normalize_workshop_item",
    "normalize_workshop_items",
    "redact_text",
    "steam_client_url",
    "validate_key",
    "workshop_browse_url",
    "workshop_page_url",
    "workshop_search_url",
]

# ---------------------------------------------------------------------------
# 常量
# ---------------------------------------------------------------------------

API_BASE = "https://api.steampowered.com"
"""Steam Web API 主站（唯一允许访问的 API 主机）。"""

API_HOST = "api.steampowered.com"
"""唯一允许访问的 API 主机名。"""

SITE_HOST = "steamcommunity.com"
"""Steam 创意工坊网页主机（只用于构造跳转地址）。"""

SITE_HOSTS = frozenset({"steamcommunity.com", "www.steamcommunity.com"})
"""允许的网页页面主机（裸域与 www）。"""

IMAGE_HOST_SUFFIXES = (
    ".steamusercontent.com",
    ".steamusercontent-a.akamaihd.net",
    ".steamuserimages-a.akamaihd.net",
)
"""预览图 / 封面允许的 Steam 用户内容 CDN 子域后缀。"""

IMAGE_BARE_HOSTS = frozenset(
    {
        "steamusercontent.com",
        "steamusercontent-a.akamaihd.net",
        "steamuserimages-a.akamaihd.net",
    }
)
"""预览图 / 封面允许的 CDN 裸域。"""

QUERY_FILES_PATH = "/IPublishedFileService/QueryFiles/v1/"
"""工坊条目查询接口（需要 Key，支持关键词 / 分页）。"""

DETAILS_PATH = "/ISteamRemoteStorage/GetPublishedFileDetails/v1/"
"""工坊条目详情接口（POST 表单，无需 Key）。"""

ALLOWED_API_PATHS = (QUERY_FILES_PATH, DETAILS_PATH)
"""允许请求的 API 路径白名单。"""

APPLICATION_NAME = "freedeckCY"
"""请求头 / User-Agent 里的应用名。"""

DEFAULT_PROBE_APPID = 4000
"""Key 校验探测用 AppID（Garry's Mod 是最早开放创意工坊的游戏之一）。"""

PAGE_SIZE = 20
"""QueryFiles 每页条数（与需求约定的 20 一致）。"""

MAX_PAGE = 200
"""页码上限（防止构造超大 page 请求）。"""

MAX_QUERY_LENGTH = 100
"""关键词最大长度。"""

MAX_APPID = 2_147_483_647
"""AppID 上限（Steam 使用无符号 32 位，这里按有符号 32 位防御）。"""

MAX_DETAIL_IDS = 100
"""详情接口单次最多查询条目数。"""

MIN_API_KEY_LENGTH = 8
MAX_API_KEY_LENGTH = 128
"""Steam Web API Key 长度约束（真实 Key 为 32 位十六进制，宽范围兼容）。"""

MAX_TITLE_LENGTH = 200
MAX_SHORT_DESCRIPTION_LENGTH = 500
MAX_DESCRIPTION_LENGTH = 4000
MAX_TAGS = 20
MAX_TAG_LENGTH = 40

REQUEST_TIMEOUT_TOTAL_SECONDS = 20
"""单次 HTTP 请求总超时（秒）。"""

REQUEST_TIMEOUT_SOCK_SECONDS = 10
"""连接 / 读取 socket 超时（秒）。"""

MAX_RETRIES = 2
"""429 / 5xx / 网络错误的最大重试次数（首次 + 2 次重试 = 3 次尝试）。"""

RETRY_BASE_DELAY_SECONDS = 0.5
"""指数退避基数（秒）；测试可 monkeypatch 为 0。"""

RETRY_MAX_DELAY_SECONDS = 4.0
"""单次重试等待上限（秒）。"""

RETRY_AFTER_MAX_SECONDS = 8.0
"""``Retry-After`` 最大遵守时长（秒），避免服务端要求超长等待拖住面板。"""

_PLUGIN_ROOT = Path(__file__).resolve().parent.parent
_VERSION_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._+-]{0,39}$")

_CONTROL_RE = re.compile(r"[\x00-\x1f\x7f]")
_HTML_BREAK_RE = re.compile(r"(?is)<\s*(?:br|/p|/div|/li)\s*/?>")
_HTML_TAG_RE = re.compile(r"(?is)<[^>]{0,4000}>")
_BBCODE_TAG_RE = re.compile(
    r"(?is)\[/?(?:b|i|u|s|strike|url|img|size|color|colour|font|center|left|right|"
    r"quote|code|list|spoiler|youtube|video|hr|table|tr|td|th|heading|line)(?:=[^\]\n]{0,300})?\]"
)
_PROFILE_PATH_RE = re.compile(r"^/profiles/\d{1,24}/?$")


def _read_plugin_version() -> str:
    """读取插件版本（优先 plugin.json，其次 package.json）；失败返回 ``0.0.0``。

    只读、无副作用；版本号只用于 ``User-Agent``，不修改版本号本身。
    """
    for name in ("plugin.json", "package.json"):
        try:
            payload = json.loads((_PLUGIN_ROOT / name).read_text(encoding="utf-8-sig"))
        except Exception:
            continue
        if not isinstance(payload, Mapping):
            continue
        version = str(payload.get("version") or "").strip()
        if version and _VERSION_RE.match(version):
            return version
    return "0.0.0"


APP_VERSION = _read_plugin_version()
"""插件版本（User-Agent 用）。"""

USER_AGENT = f"{APPLICATION_NAME}/{APP_VERSION}"


# ---------------------------------------------------------------------------
# 异常
# ---------------------------------------------------------------------------


class SteamWorkshopError(RuntimeError):
    """创意工坊统一错误；消息为可展示中文，绝不包含 API Key。"""

    def __init__(self, message: str, *, status: int = 0, code: str = "") -> None:
        text = str(message or "").strip() or "Steam 创意工坊请求失败"
        super().__init__(redact_text(text))
        self.status = int(status or 0)
        self.code = str(code or "").strip()

    def __str__(self) -> str:  # pragma: no cover - RuntimeError 默认行为即可
        return str(self.args[0]) if self.args else "Steam 创意工坊请求失败"


class SteamWorkshopAuthError(SteamWorkshopError):
    """API Key 无效 / 未授权（401 / 403）。"""


class _RetryableSteamWorkshopError(SteamWorkshopError):
    """内部使用：可重试错误（429 / 5xx / 网络异常 / 超时）。"""

    def __init__(
        self, message: str, *, status: int = 0, retry_after: float = 0.0
    ) -> None:
        super().__init__(message, status=status)
        self.retry_after = max(0.0, float(retry_after or 0.0))


# ---------------------------------------------------------------------------
# 参数校验 / 规范化
# ---------------------------------------------------------------------------


def _safe_int(value: Any, default: int = 0) -> int:
    try:
        return int(value)
    except (TypeError, ValueError, OverflowError):
        return int(default)


def _clean_text(value: Any, limit: int = 200) -> str:
    """去控制字符 / 首尾空白并截断；非字符串按 ``str`` 安全转换。"""
    if value is None:
        return ""
    if isinstance(value, (bytes, bytearray)):
        try:
            text = bytes(value).decode("utf-8", "replace")
        except Exception:
            return ""
    else:
        text = value if isinstance(value, str) else str(value)
    text = _CONTROL_RE.sub(" ", text).strip()
    if limit > 0 and len(text) > limit:
        text = text[:limit].rstrip()
    return text


def _plain_text(value: Any, limit: int = MAX_DESCRIPTION_LENGTH) -> str:
    """把 HTML / BBCode 描述转成可展示纯文本（不解析、不执行任何内容）。"""
    raw = _clean_text(value, limit=0)
    if not raw:
        return ""
    text = _HTML_BREAK_RE.sub("\n", raw)
    text = _HTML_TAG_RE.sub("", text)
    text = _BBCODE_TAG_RE.sub("", text)
    try:
        text = _html.unescape(text)
    except Exception:
        pass
    text = re.sub(r"(?is)\[[a-z]{1,12}(?:=[^\]]{0,300})?\]", "", text)
    lines = [line.strip() for line in text.replace("\r\n", "\n").split("\n")]
    text = "\n".join(line for line in lines if line)
    text = re.sub(r"\n{3,}", "\n\n", text).strip()
    if limit > 0 and len(text) > limit:
        text = text[:limit].rstrip() + "…"
    return text


def _time_value(value: Any) -> int:
    """时间字段归一化为 epoch 秒（Steam Web API 返回整数时间戳）。"""
    if isinstance(value, bool):
        return 0
    if isinstance(value, (int, float)):
        return max(0, int(value))
    text = str(value or "").strip()
    if text.isdigit() and len(text) <= 12:
        return max(0, int(text))
    return 0


def normalize_api_key(value: Any) -> str:
    """校验并返回 API Key（只做本地格式校验，不联网）。

    拒绝空值、控制字符、空白、非可见 ASCII 与超长输入；错误消息不包含 Key。
    """
    text = str(value or "").strip()
    if not text:
        raise SteamWorkshopError("请先填写 Steam Web API Key")
    if len(text) < MIN_API_KEY_LENGTH:
        raise SteamWorkshopError(
            f"Steam Web API Key 过短（至少 {MIN_API_KEY_LENGTH} 个字符）"
        )
    if len(text) > MAX_API_KEY_LENGTH:
        raise SteamWorkshopError(
            f"Steam Web API Key 过长（最多 {MAX_API_KEY_LENGTH} 个字符）"
        )
    if _CONTROL_RE.search(text) or any(char.isspace() for char in text):
        raise SteamWorkshopError("Steam Web API Key 不能包含空白或控制字符")
    if any(ord(char) < 33 or ord(char) > 126 for char in text):
        raise SteamWorkshopError("Steam Web API Key 只能包含可见 ASCII 字符")
    return text


def normalize_appid(value: Any) -> int:
    """校验 AppID（正整数）。"""
    text = str(value or "").strip()
    if not text:
        raise SteamWorkshopError("缺少 Steam AppID")
    if not text.isdigit():
        raise SteamWorkshopError("Steam AppID 必须是数字")
    appid = int(text)
    if appid <= 0 or appid > MAX_APPID:
        raise SteamWorkshopError("Steam AppID 不合法")
    return appid


def normalize_file_id(value: Any) -> int:
    """校验工坊条目 ID（正整数）。"""
    text = str(value or "").strip()
    if not text:
        raise SteamWorkshopError("缺少 Steam 工坊条目 ID")
    if not text.isdigit():
        raise SteamWorkshopError("Steam 工坊条目 ID 不合法")
    file_id = int(text)
    if file_id <= 0 or file_id > MAX_APPID:
        raise SteamWorkshopError("Steam 工坊条目 ID 不合法")
    return file_id


def normalize_ids(value: Any) -> List[int]:
    """把单个 ID / ID 列表 / 逗号分隔字符串归一化为去重后的正整数列表。"""
    if value is None:
        return []
    raw_items: List[Any]
    if isinstance(value, (list, tuple, set)):
        raw_items = list(value)
    elif isinstance(value, str):
        raw_items = [part for part in re.split(r"[,;\s]+", value) if part]
    else:
        raw_items = [value]
    result: List[int] = []
    for item in raw_items:
        file_id = normalize_file_id(item)
        if file_id not in result:
            result.append(file_id)
    return result


def normalize_page(value: Any) -> int:
    """页码归一化：非法值回落到 1，超过 :data:`MAX_PAGE` 直接报错。"""
    try:
        page = int(value)
    except (TypeError, ValueError):
        page = 1
    if page < 1:
        page = 1
    if page > MAX_PAGE:
        raise SteamWorkshopError(f"页码超出上限（最多 {MAX_PAGE} 页）")
    return page


def normalize_query(value: Any) -> str:
    """关键词归一化：去控制字符、压空白、截断到 :data:`MAX_QUERY_LENGTH`。"""
    text = _clean_text(value, limit=0)
    text = re.sub(r"\s+", " ", text).strip()
    if len(text) > MAX_QUERY_LENGTH:
        text = text[:MAX_QUERY_LENGTH].rstrip()
    return text


# ---------------------------------------------------------------------------
# URL / SSRF 校验
# ---------------------------------------------------------------------------


def _validated_https_url(raw: Any, label: str) -> str:
    """通用 https URL 校验（不带凭据、非默认端口、path 以 / 开头）。"""
    text = str(raw or "").strip()
    if not text:
        raise SteamWorkshopError(f"{label}为空")
    try:
        parsed = urlsplit(text)
    except ValueError as exc:
        raise SteamWorkshopError(f"{label}不合法") from exc
    if parsed.scheme != "https":
        raise SteamWorkshopError(f"{label}必须使用 https")
    if parsed.username or parsed.password:
        raise SteamWorkshopError(f"{label}不允许包含用户名或密码")
    try:
        port = parsed.port
    except ValueError as exc:
        raise SteamWorkshopError(f"{label}端口不合法") from exc
    if port not in (None, 443):
        raise SteamWorkshopError(f"{label}端口必须是 443")
    host = str(parsed.hostname or "").strip().lower().rstrip(".")
    if not host:
        raise SteamWorkshopError(f"{label}缺少主机名")
    if not parsed.path.startswith("/"):
        raise SteamWorkshopError(f"{label}路径不合法")
    return text


def _validate_api_url(url: str) -> str:
    """只允许 ``https://api.steampowered.com`` 白名单路径的 API 地址。"""
    text = _validated_https_url(url, "Steam 请求地址")
    parsed = urlsplit(text)
    if str(parsed.hostname or "").strip().lower().rstrip(".") != API_HOST:
        raise SteamWorkshopError("Steam 请求地址不受信任")
    if parsed.path not in ALLOWED_API_PATHS:
        raise SteamWorkshopError("Steam 请求路径不合法")
    return urlunsplit(("https", API_HOST, parsed.path, parsed.query, ""))


def _build_api_url(path: str, params: Optional[Mapping[str, Any]] = None) -> str:
    """拼接并校验 API 地址（参数按标准 urlencode 编码）。"""
    raw_path = str(path or "").strip()
    if raw_path not in ALLOWED_API_PATHS:
        raise SteamWorkshopError("Steam 请求路径不合法")
    pairs = [
        (str(key), str(value))
        for key, value in (params or {}).items()
        if value is not None
    ]
    query = urlencode(pairs)
    target = API_BASE + raw_path + (("?" + query) if query else "")
    return _validate_api_url(target)


def _safe_image_url(value: Any) -> str:
    """校验预览图 / 封面地址；不合法返回空串。

    只允许 https、443、无 userinfo，主机必须是 Steam 用户内容 CDN。
    """
    try:
        text = _validated_https_url(value, "Steam 图片地址")
    except SteamWorkshopError:
        return ""
    host = str(urlsplit(text).hostname or "").strip().lower().rstrip(".")
    if host in IMAGE_BARE_HOSTS:
        return text
    if any(host.endswith(suffix) for suffix in IMAGE_HOST_SUFFIXES):
        return text
    return ""


def _safe_profile_url(value: Any) -> str:
    """校验接口返回的作者资料页地址；只允许 steamcommunity.com/profiles/<数字>。"""
    try:
        text = _validated_https_url(value, "Steam 资料页地址")
    except SteamWorkshopError:
        return ""
    parsed = urlsplit(text)
    if str(parsed.hostname or "").strip().lower().rstrip(".") not in SITE_HOSTS:
        return ""
    if not _PROFILE_PATH_RE.match(str(parsed.path or "")):
        return ""
    return text


def workshop_page_url(file_id: Any) -> str:
    """构造创意工坊条目页面（供 UI「在 Steam 中打开」）；参数非法返回空串。"""
    try:
        fid = normalize_file_id(file_id)
    except SteamWorkshopError:
        return ""
    return f"https://{SITE_HOST}/sharedfiles/filedetails/?id={fid}"


def steam_client_url(file_id: Any) -> str:
    """构造 Steam 客户端跳转地址（``steam://url/CommunityFilePage/<id>``）。

    UI 仍统一调用 ``openExternalUrl`` 打开网页版；该地址作为后端返回的
    客户端协议入口保留，便于未来由 Steam 客户端直接处理。
    """
    try:
        fid = normalize_file_id(file_id)
    except SteamWorkshopError:
        return ""
    return f"steam://url/CommunityFilePage/{fid}"


def workshop_browse_url(appid: Any = None, query: Any = "") -> str:
    """构造创意工坊浏览页地址（有 AppID 时按 AppID，否则按关键词）。

    只构造 ``https://steamcommunity.com`` 地址，不做任何请求。
    """
    appid_value = 0
    try:
        if appid not in (None, ""):
            appid_value = normalize_appid(appid)
    except SteamWorkshopError:
        appid_value = 0
    text = normalize_query(query)[:MAX_TITLE_LENGTH]
    if appid_value <= 0 and not text:
        return f"https://{SITE_HOST}/workshop/"
    params: List[Tuple[str, str]] = []
    if appid_value > 0:
        params.append(("appid", str(appid_value)))
    if text:
        params.append(("searchtext", text))
    params.extend([("browsesort", "trend"), ("section", "readytouseitems")])
    return f"https://{SITE_HOST}/workshop/browse/?{urlencode(params)}"


def workshop_search_url(query: Any = "") -> str:
    """无 AppID 时的网页降级搜索地址（工坊搜索页）。"""
    return workshop_browse_url(None, query)


# ---------------------------------------------------------------------------
# 响应规范化
# ---------------------------------------------------------------------------


def normalize_workshop_item(raw: Any) -> Dict[str, Any]:
    """把单条工坊条目（QueryFiles / GetPublishedFileDetails）归一化为可展示结构。

    兼容不同版本字段命名（``creator_appid`` / ``creator_app_id``、
    ``consumer_appid`` / ``consumer_app_id`` 等）；ID 缺失或非法时返回 ``{}``。
    """
    if not isinstance(raw, Mapping):
        return {}
    file_id = _safe_int(raw.get("publishedfileid"), 0)
    if file_id <= 0 or file_id > MAX_APPID:
        return {}
    result_code = _safe_int(raw.get("result"), 0)
    title = _clean_text(raw.get("title"), MAX_TITLE_LENGTH) or f"工坊条目 {file_id}"
    short_description = _plain_text(
        raw.get("short_description"), MAX_SHORT_DESCRIPTION_LENGTH
    )
    description = _plain_text(
        raw.get("file_description") or raw.get("description"), MAX_DESCRIPTION_LENGTH
    )
    if not description:
        description = short_description
    preview = _safe_image_url(
        raw.get("preview_url") or raw.get("previewUrl") or raw.get("image_url")
    )
    tags: List[str] = []
    raw_tags = raw.get("tags")
    if isinstance(raw_tags, (list, tuple)):
        for entry in raw_tags:
            name = entry.get("tag") if isinstance(entry, Mapping) else entry
            tag = _clean_text(name, MAX_TAG_LENGTH)
            if tag and tag not in tags and len(tags) < MAX_TAGS:
                tags.append(tag)
    creator = _clean_text(raw.get("creator"), 32)
    if not creator.isdigit():
        creator = ""
    author_url = _safe_profile_url(raw.get("author_url")) or (
        f"https://{SITE_HOST}/profiles/{creator}" if creator else ""
    )
    consumer_app_id = _safe_int(
        raw.get("consumer_app_id") or raw.get("consumer_appid"), 0
    )
    creator_app_id = _safe_int(
        raw.get("creator_app_id") or raw.get("creator_appid"), 0
    )
    file_type = _safe_int(raw.get("file_type"), 0)
    file_size = max(0, _safe_int(raw.get("file_size"), 0))
    num_upvotes = max(0, _safe_int(raw.get("num_upvotes"), 0))
    num_downvotes = max(0, _safe_int(raw.get("num_downvotes"), 0))
    return {
        "publishedfileid": file_id,
        "item_id": file_id,
        "title": title,
        "short_description": short_description,
        "description": description,
        "preview_url": preview,
        "image_url": preview,
        "file_size": file_size,
        "time_created": _time_value(raw.get("time_created")),
        "time_updated": _time_value(raw.get("time_updated")),
        "num_upvotes": num_upvotes,
        "num_downvotes": num_downvotes,
        "vote_score": num_upvotes - num_downvotes,
        "subscriptions": max(0, _safe_int(raw.get("subscriptions"), 0)),
        "lifetime_subscriptions": max(
            0, _safe_int(raw.get("lifetime_subscriptions"), 0)
        ),
        "favorites": max(0, _safe_int(raw.get("favorites"), 0)),
        "views": max(0, _safe_int(raw.get("views"), 0)),
        "tags": tags,
        "consumer_app_id": consumer_app_id,
        "creator_app_id": creator_app_id,
        "file_type": file_type,
        "is_collection": file_type == 2,
        "creator": creator,
        "author_url": author_url,
        "page_url": workshop_page_url(file_id),
        "steam_url": steam_client_url(file_id),
        "result": result_code,
        "ok": result_code == 1 if result_code else True,
        "banned": bool(raw.get("banned")),
        "visibility": _safe_int(raw.get("visibility"), 0),
    }


def normalize_workshop_items(value: Any) -> List[Dict[str, Any]]:
    """批量归一化工坊条目（跳过 ID 缺失 / 非法条目）。"""
    items: List[Dict[str, Any]] = []
    seen = set()
    for entry in value if isinstance(value, (list, tuple)) else []:
        item = normalize_workshop_item(entry)
        file_id = item.get("publishedfileid") if item else 0
        if not file_id or file_id in seen:
            continue
        seen.add(file_id)
        items.append(item)
    return items


# ---------------------------------------------------------------------------
# 错误脱敏 / 请求头
# ---------------------------------------------------------------------------


def redact_text(text: Any, api_key: Any = "") -> str:
    """把文本里的 API Key 与 ``key=...`` 形式替换成 ``<redacted>``。"""
    output = str(text or "")
    secret = str(api_key or "").strip()
    if secret:
        output = output.replace(secret, "<redacted>")
    output = re.sub(
        r"(?i)\b(api_?key|key|access_?token)\b\s*[=:]\s*[^\s&,;'\"]+",
        r"\1=<redacted>",
        output,
    )
    return output


def _request_headers(api_key: str = "") -> Dict[str, str]:
    """构造请求头（不在请求头里放 Key；Key 只放在 QueryFiles 查询参数）。"""
    del api_key
    return {
        "User-Agent": USER_AGENT,
        "Accept": "application/json",
    }


# ---------------------------------------------------------------------------
# HTTP 层（重试 / 错误归一化）
# ---------------------------------------------------------------------------


async def _decode_json(response: Any) -> Any:
    """读取 JSON；解析失败抛不可重试的 :class:`SteamWorkshopError`。"""
    try:
        return await response.json(content_type=None)
    except SteamWorkshopError:
        raise
    except Exception as exc:  # json.JSONDecodeError / aiohttp.ContentTypeError 等
        raise SteamWorkshopError("Steam 返回了无法解析的数据") from exc


def _http_error_message(status: int) -> str:
    if status == 401:
        return "Steam Web API Key 无效或已过期（401），请重新填写"
    if status == 403:
        return "Steam 拒绝了请求（403），请确认 API Key 有效且有工坊访问权限"
    if status == 404:
        return "Steam 接口不存在（404）"
    if status == 429:
        return "Steam 创意工坊请求过于频繁（429），请稍后重试"
    if 500 <= status < 600:
        return f"Steam 服务暂时不可用（{status}），请稍后重试"
    if 400 <= status < 500:
        return f"Steam 创意工坊请求失败（HTTP {status}）"
    return f"Steam 返回了异常状态（HTTP {status}）"


def _header_value(headers: Any, name: str) -> str:
    """大小写不敏感地读取响应头（兼容 dict 与 aiohttp CIMultiDict）。"""
    if not headers:
        return ""
    wanted = name.lower()
    try:
        for key in headers:
            if str(key).lower() == wanted:
                return str(headers[key])
    except TypeError:
        return ""
    return ""


def _parse_retry_after(headers: Any) -> float:
    raw = _header_value(headers, "Retry-After").strip()
    if not raw:
        return 0.0
    try:
        return max(0.0, min(RETRY_AFTER_MAX_SECONDS, float(raw)))
    except (TypeError, ValueError):
        return 0.0


def _retry_delay(attempt: int, retry_after: float = 0.0) -> float:
    """重试等待：指数退避，并尽量遵守 ``Retry-After``。"""
    delay = RETRY_BASE_DELAY_SECONDS * (2 ** max(0, attempt))
    delay = max(0.0, min(float(RETRY_MAX_DELAY_SECONDS), delay))
    if retry_after > 0:
        delay = max(delay, min(RETRY_AFTER_MAX_SECONDS, float(retry_after)))
    return delay


async def _fetch_once(
    method: str,
    url: str,
    api_key: str = "",
    *,
    form: Optional[Sequence[Tuple[str, str]]] = None,
) -> Any:
    """单次请求；可重试错误转 :class:`_RetryableSteamWorkshopError`。"""
    target = _validate_api_url(url)
    timeout = aiohttp.ClientTimeout(
        total=REQUEST_TIMEOUT_TOTAL_SECONDS,
        sock_connect=REQUEST_TIMEOUT_SOCK_SECONDS,
        sock_read=REQUEST_TIMEOUT_SOCK_SECONDS,
    )
    headers = _request_headers(api_key)
    try:
        async with aiohttp.ClientSession(timeout=timeout, headers=headers, connector=aiohttp.TCPConnector(ssl=build_tls_context())) as session:
            request = (
                session.get(target, allow_redirects=False)
                if str(method or "GET").upper() == "GET"
                else session.post(target, data=form, allow_redirects=False)
            )
            async with request as response:
                status = _safe_int(getattr(response, "status", 0), 0)
                if status == 200:
                    return await _decode_json(response)
                message = _http_error_message(status)
                if status == 429 or 500 <= status < 600:
                    raise _RetryableSteamWorkshopError(
                        message,
                        status=status,
                        retry_after=_parse_retry_after(
                            getattr(response, "headers", None)
                        ),
                    )
                if status in (401, 403):
                    raise SteamWorkshopAuthError(message, status=status)
                raise SteamWorkshopError(message, status=status)
    except SteamWorkshopError:
        raise
    except asyncio.TimeoutError as exc:
        raise _RetryableSteamWorkshopError("连接 Steam 超时，请稍后重试") from exc
    except aiohttp.ClientError as exc:
        raise _RetryableSteamWorkshopError(
            f"无法连接 Steam（网络错误：{redact_text(exc, api_key)}）"
        ) from exc
    except OSError as exc:
        raise _RetryableSteamWorkshopError(
            f"无法连接 Steam（网络错误：{redact_text(exc, api_key)}）"
        ) from exc


async def _request_json(
    method: str,
    url: str,
    api_key: str = "",
    *,
    form: Optional[Sequence[Tuple[str, str]]] = None,
) -> Any:
    """带重试的 JSON 请求：429 / 5xx / 网络错误指数退避，其余错误直接抛。"""
    attempts = max(1, MAX_RETRIES + 1)
    last_error: Optional[SteamWorkshopError] = None
    for attempt in range(attempts):
        try:
            return await _fetch_once(method, url, api_key, form=form)
        except _RetryableSteamWorkshopError as exc:
            last_error = exc
            if attempt + 1 >= attempts:
                break
            delay = _retry_delay(attempt, exc.retry_after)
            if delay > 0:
                await asyncio.sleep(delay)
    assert last_error is not None
    raise last_error


def _response_payload(payload: Any, label: str) -> Mapping[str, Any]:
    """从 ``{response: {...}}`` 外壳里取 response；结构异常抛错。"""
    if not isinstance(payload, Mapping):
        raise SteamWorkshopError(f"Steam {label}格式异常")
    response = payload.get("response")
    if not isinstance(response, Mapping):
        raise SteamWorkshopError(f"Steam {label}格式异常")
    return response


# ---------------------------------------------------------------------------
# API：Key 校验 / 列表 / 详情
# ---------------------------------------------------------------------------


async def validate_key(
    api_key: Any, appid: Any = DEFAULT_PROBE_APPID
) -> Dict[str, Any]:
    """用 QueryFiles 带 AppID 探测 Key 是否有效（Steam 没有公开的校验接口）。

    - 200 且响应含 ``response`` 对象：``valid=True``；
    - 401 / 403：``valid=False`` + 可展示 ``error``；
    - 429 / 5xx / 网络错误：按 HTTP 层重试，最终失败抛
      :class:`SteamWorkshopError`。
    """
    key = normalize_api_key(api_key)
    probe_appid = DEFAULT_PROBE_APPID
    try:
        if appid not in (None, ""):
            probe_appid = normalize_appid(appid)
    except SteamWorkshopError:
        probe_appid = DEFAULT_PROBE_APPID
    url = _build_api_url(
        QUERY_FILES_PATH,
        {
            "key": key,
            "appid": probe_appid,
            "page": 1,
            "numperpage": 1,
            "return_short_description": "true",
        },
    )
    try:
        payload = await _request_json("GET", url, key)
    except SteamWorkshopError as exc:
        if exc.status in (401, 403):
            return {
                "valid": False,
                "appid": probe_appid,
                "error": str(exc),
                "files": 0,
            }
        raise
    response = _response_payload(payload, "工坊响应")
    raw_items = response.get("publishedfiledetails")
    count = len(raw_items) if isinstance(raw_items, (list, tuple)) else 0
    return {
        "valid": True,
        "appid": probe_appid,
        "error": "",
        "files": count,
    }


async def list_files(
    appid: Any,
    query: Any = "",
    page: Any = 1,
    key: Any = "",
) -> Dict[str, Any]:
    """按 AppID + 关键词 + 页码浏览工坊条目。

    返回 ``{appid, query, page, page_size, total, next, results, has_more}``；
    ``results`` 为 :func:`normalize_workshop_item` 归一化后的条目（缺 ID 跳过）。
    """
    api_key = normalize_api_key(key)
    appid_value = normalize_appid(appid)
    query_text = normalize_query(query)
    page_value = normalize_page(page)
    params: Dict[str, Any] = {
        "key": api_key,
        "appid": appid_value,
        "creator_appid": appid_value,
        "page": page_value,
        "numperpage": PAGE_SIZE,
        "return_short_description": "true",
        "return_tags": "true",
        "return_previews": "true",
        "return_vote_data": "true",
        "return_metadata": "true",
        "return_children": "true",
    }
    if query_text:
        params["search_text"] = query_text
    payload = await _request_json(
        "GET", _build_api_url(QUERY_FILES_PATH, params), api_key
    )
    response = _response_payload(payload, "工坊列表响应")
    raw_items = response.get("publishedfiledetails")
    results = normalize_workshop_items(raw_items)
    raw_total = response.get("total")
    total = max(0, _safe_int(raw_total, 0)) if raw_total is not None else 0
    if total > 0:
        next_page: Optional[int] = (
            page_value + 1 if page_value * PAGE_SIZE < total else None
        )
    else:
        next_page = page_value + 1 if len(results) >= PAGE_SIZE else None
    return {
        "appid": appid_value,
        "query": query_text,
        "page": page_value,
        "page_size": PAGE_SIZE,
        "total": total,
        "next": next_page,
        "results": results,
        "has_more": next_page is not None,
    }


async def get_details(ids: Any) -> List[Dict[str, Any]]:
    """读取工坊条目详情（``GetPublishedFileDetails``，无需 Key）。

    ``ids`` 支持单个 ID / ID 列表 / 逗号分隔字符串；返回按请求顺序排列的
    归一化条目（``result`` 为 9 等异常码的条目也会返回，由调用方判断）。
    """
    file_ids = normalize_ids(ids)
    if not file_ids:
        raise SteamWorkshopError("缺少 Steam 工坊条目 ID")
    if len(file_ids) > MAX_DETAIL_IDS:
        raise SteamWorkshopError(f"一次最多查询 {MAX_DETAIL_IDS} 个工坊条目")
    form: List[Tuple[str, str]] = [("itemcount", str(len(file_ids)))]
    form.extend(
        (f"publishedfileids[{index}]", str(file_id))
        for index, file_id in enumerate(file_ids)
    )
    payload = await _request_json(
        "POST", _build_api_url(DETAILS_PATH), form=form
    )
    response = _response_payload(payload, "工坊详情响应")
    raw_items = response.get("publishedfiledetails")
    details = normalize_workshop_items(raw_items)
    by_id = {item["publishedfileid"]: item for item in details}
    return [by_id[file_id] for file_id in file_ids if file_id in by_id]


def clear_caches() -> None:
    """兼容测试 / 调用方：本模块无进程内缓存，保留空实现便于统一清理。"""
    return None
