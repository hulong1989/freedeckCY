"""Nexus Mods（N 网）API v1 客户端（纯 async + aiohttp，不依赖 Decky 运行时）。

用途：给 QAM「Mod」页的 N 网市场弹窗提供后端能力：

- :func:`validate_api_key`：校验用户 API Key（``GET /users/validate.json``）；
- :func:`fetch_games` / :func:`search_games`：游戏列表（10 分钟进程内缓存）与
  标题匹配（exact / contains / tokens，匹配不到时返回候选游戏）；
- :func:`list_latest` / :func:`list_trending` / :func:`list_updated`：最新发布 /
  热门 / 最近更新（v1 没有全文搜索，关键词过滤由调用方在客户端完成）；
- :func:`get_mod` / :func:`get_files`：Mod 详情与文件列表；
- :func:`resolve_download`：解析文件下载直链（非 Premium 账号 403 →
  :class:`NexusPremiumRequired`，由 UI 引导「打开 N 网页面」）。

安全与稳定性约束（与 ``thunderstore_client`` / ``gamebanana_client`` 对齐）：

- **只允许 ``api.nexusmods.com`` 的 https API**；接口返回的页面 / 图片 / 下载
  直链分别校验：页面只认 ``www.nexusmods.com``（及裸域），图片 / 下载只认
  ``*.nexusmods.com`` 与 ``*.nexus-cdn.com``；拒绝 http、userinfo、非 443 端口，
  杜绝 SSRF；
- **API Key 只放在请求头**（``apikey``），不出现在 URL / 异常消息 / 日志里；
  所有可展示错误统一走 :class:`NexusError`，消息为中文、可直接进 toast；
- 统一 UA（``freedeckCY/<plugin version>``）、总超时 / socket 超时、
  429（遵守 ``Retry-After``）/ 5xx / 网络错误指数退避重试；
- 不写任何状态文件，本模块无副作用（游戏列表缓存除外，进程内 TTL）。
"""

from __future__ import annotations

import asyncio
import html as _html
import json
import re
import time
import unicodedata
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple
from urllib.parse import quote, quote_plus, urlencode, urlsplit, urlunsplit

import aiohttp

from tianyi_client import build_tls_context

__all__ = [
    "NexusAuthError",
    "NexusError",
    "NexusPremiumRequired",
    "APP_VERSION",
    "API_BASE",
    "APPLICATION_NAME",
    "GAMES_CACHE_TTL_SECONDS",
    "cached_game",
    "cached_games_count",
    "clear_cache",
    "fetch_games",
    "game_search_url",
    "get_files",
    "get_mod",
    "list_latest",
    "list_trending",
    "list_updated",
    "match_games",
    "mod_search_url",
    "nexus_game_page_url",
    "nexus_mod_page_url",
    "normalize_api_key",
    "normalize_game_domain",
    "normalize_page",
    "normalize_query",
    "redact_text",
    "resolve_download",
    "search_games",
    "validate_api_key",
]

# ---------------------------------------------------------------------------
# 常量
# ---------------------------------------------------------------------------

API_BASE = "https://api.nexusmods.com"
"""N 网 API 主站（所有接口路径以 ``/v1/`` 开头）。"""

API_HOST = "api.nexusmods.com"
"""唯一允许访问的 API 主机名。"""

SITE_HOST = "www.nexusmods.com"
"""网页页面主机（Mod 页面 / 搜索页 / 图片）。"""

SITE_HOSTS = frozenset({"www.nexusmods.com", "nexusmods.com"})
"""允许的网页页面主机（裸域与 www）。"""

DOWNLOAD_HOST_SUFFIXES = (".nexusmods.com", ".nexus-cdn.com")
"""下载直链 / 图片允许的 CDN 子域后缀（另含裸域）。"""

DOWNLOAD_BARE_HOSTS = frozenset({"nexusmods.com", "nexus-cdn.com"})
"""下载直链 / 图片允许的裸域。"""

APPLICATION_NAME = "freedeckCY"
"""API 请求头 ``Application-Name``。"""

_PLUGIN_ROOT = Path(__file__).resolve().parent.parent
_VERSION_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._+-]{0,39}$")


def _read_plugin_version() -> str:
    """读取插件版本（优先 plugin.json，其次 package.json）；失败返回 ``0.0.0``。

    只读、无副作用；版本号用于 ``Application-Version`` / ``User-Agent`` 请求头。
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
"""插件版本（请求头用；不修改版本号本身）。"""

USER_AGENT = f"{APPLICATION_NAME}/{APP_VERSION}"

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

GAMES_CACHE_TTL_SECONDS = 600
"""游戏列表进程内缓存 TTL（10 分钟）。"""

MAX_GAMES = 5000
"""游戏列表最多保留条数。"""

PAGE_SIZE = 20
"""列表接口默认每页条数（N 网 count 上限通常为 50）。"""

MAX_COUNT = 50
"""列表接口每页条数上限。"""

MAX_PAGE = 100
"""列表页码上限（防止构造超大 page 请求）。"""

MAX_QUERY_LENGTH = 100
"""关键词最大长度。"""

MAX_GAME_TITLE_LENGTH = 200
"""游戏标题最大长度。"""

MAX_CANDIDATE_GAMES = 30
"""标题匹配返回的候选游戏上限。"""

MAX_GAME_FALLBACK_CANDIDATES = 50
"""完全匹配不到时返回的候选游戏上限（避免 UI 无法手动选择）。"""

MAX_UPDATED_ENTRIES = 100
"""``updated.json`` 最多保留条数（接口一次返回整个周期，限制内存 / 详情补全量）。"""

MAX_FILES = 60
"""文件列表最多保留条数。"""

MAX_DESCRIPTION_LENGTH = 4000
"""Mod 详情描述最大字符数（N 网描述可能是超长 BBCode/HTML）。"""

MIN_API_KEY_LENGTH = 8
MAX_API_KEY_LENGTH = 512
"""N 网 API Key 长度约束（真实 Key 远短于此，宽范围兼容不同代 Key）。"""

_CONTROL_RE = re.compile(r"[\x00-\x1f\x7f]")
_GAME_DOMAIN_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")
_HTML_BREAK_RE = re.compile(r"(?is)<\s*(?:br|/p|/div|/li)\s*/?>")
_HTML_TAG_RE = re.compile(r"(?is)<[^>]{0,4000}>")
_BBCODE_TAG_RE = re.compile(
    r"(?is)\[/?(?:b|i|u|s|strike|url|img|size|color|colour|font|center|left|right|"
    r"quote|code|list|spoiler|youtube|video|hr|table|tr|td|th|heading|line)(?:=[^\]\n]{0,300})?\]"
)
_ARCHIVE_SUFFIXES = (".zip", ".7z", ".rar", ".tar", ".tgz", ".tar.gz", ".tar.bz2", ".tar.xz")

_FILE_CATEGORY_OLD = frozenset({"OLD_VERSION", "ARCHIVED", "DELETED", "OLD"})
_FILE_CATEGORY_OPTIONAL = frozenset({"OPTIONAL", "MISCELLANEOUS", "PATCH"})

_MATCH_TOKEN_STOPWORDS = frozenset(
    {
        "the",
        "of",
        "and",
        "a",
        "an",
        "edition",
        "remastered",
        "definitive",
        "game",
        "games",
        "special",
        "version",
        "complete",
    }
)


# ---------------------------------------------------------------------------
# 异常
# ---------------------------------------------------------------------------


class NexusError(RuntimeError):
    """N 网统一错误；消息为可展示中文，绝不包含 API Key。"""

    def __init__(self, message: str, *, status: int = 0, code: str = "") -> None:
        text = str(message or "").strip() or "N 网请求失败"
        super().__init__(redact_text(text))
        self.status = int(status or 0)
        self.code = str(code or "").strip()

    def __str__(self) -> str:  # pragma: no cover - RuntimeError 默认行为即可
        return str(self.args[0]) if self.args else "N 网请求失败"


class NexusAuthError(NexusError):
    """API Key 无效 / 未授权（401 / 403）。"""


class NexusPremiumRequired(NexusError):
    """需要 N 网 Premium 才能获取直链下载（download_link 接口返回 403）。"""

    needs_premium = True

    def __init__(self, message: str, *, page_url: str = "", status: int = 403) -> None:
        super().__init__(message, status=status, code="needs_premium")
        self.page_url = str(page_url or "").strip()
        self.needs_premium = True


class _RetryableNexusError(NexusError):
    """内部使用：可重试错误（429 / 5xx / 网络异常）。"""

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
    elif isinstance(value, str):
        text = value
    elif isinstance(value, (int, float)):
        text = str(value)
    else:
        text = str(value)
    text = _CONTROL_RE.sub(" ", text).strip()
    if limit > 0 and len(text) > limit:
        text = text[:limit].rstrip()
    return text


def _plain_text(value: Any, limit: int = 600) -> str:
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
    # 去掉 BBCode 删除后残留的 [img] 等方括号标签（只处理短标签，避免误删正文）。
    text = re.sub(r"(?is)\[[a-z]{1,12}(?:=[^\]]{0,300})?\]", "", text)
    lines = [line.strip() for line in text.replace("\r\n", "\n").split("\n")]
    text = "\n".join(line for line in lines if line)
    text = re.sub(r"\n{3,}", "\n\n", text).strip()
    if limit > 0 and len(text) > limit:
        text = text[:limit].rstrip() + "…"
    return text


def _time_value(value: Any) -> Any:
    """时间字段归一化：数字保留 int（epoch 秒），字符串去空白，缺失返回 0。"""
    if isinstance(value, bool):
        return 0
    if isinstance(value, (int, float)):
        return max(0, int(value))
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return 0
        # 纯数字字符串按 epoch 秒处理，便于前端统一格式化。
        if text.isdigit() and len(text) <= 12:
            return max(0, int(text))
        return text[:64]
    return 0


def _time_sort_key(value: Any) -> float:
    """时间字段转 epoch 秒用于排序；无法解析返回 0。"""
    if isinstance(value, (int, float)):
        return float(value)
    text = str(value or "").strip()
    if not text:
        return 0.0
    if text.isdigit():
        try:
            return float(text)
        except ValueError:
            return 0.0
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return 0.0
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.timestamp()


def normalize_api_key(value: Any) -> str:
    """校验并返回 API Key（只做本地格式校验，不联网）。

    拒绝空值、控制字符、非可见 ASCII 与超长输入；错误消息里不会包含 Key 本身。
    """
    text = str(value or "").strip()
    if not text:
        raise NexusError("请先填写 N 网 API Key")
    if len(text) < MIN_API_KEY_LENGTH:
        raise NexusError(f"N 网 API Key 过短（至少 {MIN_API_KEY_LENGTH} 个字符）")
    if len(text) > MAX_API_KEY_LENGTH:
        raise NexusError(f"N 网 API Key 过长（最多 {MAX_API_KEY_LENGTH} 个字符）")
    if _CONTROL_RE.search(text) or any(char.isspace() for char in text):
        raise NexusError("N 网 API Key 不能包含空白或控制字符")
    if any(ord(char) < 33 or ord(char) > 126 for char in text):
        raise NexusError("N 网 API Key 只能包含可见 ASCII 字符")
    return text


def normalize_game_domain(value: Any) -> str:
    """校验 N 网游戏域名（``skyrimspecialedition`` 这类 slug）。"""
    text = str(value or "").strip().lower().rstrip("/")
    if not text:
        raise NexusError("缺少 N 网游戏域名（game_domain）")
    if len(text) > 64 or not _GAME_DOMAIN_RE.match(text):
        raise NexusError("N 网游戏域名不合法")
    return text


def normalize_mod_id(value: Any) -> int:
    """校验 Mod ID（正整数）。"""
    text = str(value or "").strip()
    if not text:
        raise NexusError("缺少 N 网 Mod ID")
    if not text.isdigit():
        raise NexusError("N 网 Mod ID 不合法")
    mod_id = int(text)
    if mod_id <= 0 or mod_id > 2_147_483_647:
        raise NexusError("N 网 Mod ID 不合法")
    return mod_id


def normalize_file_id(value: Any) -> int:
    """校验文件 ID（正整数）；空值返回 0 表示自动挑选文件。"""
    text = str(value or "").strip()
    if not text:
        return 0
    if not text.isdigit():
        raise NexusError("N 网文件 ID 不合法")
    file_id = int(text)
    if file_id <= 0 or file_id > 2_147_483_647:
        raise NexusError("N 网文件 ID 不合法")
    return file_id


def normalize_page(value: Any) -> int:
    """页码归一化：非法值回落到 1，超过 :data:`MAX_PAGE` 直接报错。"""
    try:
        page = int(value)
    except (TypeError, ValueError):
        page = 1
    if page < 1:
        page = 1
    if page > MAX_PAGE:
        raise NexusError(f"页码超出上限（最多 {MAX_PAGE} 页）")
    return page


def normalize_count(value: Any) -> int:
    """每页条数归一化（1 ~ :data:`MAX_COUNT`，默认 :data:`PAGE_SIZE`）。"""
    try:
        count = int(value)
    except (TypeError, ValueError):
        count = PAGE_SIZE
    return max(1, min(MAX_COUNT, count))


def normalize_query(value: Any) -> str:
    """关键词归一化：去控制字符、压空白、截断到 :data:`MAX_QUERY_LENGTH`。"""
    text = _clean_text(value, limit=0)
    text = re.sub(r"\s+", " ", text).strip()
    if len(text) > MAX_QUERY_LENGTH:
        text = text[:MAX_QUERY_LENGTH].rstrip()
    return text


def normalize_period(value: Any) -> str:
    """最近更新周期（仅 ``1w`` / ``1m``，默认 ``1w``）。"""
    text = str(value or "").strip().lower() or "1w"
    if text not in {"1w", "1m"}:
        raise NexusError("N 网最近更新周期只能是 1w 或 1m")
    return text


# ---------------------------------------------------------------------------
# URL / SSRF 校验
# ---------------------------------------------------------------------------


def _validated_https_url(raw: Any, label: str) -> str:
    """通用 https URL 校验（不带凭据、非默认端口、path 以 / 开头）。"""
    text = str(raw or "").strip()
    if not text:
        raise NexusError(f"{label}为空")
    try:
        parsed = urlsplit(text)
    except ValueError as exc:
        raise NexusError(f"{label}不合法") from exc
    if parsed.scheme != "https":
        raise NexusError(f"{label}必须使用 https")
    if parsed.username or parsed.password:
        raise NexusError(f"{label}不允许包含用户名或密码")
    try:
        port = parsed.port
    except ValueError as exc:
        raise NexusError(f"{label}端口不合法") from exc
    if port not in (None, 443):
        raise NexusError(f"{label}端口必须是 443")
    host = str(parsed.hostname or "").strip().lower().rstrip(".")
    if not host:
        raise NexusError(f"{label}缺少主机名")
    if not parsed.path.startswith("/"):
        raise NexusError(f"{label}路径不合法")
    return text


def _validate_api_url(url: str) -> str:
    """只允许 ``https://api.nexusmods.com/v1/...`` 的 API 地址。"""
    text = _validated_https_url(url, "N 网请求地址")
    parsed = urlsplit(text)
    if str(parsed.hostname or "").strip().lower().rstrip(".") != API_HOST:
        raise NexusError("N 网请求地址不受信任")
    if not parsed.path.startswith("/v1/"):
        raise NexusError("N 网请求路径不合法")
    return urlunsplit(("https", API_HOST, parsed.path, parsed.query, ""))


def _build_api_url(path: str, params: Optional[Mapping[str, Any]] = None) -> str:
    """拼接并校验 API 地址（参数按标准 urlencode 编码）。"""
    raw_path = str(path or "").strip()
    if not raw_path.startswith("/v1/") or raw_path.startswith("//"):
        raise NexusError("N 网请求路径不合法")
    query = ""
    if params:
        pairs = [
            (str(key), str(value))
            for key, value in params.items()
            if value is not None
        ]
        query = urlencode(pairs)
    target = API_BASE + raw_path + (("?" + query) if query else "")
    return _validate_api_url(target)


def _safe_web_url(value: Any) -> str:
    """校验接口返回的网页地址；只允许 ``www.nexusmods.com`` / 裸域，不合法返回空串。"""
    try:
        text = _validated_https_url(value, "N 网页面地址")
    except NexusError:
        return ""
    host = str(urlsplit(text).hostname or "").strip().lower().rstrip(".")
    if host not in SITE_HOSTS:
        return ""
    return text


def _safe_download_url(value: Any) -> str:
    """校验下载直链 / 图片地址；不合法返回空串。

    只允许 https、443、无 userinfo，主机必须是 ``*.nexusmods.com`` /
    ``*.nexus-cdn.com``（含裸域）。
    """
    try:
        text = _validated_https_url(value, "N 网下载地址")
    except NexusError:
        return ""
    host = str(urlsplit(text).hostname or "").strip().lower().rstrip(".")
    if host in DOWNLOAD_BARE_HOSTS:
        return text
    if any(host.endswith(suffix) for suffix in DOWNLOAD_HOST_SUFFIXES):
        return text
    return ""


def nexus_game_page_url(game_domain: Any) -> str:
    """构造 N 网游戏页地址；域名非法返回空串（不抛异常）。"""
    try:
        domain = normalize_game_domain(game_domain)
    except NexusError:
        return ""
    return f"https://{SITE_HOST}/{domain}"


def nexus_mod_page_url(game_domain: Any, mod_id: Any) -> str:
    """构造 N 网 Mod 页面地址；参数非法返回空串（不抛异常）。"""
    try:
        domain = normalize_game_domain(game_domain)
        mid = normalize_mod_id(mod_id)
    except NexusError:
        return ""
    return f"https://{SITE_HOST}/{domain}/mods/{mid}"


def game_search_url(title: Any) -> str:
    """构造 N 网全站搜索地址（匹配不到游戏时供 UI「在 N 网搜索」）。"""
    text = normalize_query(title)[:MAX_GAME_TITLE_LENGTH]
    return f"https://{SITE_HOST}/search/?gsearch={quote_plus(text)}"


def mod_search_url(game_domain: Any, query: Any = "") -> str:
    """构造 N 网游戏内搜索地址。"""
    try:
        domain = normalize_game_domain(game_domain)
    except NexusError:
        return f"https://{SITE_HOST}/search/?gsearch={quote_plus(normalize_query(query))}"
    return f"https://{SITE_HOST}/{domain}/search/?gsearch={quote_plus(normalize_query(query))}"


# ---------------------------------------------------------------------------
# 错误脱敏 / 请求头
# ---------------------------------------------------------------------------


def redact_text(text: Any, api_key: Any = "") -> str:
    """把文本里的 API Key 与 ``apikey=...`` 形式替换成 ``<redacted>``。"""
    output = str(text or "")
    secret = str(api_key or "").strip()
    if secret:
        output = output.replace(secret, "<redacted>")
    output = re.sub(r"(?i)\b(apikey|api_key|x-api-key)\b\s*[=:]\s*\S+", r"\1=<redacted>", output)
    return output


def _request_headers(api_key: str) -> Dict[str, str]:
    """构造请求头（Key 只出现在 ``apikey`` 头里，绝不拼进 URL）。"""
    return {
        "apikey": api_key,
        "Application-Name": APPLICATION_NAME,
        "Application-Version": APP_VERSION,
        "User-Agent": USER_AGENT,
        "Accept": "application/json",
    }


# ---------------------------------------------------------------------------
# HTTP 层（重试 / 错误归一化）
# ---------------------------------------------------------------------------


async def _decode_json(response: Any) -> Any:
    """读取 JSON；解析失败抛不可重试的 :class:`NexusError`。"""
    try:
        return await response.json(content_type=None)
    except NexusError:
        raise
    except Exception as exc:  # json.JSONDecodeError / aiohttp.ContentTypeError 等
        raise NexusError("N 网返回了无法解析的数据") from exc


def _http_error_message(status: int) -> str:
    if status == 401:
        return "N 网 API Key 无效或已过期（401），请重新填写"
    if status == 403:
        return "N 网拒绝了请求（403），可能无权限或需要 Premium"
    if status == 404:
        return "N 网资源不存在（404）"
    if status == 429:
        return "N 网请求过于频繁（429），请稍后重试"
    if 500 <= status < 600:
        return f"N 网服务暂时不可用（{status}），请稍后重试"
    if 400 <= status < 500:
        return f"N 网请求失败（HTTP {status}）"
    return f"N 网返回了异常状态（HTTP {status}）"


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


async def _fetch_once(url: str, api_key: str, *, allow_404: bool = False) -> Any:
    """单次请求；可重试错误转 :class:`_RetryableNexusError`。"""
    target = _validate_api_url(url)
    timeout = aiohttp.ClientTimeout(
        total=REQUEST_TIMEOUT_TOTAL_SECONDS,
        sock_connect=REQUEST_TIMEOUT_SOCK_SECONDS,
        sock_read=REQUEST_TIMEOUT_SOCK_SECONDS,
    )
    headers = _request_headers(api_key)
    try:
        async with aiohttp.ClientSession(timeout=timeout, headers=headers, connector=aiohttp.TCPConnector(ssl=build_tls_context())) as session:
            async with session.get(target, allow_redirects=False) as response:
                status = _safe_int(getattr(response, "status", 0), 0)
                if status == 200:
                    return await _decode_json(response)
                if status == 404 and allow_404:
                    return None
                message = _http_error_message(status)
                if status == 429 or 500 <= status < 600:
                    raise _RetryableNexusError(
                        message,
                        status=status,
                        retry_after=_parse_retry_after(getattr(response, "headers", None)),
                    )
                if status in (401,):
                    raise NexusAuthError(message, status=status)
                raise NexusError(message, status=status)
    except NexusError:
        raise
    except asyncio.TimeoutError as exc:
        raise _RetryableNexusError("连接 N 网超时，请稍后重试") from exc
    except aiohttp.ClientError as exc:
        raise _RetryableNexusError(
            f"无法连接 N 网（网络错误：{redact_text(exc, api_key)}）"
        ) from exc
    except OSError as exc:
        raise _RetryableNexusError("无法连接 N 网（网络错误）") from exc


async def _request_json(url: str, api_key: str, *, allow_404: bool = False) -> Any:
    """带重试的 JSON GET：429 / 5xx / 网络错误指数退避，其余错误直接抛。"""
    attempts = max(1, MAX_RETRIES + 1)
    last_error: Optional[NexusError] = None
    for attempt in range(attempts):
        try:
            return await _fetch_once(url, api_key, allow_404=allow_404)
        except _RetryableNexusError as exc:
            last_error = exc
            if attempt + 1 >= attempts:
                break
            delay = _retry_delay(attempt, exc.retry_after)
            if delay > 0:
                await asyncio.sleep(delay)
    assert last_error is not None
    raise last_error


# ---------------------------------------------------------------------------
# API Key 校验
# ---------------------------------------------------------------------------


async def validate_api_key(api_key: str) -> Dict[str, Any]:
    """校验 N 网 API Key，返回 ``{valid, user, error}``（不抛 401 / 403）。

    - 200：``valid=True``，``user`` 只保留可展示字段（不含 email）；
    - 401 / 403：``valid=False`` + 可展示 ``error``；
    - 429 / 5xx / 网络错误：按 HTTP 层重试，最终失败抛 :class:`NexusError`。
    """
    key = normalize_api_key(api_key)
    try:
        payload = await _request_json(_build_api_url("/v1/users/validate.json"), key)
    except NexusError as exc:
        if exc.status in (401, 403):
            return {"valid": False, "user": {}, "error": str(exc)}
        raise
    if not isinstance(payload, Mapping):
        raise NexusError("N 网用户信息格式异常")
    return {
        "valid": True,
        "user": {
            "user_id": max(0, _safe_int(payload.get("user_id"), 0)),
            "name": _clean_text(payload.get("name"), 100),
            "profile_url": _safe_web_url(payload.get("profile_url")),
            "is_premium": bool(payload.get("is_premium")),
            "is_supporter": bool(payload.get("is_supporter")),
        },
        "error": "",
    }


# ---------------------------------------------------------------------------
# 游戏列表 / 标题匹配
# ---------------------------------------------------------------------------


_GAMES_CACHE: Dict[str, Any] = {"items": [], "expires_at": 0.0}
"""进程内游戏列表缓存（``items`` 为归一化副本，``expires_at`` 为 monotonic 时间）。"""


def clear_cache() -> None:
    """清空进程内游戏列表缓存（测试 / 手动刷新 / 切换 API Key 用）。"""
    _GAMES_CACHE["items"] = []
    _GAMES_CACHE["expires_at"] = 0.0


def cached_games_count() -> int:
    """当前缓存里的游戏数量（0 表示尚未拉取，不触发网络）。"""
    items = _GAMES_CACHE.get("items") or []
    return len(items) if isinstance(items, list) else 0


def cached_game(game_domain: Any) -> Dict[str, Any]:
    """按 domain 从缓存取游戏（未命中返回空 dict，不触发网络）。"""
    try:
        domain = normalize_game_domain(game_domain)
    except NexusError:
        return {}
    for item in _GAMES_CACHE.get("items") or []:
        if isinstance(item, Mapping) and item.get("domain_name") == domain:
            return dict(item)
    return {}


def _cache_is_fresh(now: Optional[float] = None) -> bool:
    expires_at = float(_GAMES_CACHE.get("expires_at") or 0.0)
    current = time.monotonic() if now is None else float(now)
    return bool(_GAMES_CACHE.get("items")) and current < expires_at


def _normalize_game(raw: Mapping[str, Any]) -> Dict[str, Any]:
    domain = str(
        raw.get("domain_name") or raw.get("domain") or raw.get("game_domain") or ""
    ).strip().lower()
    if not _GAME_DOMAIN_RE.match(domain):
        return {}
    name = _clean_text(raw.get("name") or raw.get("game_name"), 200) or domain
    return {
        "domain_name": domain,
        "name": name,
        "genre": _clean_text(raw.get("genre"), 100),
        "file_count": max(0, _safe_int(raw.get("file_count") or raw.get("mods"), 0)),
        "downloads": max(0, _safe_int(raw.get("downloads"), 0)),
        "icon": _safe_download_url(raw.get("icon_url") or raw.get("picture_url")),
        "game_url": nexus_game_page_url(domain),
    }


def _games_payload_items(payload: Any) -> List[Any]:
    """兼容 ``games.json`` 的数组与 ``{"games": [...]}`` 两种形状。"""
    if isinstance(payload, list):
        return payload
    if isinstance(payload, Mapping):
        for key in ("games", "items", "results", "data"):
            value = payload.get(key)
            if isinstance(value, list):
                return value
        # 最后一搏：dict 的值都是游戏对象（按 domain 键）。
        values = [value for value in payload.values() if isinstance(value, Mapping)]
        if values and all(value.get("domain_name") for value in values):
            return values
    return []


async def fetch_games(api_key: str, *, force: bool = False) -> List[Dict[str, Any]]:
    """拉取 N 网游戏列表（进程内缓存 :data:`GAMES_CACHE_TTL_SECONDS` 秒）。"""
    key = normalize_api_key(api_key)
    if not force and _cache_is_fresh():
        return [dict(item) for item in _GAMES_CACHE.get("items") or []]
    payload = await _request_json(_build_api_url("/v1/games.json"), key)
    raw_items = _games_payload_items(payload)
    if not raw_items:
        raise NexusError("N 网游戏列表格式异常")
    items: List[Dict[str, Any]] = []
    seen = set()
    for raw in raw_items:
        if not isinstance(raw, Mapping):
            continue
        item = _normalize_game(raw)
        domain = item.get("domain_name") or ""
        if not domain or domain in seen:
            continue
        seen.add(domain)
        items.append(item)
        if len(items) >= MAX_GAMES:
            break
    items.sort(key=lambda entry: str(entry.get("name") or "").casefold())
    _GAMES_CACHE["items"] = [dict(item) for item in items]
    _GAMES_CACHE["expires_at"] = time.monotonic() + max(1, int(GAMES_CACHE_TTL_SECONDS))
    return [dict(item) for item in items]


def _ascii_key(value: Any) -> str:
    """标题 / 名称归一化：去重音、小写、只保留 ASCII 字母数字。"""
    text = unicodedata.normalize("NFKD", str(value or ""))
    text = text.encode("ascii", "ignore").decode("ascii").lower()
    return re.sub(r"[^a-z0-9]+", "", text)


def _loose_key(value: Any) -> str:
    """宽松归一化：小写、去掉空白与常见标点，保留 CJK（用于中英混合标题）。"""
    text = unicodedata.normalize("NFKC", str(value or "")).strip().lower()
    return re.sub(r"[\s\-_:'\".,!?()\[\]{}，。！？、：；（）【】《》/\\|]+", "", text)


def _title_variants(title: Any) -> Tuple[List[str], List[str]]:
    """游戏标题 -> (ASCII 变体, 宽松变体)；``中文/English`` 形式会拆出英文部分。"""
    raw = _clean_text(title, MAX_GAME_TITLE_LENGTH)
    if not raw:
        return [], []
    parts = [raw]
    for part in re.split(r"[/|｜\n]+", raw):
        text = part.strip()
        if text and text != raw:
            parts.append(text)
    ascii_variants: List[str] = []
    loose_variants: List[str] = []
    for part in parts:
        key = _ascii_key(part)
        if key and key not in ascii_variants:
            ascii_variants.append(key)
        loose = _loose_key(part)
        if loose and loose not in loose_variants:
            loose_variants.append(loose)
    return ascii_variants, loose_variants


def _title_tokens(ascii_variants: Sequence[str]) -> set:
    tokens = set()
    for variant in ascii_variants:
        tokens.update(re.findall(r"[a-z0-9]+", variant))
    return tokens


def _score_game(
    game: Mapping[str, Any],
    ascii_variants: Sequence[str],
    loose_variants: Sequence[str],
    title_tokens: set,
) -> Tuple[int, str]:
    """给单个游戏打分，返回 ``(score, match_type)``；0 表示不匹配。"""
    domain = str(game.get("domain_name") or "")
    name = str(game.get("name") or "")
    domain_ascii = _ascii_key(domain)
    name_ascii = _ascii_key(name)
    domain_loose = _loose_key(domain)
    name_loose = _loose_key(name)

    for variant in ascii_variants:
        if not variant:
            continue
        if variant == domain_ascii or variant == name_ascii:
            return 100, "exact"
    for variant in loose_variants:
        if not variant:
            continue
        if variant == domain_loose or variant == name_loose:
            return 100, "exact"

    score = 0
    kind = ""
    # 游戏名 / 域名出现在标题里（``Hades II (Early Access)`` 之类）。
    for variant in ascii_variants:
        if not variant:
            continue
        for candidate in (name_ascii, domain_ascii):
            if len(candidate) >= 6 and candidate in variant:
                value = 80 if candidate == name_ascii else 75
                if value > score:
                    score, kind = value, "contains"
    # 标题出现在游戏名里（``Skyrim`` -> ``The Elder Scrolls V: Skyrim``）。
    for variant in ascii_variants:
        if len(variant) >= 5 and variant in name_ascii:
            if 70 > score:
                score, kind = 70, "contains"
    if score:
        return score, kind

    # token 兜底：游戏名里的实词全部出现在标题 token 里（允许附加平台 / 版本词）。
    game_tokens = {
        token
        for token in re.findall(r"[a-z0-9]+", name_ascii)
        if len(token) >= 3 and token not in _MATCH_TOKEN_STOPWORDS
    }
    if len(game_tokens) >= 2 and title_tokens and game_tokens <= title_tokens:
        return 60, "tokens"
    return 0, ""


def match_games(title: Any, games: Sequence[Mapping[str, Any]]) -> Dict[str, Any]:
    """按标题匹配游戏，返回 ``{"match": {...}|{}, "candidates": [...], "fallback_all": bool}``。

    匹配顺序：规范化精确匹配 → 游戏名 / 域名包含在标题中 → 标题包含在游戏名中
    → token 全包含兜底。匹配不到时返回得分候选；一个候选都没有时回退返回
    按名称排序的前 :data:`MAX_GAME_FALLBACK_CANDIDATES` 个游戏，方便 UI 手动选择。
    """
    ascii_variants, loose_variants = _title_variants(title)
    if not ascii_variants and not loose_variants:
        return {"match": {}, "candidates": [], "fallback_all": False}
    title_tokens = _title_tokens(ascii_variants)
    scored: List[Tuple[int, str, Dict[str, Any]]] = []
    best: Dict[str, Any] = {}
    best_score = 0
    for game in games or []:
        if not isinstance(game, Mapping):
            continue
        item = dict(game)
        score, kind = _score_game(item, ascii_variants, loose_variants, title_tokens)
        if score <= 0:
            continue
        candidate = dict(item)
        candidate["score"] = score
        candidate["match_type"] = kind
        scored.append((score, kind, candidate))
        if score > best_score:
            best_score = score
            best = candidate
    scored.sort(key=lambda entry: (-entry[0], str(entry[2].get("name") or "").casefold()))
    candidates = [dict(entry[2]) for entry in scored[:MAX_CANDIDATE_GAMES]]
    if best_score >= 60:
        match = dict(best)
        match.pop("score", None)
        match.pop("match_type", None)
        return {"match": match, "candidates": candidates, "fallback_all": False}
    if candidates:
        return {"match": {}, "candidates": candidates, "fallback_all": False}
    fallback = [
        dict(game)
        for game in sorted(
            (item for item in (games or []) if isinstance(item, Mapping)),
            key=lambda entry: str(entry.get("name") or "").casefold(),
        )[:MAX_GAME_FALLBACK_CANDIDATES]
    ]
    return {"match": {}, "candidates": fallback, "fallback_all": True}


async def search_games(title: Any, api_key: str) -> Dict[str, Any]:
    """按游戏标题匹配 N 网游戏（自动拉取 / 命中游戏列表缓存）。

    返回 ``{title, match, candidates, fallback_all, games_count, search_url}``。
    """
    key = normalize_api_key(api_key)
    raw_title = _clean_text(title, MAX_GAME_TITLE_LENGTH)
    if not raw_title:
        raise NexusError("游戏标题为空，无法匹配 N 网游戏")
    games = await fetch_games(key)
    matched = match_games(raw_title, games)
    return {
        "title": raw_title,
        "match": matched.get("match") or {},
        "candidates": list(matched.get("candidates") or []),
        "fallback_all": bool(matched.get("fallback_all")),
        "games_count": len(games),
        "search_url": game_search_url(raw_title),
    }


# ---------------------------------------------------------------------------
# 列表归一化
# ---------------------------------------------------------------------------


def _normalize_list_entry(
    raw: Mapping[str, Any], game_domain: str, mode: str
) -> Dict[str, Any]:
    mod_id = max(0, _safe_int(raw.get("mod_id") or raw.get("modId"), 0))
    if mod_id <= 0:
        return {}
    name = _clean_text(raw.get("name"), 200)
    page_url = _safe_web_url(raw.get("mod_page_url") or raw.get("page_url"))
    if not page_url:
        page_url = nexus_mod_page_url(game_domain, mod_id)
    picture = _safe_download_url(raw.get("picture_url") or raw.get("image_url"))
    latest_file_update = _time_value(raw.get("latest_file_update"))
    latest_mod_activity = _time_value(raw.get("latest_mod_activity"))
    updated = _time_value(raw.get("updated_time")) or latest_mod_activity or latest_file_update
    return {
        "mod_id": mod_id,
        "game_domain": game_domain,
        "name": name,
        "summary": _plain_text(raw.get("summary"), 500),
        "author": _clean_text(raw.get("author") or raw.get("uploaded_by"), 100),
        "version": _clean_text(raw.get("version"), 64),
        "picture_url": picture,
        "page_url": page_url,
        "downloads": max(0, _safe_int(raw.get("mod_downloads") or raw.get("downloads"), 0)),
        "updated": updated,
        "latest_file_update": latest_file_update,
        "latest_mod_activity": latest_mod_activity,
        "adult_content": bool(raw.get("adult_content")),
        "mode": mode,
        "needs_detail": not bool(name),
    }


def _listing_payload(
    mode: str,
    game_domain: str,
    page: int,
    page_size: int,
    results: List[Dict[str, Any]],
    *,
    next_page: Optional[int],
    warnings: Optional[List[str]] = None,
    fallback: str = "",
) -> Dict[str, Any]:
    return {
        "mode": mode,
        "game_domain": game_domain,
        "page": page,
        "page_size": page_size,
        "results": results,
        "next": next_page,
        "total": None,
        "warnings": list(warnings or []),
        "fallback": fallback,
    }


async def list_latest(
    api_key: str, game_domain: str, *, page: Any = 1, count: Any = PAGE_SIZE
) -> Dict[str, Any]:
    """最新发布（``latest_added.json``，支持服务端分页）。"""
    key = normalize_api_key(api_key)
    domain = normalize_game_domain(game_domain)
    page_value = normalize_page(page)
    count_value = normalize_count(count)
    url = _build_api_url(
        f"/v1/games/{domain}/mods/latest_added.json",
        {"count": count_value, "page": page_value},
    )
    payload = await _request_json(url, key)
    if not isinstance(payload, list):
        raise NexusError("N 网最新 Mod 列表格式异常")
    results = [
        item
        for item in (
            _normalize_list_entry(raw, domain, "latest")
            for raw in payload
            if isinstance(raw, Mapping)
        )
        if item
    ]
    next_page = page_value + 1 if len(results) >= count_value else None
    return _listing_payload("latest", domain, page_value, count_value, results, next_page=next_page)


async def list_trending(
    api_key: str, game_domain: str, *, page: Any = 1, count: Any = PAGE_SIZE
) -> Dict[str, Any]:
    """热门（``trending.json``）；接口不存在 / 不可用时回退最新发布并给出告警。"""
    key = normalize_api_key(api_key)
    domain = normalize_game_domain(game_domain)
    page_value = normalize_page(page)
    count_value = normalize_count(count)
    url = _build_api_url(
        f"/v1/games/{domain}/mods/trending.json",
        {"count": count_value, "page": page_value},
    )
    try:
        payload = await _request_json(url, key)
    except NexusAuthError:
        raise
    except NexusError as exc:
        if exc.status in {403, 404, 405, 410, 501}:
            fallback = await list_latest(key, domain, page=page_value, count=count_value)
            fallback["mode"] = "trending"
            fallback["fallback"] = "latest"
            fallback["warnings"] = [
                "N 网热门接口不可用，已回退到最新发布",
                *(fallback.get("warnings") or []),
            ]
            return fallback
        raise
    if not isinstance(payload, list):
        raise NexusError("N 网热门 Mod 列表格式异常")
    results = [
        item
        for item in (
            _normalize_list_entry(raw, domain, "trending")
            for raw in payload
            if isinstance(raw, Mapping)
        )
        if item
    ]
    next_page = page_value + 1 if len(results) >= count_value else None
    return _listing_payload(
        "trending", domain, page_value, count_value, results, next_page=next_page
    )


async def list_updated(
    api_key: str,
    game_domain: str,
    *,
    period: Any = "1w",
    limit: Any = MAX_UPDATED_ENTRIES,
) -> Dict[str, Any]:
    """最近更新（``updated.json``，返回 ``mod_id`` + 更新时间，需要调用方补全详情）。

    接口一次返回整个周期内的所有 Mod，这里限制最多 :data:`MAX_UPDATED_ENTRIES`
    条并按最近活动时间倒序；分页由调用方在本地切片。
    """
    key = normalize_api_key(api_key)
    domain = normalize_game_domain(game_domain)
    period_value = normalize_period(period)
    try:
        limit_value = int(limit)
    except (TypeError, ValueError):
        limit_value = MAX_UPDATED_ENTRIES
    limit_value = max(1, min(MAX_UPDATED_ENTRIES, limit_value))
    url = _build_api_url(
        f"/v1/games/{domain}/mods/updated.json", {"period": period_value}
    )
    payload = await _request_json(url, key)
    if not isinstance(payload, list):
        raise NexusError("N 网最近更新列表格式异常")
    entries: List[Dict[str, Any]] = []
    seen = set()
    for raw in payload:
        if not isinstance(raw, Mapping):
            continue
        mod_id = max(0, _safe_int(raw.get("mod_id"), 0))
        if mod_id <= 0 or mod_id in seen:
            continue
        seen.add(mod_id)
        entries.append(
            {
                "mod_id": mod_id,
                "game_domain": domain,
                "latest_file_update": _time_value(raw.get("latest_file_update")),
                "latest_mod_activity": _time_value(raw.get("latest_mod_activity")),
                "updated": _time_value(raw.get("latest_mod_activity"))
                or _time_value(raw.get("latest_file_update")),
                "name": "",
                "summary": "",
                "author": "",
                "version": "",
                "picture_url": "",
                "page_url": nexus_mod_page_url(domain, mod_id),
                "downloads": 0,
                "adult_content": False,
                "mode": "updated",
                "needs_detail": True,
            }
        )
        if len(entries) >= limit_value:
            break
    entries.sort(
        key=lambda entry: _time_sort_key(entry.get("latest_mod_activity"))
        or _time_sort_key(entry.get("latest_file_update")),
        reverse=True,
    )
    return {
        "mode": "updated",
        "game_domain": domain,
        "period": period_value,
        "page_size": PAGE_SIZE,
        "results": entries,
        "total": len(entries),
        "warnings": [],
        "fallback": "",
    }


# ---------------------------------------------------------------------------
# 详情 / 文件 / 下载直链
# ---------------------------------------------------------------------------


def _normalize_detail(raw: Mapping[str, Any], game_domain: str) -> Dict[str, Any]:
    mod_id = max(0, _safe_int(raw.get("mod_id") or raw.get("id"), 0))
    if mod_id <= 0:
        raise NexusError("N 网 Mod 详情缺少 Mod ID")
    page_url = _safe_web_url(
        raw.get("mod_page_url") or raw.get("page_url") or raw.get("nexus_url")
    )
    if not page_url:
        page_url = nexus_mod_page_url(game_domain, mod_id)
    return {
        "mod_id": mod_id,
        "game_domain": game_domain,
        "name": _clean_text(raw.get("name"), 200),
        "summary": _plain_text(raw.get("summary"), 600),
        "description": _plain_text(
            raw.get("description") or raw.get("description_raw"),
            MAX_DESCRIPTION_LENGTH,
        ),
        "author": _clean_text(raw.get("author"), 100),
        "uploaded_by": _clean_text(raw.get("uploaded_by"), 100),
        "version": _clean_text(raw.get("version"), 64),
        "updated_time": _time_value(raw.get("updated_time")),
        "latest_file_update": _time_value(raw.get("latest_file_update")),
        "created_time": _time_value(raw.get("created_time")),
        "adult_content": bool(raw.get("adult_content")),
        "page_url": page_url,
        "picture_url": _safe_download_url(
            raw.get("picture_url") or raw.get("image_url")
        ),
        "downloads": max(0, _safe_int(raw.get("mod_downloads") or raw.get("downloads"), 0)),
        "unique_downloads": max(0, _safe_int(raw.get("mod_unique_downloads"), 0)),
        "endorsements": max(0, _safe_int(raw.get("mod_endorsements"), 0)),
        "category": _clean_text(raw.get("category_name") or raw.get("category"), 100),
        "file_count": max(0, _safe_int(raw.get("file_count"), 0)),
    }


async def get_mod(api_key: str, game_domain: str, mod_id: Any) -> Dict[str, Any]:
    """读取 Mod 详情（描述已转纯文本，页面 / 图片地址已做 SSRF 校验）。"""
    key = normalize_api_key(api_key)
    domain = normalize_game_domain(game_domain)
    mid = normalize_mod_id(mod_id)
    payload = await _request_json(
        _build_api_url(f"/v1/games/{domain}/mods/{mid}.json"), key
    )
    if not isinstance(payload, Mapping):
        raise NexusError("N 网 Mod 详情格式异常")
    detail = _normalize_detail(payload, domain)
    # 接口回填的 mod_id 与请求不一致时以请求为准（防御异常数据串号）。
    detail["mod_id"] = mid
    return detail


def _looks_like_archive(filename: str) -> bool:
    name = str(filename or "").strip().lower()
    return bool(name) and any(name.endswith(suffix) for suffix in _ARCHIVE_SUFFIXES)


def _file_is_old(category_name: str) -> bool:
    text = str(category_name or "").strip().upper()
    return text in _FILE_CATEGORY_OLD or "OLD" in text or "ARCHIVED" in text


def _file_is_optional(category_name: str) -> bool:
    return str(category_name or "").strip().upper() in _FILE_CATEGORY_OPTIONAL


def _normalize_file(raw: Mapping[str, Any]) -> Dict[str, Any]:
    file_id = max(0, _safe_int(raw.get("file_id") or raw.get("id"), 0))
    if file_id <= 0:
        return {}
    filename = _clean_text(raw.get("file_name") or raw.get("name"), 200)
    category = _clean_text(raw.get("category_name") or raw.get("category"), 100)
    return {
        "file_id": file_id,
        "file_name": filename or f"nexus-{file_id}.zip",
        "category_name": category,
        "file_size": max(0, _safe_int(raw.get("file_size") or raw.get("size"), 0)),
        "uploaded_time": _time_value(raw.get("uploaded_time")),
        "mod_version": _clean_text(raw.get("mod_version") or raw.get("version"), 64),
        "description": _plain_text(raw.get("description"), 500),
        "is_primary": bool(raw.get("is_primary")),
        "is_main": str(category).strip().upper() == "MAIN",
        "is_old": _file_is_old(category),
        "is_optional": _file_is_optional(category),
        "archive": _looks_like_archive(filename),
    }


def _select_file(files: Sequence[Mapping[str, Any]]) -> Dict[str, Any]:
    """自动挑选可安装文件：主文件 → 非旧版本压缩包 → 其它。"""
    candidates = [dict(item) for item in files if isinstance(item, Mapping)]
    if not candidates:
        return {}
    for predicate in (
        lambda item: item.get("is_primary") and item.get("archive") and not item.get("is_old"),
        lambda item: item.get("is_main") and item.get("archive") and not item.get("is_old"),
        lambda item: item.get("archive") and not item.get("is_old"),
        lambda item: not item.get("is_old"),
    ):
        for item in candidates:
            if predicate(item):
                return item
    return candidates[0]


async def get_files(api_key: str, game_domain: str, mod_id: Any) -> List[Dict[str, Any]]:
    """读取 Mod 文件列表（最多 :data:`MAX_FILES` 条，保留接口顺序）。"""
    key = normalize_api_key(api_key)
    domain = normalize_game_domain(game_domain)
    mid = normalize_mod_id(mod_id)
    payload = await _request_json(
        _build_api_url(f"/v1/games/{domain}/mods/{mid}/files.json"), key
    )
    raw_files: List[Any]
    if isinstance(payload, Mapping):
        raw_files = list(payload.get("files") or [])
    elif isinstance(payload, list):
        raw_files = payload
    else:
        raise NexusError("N 网文件列表格式异常")
    files: List[Dict[str, Any]] = []
    for raw in raw_files:
        if not isinstance(raw, Mapping):
            continue
        item = _normalize_file(raw)
        if not item:
            continue
        files.append(item)
        if len(files) >= MAX_FILES:
            break
    return files


async def resolve_download(
    api_key: str,
    game_domain: str,
    mod_id: Any,
    file_id: Any = None,
) -> Dict[str, Any]:
    """解析 Mod 文件下载直链。

    - ``file_id`` 为空时自动挑选主文件 / 非旧版本压缩包（需要先拉文件列表）；
    - 非 Premium 账号调用 ``download_link.json`` 会得到 403 → 抛
      :class:`NexusPremiumRequired`（``needs_premium=True`` + ``page_url``）；
    - 接口返回的直链只接受 ``*.nexusmods.com`` / ``*.nexus-cdn.com``。
    """
    key = normalize_api_key(api_key)
    domain = normalize_game_domain(game_domain)
    mid = normalize_mod_id(mod_id)
    requested_file_id = normalize_file_id(file_id)
    page_url = nexus_mod_page_url(domain, mid)

    selected: Dict[str, Any] = {}
    if requested_file_id:
        files = await get_files(key, domain, mid)
        for item in files:
            if int(item.get("file_id") or 0) == requested_file_id:
                selected = dict(item)
                break
        if not selected:
            raise NexusError("N 网 Mod 中不存在该文件")
    else:
        files = await get_files(key, domain, mid)
        selected = _select_file(files)
        if not selected:
            raise NexusError("该 Mod 没有可下载的文件")
    fid = int(selected.get("file_id") or 0)

    url = _build_api_url(
        f"/v1/games/{domain}/mods/{mid}/files/{fid}/download_link.json"
    )
    try:
        payload = await _request_json(url, key)
    except NexusAuthError:
        raise
    except NexusError as exc:
        if exc.status == 403:
            raise NexusPremiumRequired(
                "该文件需要 N 网 Premium 才能获取直链下载；请打开 N 网页面手动下载，"
                "或改用 Premium 账号的 API Key",
                page_url=page_url,
            ) from exc
        raise
    links: List[Any] = []
    if isinstance(payload, list):
        links = payload
    elif isinstance(payload, Mapping):
        value = payload.get("links") or payload.get("download_links") or []
        if isinstance(value, list):
            links = value
    download_url = ""
    link_name = ""
    for link in links:
        if not isinstance(link, Mapping):
            continue
        uri = _safe_download_url(link.get("URI") or link.get("uri") or link.get("url"))
        if uri:
            download_url = uri
            link_name = _clean_text(link.get("name") or link.get("short_name"), 200)
            break
    if not download_url:
        raise NexusError("N 网未返回可用的下载直链（可能无权限或链接域名不受信任）")
    filename = (
        link_name
        or str(selected.get("file_name") or "").strip()
        or f"nexus-{fid}.zip"
    )
    return {
        "source": "nexus",
        "game_domain": domain,
        "mod_id": mid,
        "page_url": page_url,
        "file_id": fid,
        "filename": filename,
        "size_bytes": max(0, _safe_int(selected.get("file_size"), 0)),
        "category_name": str(selected.get("category_name") or ""),
        "uploaded_time": selected.get("uploaded_time") or 0,
        "download_url": download_url,
        "needs_premium": False,
        "warnings": [],
    }
