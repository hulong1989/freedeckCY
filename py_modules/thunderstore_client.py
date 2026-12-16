"""Thunderstore Mod 市场客户端（纯 async + aiohttp，只访问 thunderstore.io）。

用途：给 QAM「Mod」页的 Thunderstore 市场弹窗提供后端能力：

- :func:`list_communities`：社区列表（分页拉全 + 进程内 TTL 缓存）；
- :func:`find_community`：按游戏标题 / 别名模糊匹配社区；
- :func:`search_mods`：社区内搜索 / 分页浏览 Mod；
- :func:`get_mod`：包详情 + latest；
- :func:`get_mod_version`：指定版本的详情（含该版本 ``dependencies``）；
- :func:`list_versions`：版本列表；
- :func:`resolve_install`：解析某个版本的下载直链与文件名（latest 时附带依赖）。

安全与稳定性约束：

- **只允许 thunderstore.io**：所有 API 请求必须解析成 ``https://thunderstore.io/...``；
  接口返回的下载直链只接受 ``thunderstore.io`` 及其子域（如 CDN），其余一律
  丢弃并回退到规范下载地址，杜绝 SSRF；
- 只使用 JSON API，不抓 HTML；不携带任何 token（该 API 无需鉴权，也不会泄露
  Cookie / 密钥）；
- 统一 UA、总超时 / socket 超时、429 / 5xx 指数退避重试、分页与页码上限；
- 所有可展示错误统一抛 :class:`ThunderstoreError`，消息为中文、可直接进 toast。
"""

from __future__ import annotations

import asyncio
import re
import time
import unicodedata
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple
from urllib.parse import parse_qs, urlencode, urlsplit, urlunsplit

import aiohttp

from tianyi_client import build_tls_context

__all__ = [
    "ThunderstoreError",
    "list_communities",
    "find_community",
    "search_mods",
    "get_mod",
    "get_mod_version",
    "list_versions",
    "resolve_install",
    "clear_cache",
    "community_page_url",
]

# ---------------------------------------------------------------------------
# 常量
# ---------------------------------------------------------------------------

API_BASE = "https://thunderstore.io"
"""Thunderstore 主站（API 与下载页同域）。"""

SITE_HOST = "thunderstore.io"
"""唯一允许访问的站点主机名。"""

API_COMMUNITIES_PATH = "/api/experimental/community/"
API_PACKAGE_DETAIL_TEMPLATE = "/api/experimental/package/{namespace}/{name}/"
API_PACKAGE_VERSION_TEMPLATE = "/api/experimental/package/{namespace}/{name}/{version}/"
"""指定版本详情：版本级 dependencies 的可靠来源（experimental 版本接口）。"""
API_LISTING_TEMPLATE = "/api/cyberstorm/listing/{community}/"
API_VERSIONS_TEMPLATE = "/api/cyberstorm/package/{namespace}/{name}/versions/"

DOWNLOAD_URL_TEMPLATE = "https://thunderstore.io/package/download/{namespace}/{name}/{version}/"
"""接口未给 ``download_url`` 时的规范下载地址。"""

PACKAGE_PAGE_TEMPLATE = "https://thunderstore.io/package/{namespace}/{name}/"
"""旧版包页面（当前 Thunderstore 详情接口的 ``package_url`` 仍是该形式）。"""

COMMUNITY_PAGE_TEMPLATE = "https://thunderstore.io/c/{community}/p/{namespace}/{name}/"
"""社区内包页面（新站页面）。"""

DOWNLOAD_HOST_SUFFIX = ".thunderstore.io"
"""下载直链允许的 CDN 子域后缀。"""

USER_AGENT = "freedeckCY-thunderstore-client/1.0 (+https://github.com/hulong1989/freedeckCY)"
"""固定 User-Agent：Thunderstore 对无 UA / 爬虫 UA 可能返回 403。"""

ACCEPT_HEADER = "application/json"

REQUEST_TIMEOUT_TOTAL_SECONDS = 20
"""单次 HTTP 请求总超时（含重试前的等待在调用方之外）。"""

REQUEST_TIMEOUT_SOCK_SECONDS = 10
"""连接 / 读取 socket 超时。"""

MAX_RETRIES = 2
"""429 / 5xx / 网络错误的最大重试次数（首次请求 + 2 次重试 = 3 次尝试）。"""

RETRY_BASE_DELAY_SECONDS = 0.5
"""指数退避基数（秒）；测试可 monkeypatch 为 0。"""

RETRY_MAX_DELAY_SECONDS = 4.0
"""单次重试等待上限（秒）。"""

COMMUNITY_CACHE_TTL_SECONDS = 3600
"""社区列表进程内缓存 TTL（秒）。"""

MAX_COMMUNITY_PAGES = 20
"""社区列表最多翻页数（防止接口异常时无限翻页）。"""

MAX_COMMUNITIES = 2000
"""社区列表最多保留条数。"""

MAX_SEARCH_PAGE = 100
"""搜索页码上限（防止构造超大 page 请求）。"""

SEARCH_PAGE_SIZE = 20
"""cyberstorm listing 每页固定 20 条；``page_size`` 仅做归一化展示。"""

MAX_QUERY_LENGTH = 100
"""搜索词最大长度。"""

MAX_COMPONENT_LENGTH = 64
"""community / namespace / name / version 组件最大长度。"""

_SAFE_COMPONENT_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$")
_CONTROL_CHAR_RE = re.compile(r"[\x00-\x1f\x7f]")

# 中文 / 常见英文别名 -> Thunderstore community identifier（只在社区列表里存在时生效）。
COMMUNITY_ALIASES: Dict[str, str] = {
    # 英文别名（大小写 / 空格 / 标点归一化后）
    "riskofrain2": "riskofrain2",
    "riskofrain": "riskofrain2",
    "lethalcompany": "lethal-company",
    "vrising": "v-rising",
    "contentwarning": "content-warning",
    "sonsoftheforest": "sons-of-the-forest",
    "palworld": "palworld",
    "theplanetcrafter": "the-planet-crafter",
    "subnauticalbelowzero": "subnautica-below-zero",
    "hadesii": "hades-ii",
    "hades2": "hades-ii",
    # 中文常用名
    "雨中冒险2": "riskofrain2",
    "雨中冒险": "riskofrain2",
    "致命公司": "lethal-company",
    "夜族崛起": "v-rising",
    "英灵神殿": "valheim",
    "哈迪斯2": "hades-ii",
    "哈迪斯ii": "hades-ii",
    "深海迷航": "subnautica",
    "深海迷航零度之下": "subnautica-below-zero",
    "森林之子": "sons-of-the-forest",
    "幻兽帕鲁": "palworld",
    "内容警告": "content-warning",
    "星球工匠": "the-planet-crafter",
    "杀戮尖塔": "slay-the-spire",
    "星露谷物语": "stardew-valley",
    "泰拉瑞亚": "tmodloader",
    "环世界": "rimworld",
    "饥荒联机版": "dont-starve-together",
    "饥荒": "dont-starve-together",
    "恐鬼症": "phasmophobia",
    "博德之门3": "baldurs-gate-3",
    "上古卷轴5": "skyrim",
}


# ---------------------------------------------------------------------------
# 异常
# ---------------------------------------------------------------------------


class ThunderstoreError(RuntimeError):
    """Thunderstore 统一错误；消息为可展示中文，不包含任何凭据。"""

    def __init__(self, message: str, *, status: int = 0) -> None:
        text = str(message or "").strip() or "Thunderstore 请求失败"
        super().__init__(text)
        self.status = int(status or 0)

    def __str__(self) -> str:  # pragma: no cover - RuntimeError 默认行为即可
        return str(self.args[0]) if self.args else "Thunderstore 请求失败"


class _RetryableError(ThunderstoreError):
    """内部使用：可重试错误（429 / 5xx / 网络异常）。"""


# ---------------------------------------------------------------------------
# 参数校验 / 规范化
# ---------------------------------------------------------------------------


def _normalize_component(value: Any, label: str) -> str:
    """校验 Thunderstore 路径组件（community / namespace / name / version）。"""
    text = str(value or "").strip()
    if not text:
        raise ThunderstoreError(f"缺少 Thunderstore {label}")
    if len(text) > MAX_COMPONENT_LENGTH:
        raise ThunderstoreError(f"Thunderstore {label} 过长（最多 {MAX_COMPONENT_LENGTH} 字符）")
    if _CONTROL_CHAR_RE.search(text):
        raise ThunderstoreError(f"Thunderstore {label} 含控制字符")
    if not _SAFE_COMPONENT_RE.match(text) or ".." in text:
        raise ThunderstoreError(f"Thunderstore {label} 不合法：{text[:32]}")
    return text


def _normalize_community(value: Any) -> str:
    return _normalize_component(value, "社区标识")


def _normalize_package(value: Any, label: str) -> str:
    return _normalize_component(value, label)


def _normalize_version(value: Any, *, allow_empty: bool = False) -> str:
    text = str(value or "").strip()
    if not text and allow_empty:
        return ""
    return _normalize_component(text, "版本号")


def _normalize_query(value: Any) -> str:
    text = str(value or "").strip()
    if len(text) > MAX_QUERY_LENGTH:
        text = text[:MAX_QUERY_LENGTH]
    return _CONTROL_CHAR_RE.sub(" ", text)


def _normalize_page(value: Any) -> int:
    """页码归一化：非法值回落到 1，上限 :data:`MAX_SEARCH_PAGE`。"""
    try:
        page = int(value)
    except (TypeError, ValueError):
        page = 1
    if page < 1:
        page = 1
    if page > MAX_SEARCH_PAGE:
        raise ThunderstoreError(f"页码超出上限（最多 {MAX_SEARCH_PAGE} 页）")
    return page


def _normalize_page_size(value: Any) -> int:
    """cyberstorm listing 固定每页 20；这里只做范围归一化（展示用）。"""
    try:
        size = int(value)
    except (TypeError, ValueError):
        size = SEARCH_PAGE_SIZE
    return max(1, min(SEARCH_PAGE_SIZE, size))


def _safe_int(value: Any, default: int = 0) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return int(default)


def _ascii_key(value: Any) -> str:
    """标题 / 名称归一化：去重音、小写、只保留 ASCII 字母数字。"""
    text = unicodedata.normalize("NFKD", str(value or ""))
    text = text.encode("ascii", "ignore").decode("ascii").lower()
    return re.sub(r"[^a-z0-9]+", "", text)


def _loose_key(value: Any) -> str:
    """宽松归一化：小写、去掉空白与常见标点，保留 CJK（用于别名表）。"""
    text = unicodedata.normalize("NFKC", str(value or "")).strip().lower()
    return re.sub(r"[\s\-_:'\".,!?()\[\]{}，。！？、：；（）【】《》/\\|]+", "", text)


def _title_ascii_variants(game_title: Any) -> List[str]:
    """游戏标题 -> 若干 ASCII 归一化候选（含 ``中文/英文`` 形式的英文部分）。"""
    raw = str(game_title or "").strip()
    if not raw:
        return []
    parts = [raw]
    for part in re.split(r"[/|｜\n]+", raw):
        if part.strip() and part.strip() != raw:
            parts.append(part.strip())
    variants: List[str] = []
    for part in parts:
        key = _ascii_key(part)
        if key and key not in variants:
            variants.append(key)
    return variants


def _title_loose_variants(game_title: Any) -> List[str]:
    raw = str(game_title or "").strip()
    if not raw:
        return []
    parts = [raw]
    for part in re.split(r"[/|｜\n]+", raw):
        if part.strip() and part.strip() != raw:
            parts.append(part.strip())
    variants: List[str] = []
    for part in parts:
        key = _loose_key(part)
        if key and key not in variants:
            variants.append(key)
    return variants


# ---------------------------------------------------------------------------
# URL / SSRF 校验
# ---------------------------------------------------------------------------


def _validate_host(host: str, *, allow_subdomain: bool = False) -> bool:
    normalized = str(host or "").strip().lower().rstrip(".")
    if not normalized:
        return False
    if normalized == SITE_HOST:
        return True
    return bool(allow_subdomain and normalized.endswith(DOWNLOAD_HOST_SUFFIX))


def _validate_api_url(url: str) -> str:
    """只允许 https://thunderstore.io/api/... 的 API 地址。"""
    raw = str(url or "").strip()
    if not raw:
        raise ThunderstoreError("Thunderstore 请求地址为空")
    parsed = urlsplit(raw)
    if parsed.scheme != "https":
        raise ThunderstoreError("Thunderstore 请求必须使用 https")
    if parsed.username or parsed.password:
        raise ThunderstoreError("Thunderstore 请求地址不合法")
    try:
        port = parsed.port
    except ValueError as exc:
        raise ThunderstoreError("Thunderstore 请求地址不合法") from exc
    if port not in (None, 443):
        raise ThunderstoreError("Thunderstore 请求端口不合法")
    if not _validate_host(parsed.hostname or ""):
        raise ThunderstoreError("Thunderstore 请求地址不受信任")
    if not parsed.path.startswith("/api/"):
        raise ThunderstoreError("Thunderstore 请求路径不合法")
    return urlunsplit(("https", SITE_HOST, parsed.path, parsed.query, ""))


def _build_api_url(path: str, params: Optional[Mapping[str, Any]] = None) -> str:
    """拼接并校验 API 地址（参数按标准 urlencode 编码）。"""
    raw_path = str(path or "").strip()
    if not raw_path.startswith("/") or raw_path.startswith("//"):
        raise ThunderstoreError("Thunderstore 请求路径不合法")
    query = ""
    if params:
        pairs = [(str(key), str(value)) for key, value in params.items() if value is not None]
        query = urlencode(pairs)
    target = API_BASE + raw_path + (("?" + query) if query else "")
    return _validate_api_url(target)


def _safe_download_url(value: Any) -> str:
    """校验接口返回的下载直链；不合法返回空串（调用方回退规范地址）。"""
    raw = str(value or "").strip()
    if not raw:
        return ""
    parsed = urlsplit(raw)
    if parsed.scheme != "https":
        return ""
    if parsed.username or parsed.password:
        return ""
    try:
        port = parsed.port
    except ValueError:
        return ""
    if port not in (None, 443):
        return ""
    if not _validate_host(parsed.hostname or "", allow_subdomain=True):
        return ""
    if not parsed.path.startswith("/"):
        return ""
    return urlunsplit(("https", parsed.hostname or "", parsed.path, parsed.query, ""))


def _download_url(namespace: str, name: str, version: str) -> str:
    """规范下载地址（所有组件均已校验，可安全格式化）。"""
    return DOWNLOAD_URL_TEMPLATE.format(namespace=namespace, name=name, version=version)


def _package_page_url(namespace: str, name: str) -> str:
    return PACKAGE_PAGE_TEMPLATE.format(namespace=namespace, name=name)


def community_page_url(community: Any, namespace: Any, name: Any) -> str:
    """构造社区内包页面地址；组件非法时返回空串（不抛异常）。"""
    try:
        safe_community = _normalize_community(community)
        safe_namespace = _normalize_package(namespace, "namespace")
        safe_name = _normalize_package(name, "name")
    except ThunderstoreError:
        return ""
    return COMMUNITY_PAGE_TEMPLATE.format(
        community=safe_community, namespace=safe_namespace, name=safe_name
    )


def _download_filename(namespace: str, name: str, version: str) -> str:
    """Thunderstore 压缩包约定文件名：``<namespace>-<name>-<version>.zip``。"""
    return f"{namespace}-{name}-{version}.zip"


# ---------------------------------------------------------------------------
# HTTP 层（重试 / 错误归一化）
# ---------------------------------------------------------------------------


async def _decode_json(response: Any) -> Any:
    """读取 JSON；解析失败抛不可重试的 ThunderstoreError。"""
    try:
        return await response.json(content_type=None)
    except ThunderstoreError:
        raise
    except Exception as exc:  # json.JSONDecodeError / aiohttp.ContentTypeError 等
        raise ThunderstoreError("Thunderstore 返回了无法解析的数据") from exc


def _http_error_message(status: int) -> str:
    if status == 404:
        return "Thunderstore 资源不存在（404）"
    if status == 429:
        return "Thunderstore 请求过于频繁（429），请稍后重试"
    if status == 403:
        return "Thunderstore 拒绝了请求（403），请稍后重试"
    if 500 <= status < 600:
        return f"Thunderstore 服务暂时不可用（{status}），请稍后重试"
    if 400 <= status < 500:
        return f"Thunderstore 请求失败（HTTP {status}）"
    return f"Thunderstore 返回了异常状态（HTTP {status}）"


def _retry_delay(attempt: int) -> float:
    delay = RETRY_BASE_DELAY_SECONDS * (2 ** max(0, attempt))
    return max(0.0, min(float(RETRY_MAX_DELAY_SECONDS), delay))


async def _fetch_once(url: str, *, allow_404: bool = False) -> Any:
    """单次请求；可重试错误转 :class:`_RetryableError`。"""
    target = _validate_api_url(url)
    timeout = aiohttp.ClientTimeout(
        total=REQUEST_TIMEOUT_TOTAL_SECONDS,
        sock_connect=REQUEST_TIMEOUT_SOCK_SECONDS,
        sock_read=REQUEST_TIMEOUT_SOCK_SECONDS,
    )
    headers = {"User-Agent": USER_AGENT, "Accept": ACCEPT_HEADER}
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
                    raise _RetryableError(message, status=status)
                raise ThunderstoreError(message, status=status)
    except ThunderstoreError:
        raise
    except asyncio.TimeoutError as exc:
        raise _RetryableError("连接 Thunderstore 超时，请稍后重试") from exc
    except aiohttp.ClientError as exc:
        raise _RetryableError("无法连接 Thunderstore（网络错误）") from exc
    except OSError as exc:
        raise _RetryableError("无法连接 Thunderstore（网络错误）") from exc


async def _request_json(url: str, *, allow_404: bool = False) -> Any:
    """带重试的 JSON GET：429 / 5xx / 网络错误指数退避，其余错误直接抛。"""
    attempts = max(1, MAX_RETRIES + 1)
    last_error: Optional[ThunderstoreError] = None
    for attempt in range(attempts):
        try:
            return await _fetch_once(url, allow_404=allow_404)
        except _RetryableError as exc:
            last_error = exc
            if attempt + 1 >= attempts:
                break
            delay = _retry_delay(attempt)
            if delay > 0:
                await asyncio.sleep(delay)
    assert last_error is not None
    raise last_error


# ---------------------------------------------------------------------------
# 结果归一化
# ---------------------------------------------------------------------------


def _normalize_community_item(raw: Mapping[str, Any]) -> Dict[str, Any]:
    identifier = str(raw.get("identifier") or "").strip()
    name = str(raw.get("name") or "").strip() or identifier
    package_count = None
    for key in ("package_count", "packages_count", "total_packages"):
        if raw.get(key) is not None:
            package_count = max(0, _safe_int(raw.get(key), 0))
            break
    return {
        "identifier": identifier,
        "name": name,
        "package_count": package_count,
    }


def _normalize_listing_item(raw: Mapping[str, Any], community: str) -> Dict[str, Any]:
    namespace = str(raw.get("namespace") or "").strip()
    name = str(raw.get("name") or "").strip()
    community_identifier = str(raw.get("community_identifier") or community or "").strip()
    categories: List[str] = []
    for entry in raw.get("categories") or []:
        if isinstance(entry, Mapping):
            text = str(entry.get("name") or entry.get("slug") or "").strip()
        else:
            text = str(entry or "").strip()
        if text and text not in categories:
            categories.append(text)
    url = ""
    if community_identifier:
        url = community_page_url(community_identifier, namespace, name)
    if not url:
        url = _package_page_url(namespace, name)
    return {
        "namespace": namespace,
        "name": name,
        "full_name": str(raw.get("full_name") or "").strip() or f"{namespace}-{name}",
        "description": str(raw.get("description") or "").strip(),
        "icon": str(raw.get("icon_url") or "").strip(),
        "url": url,
        "downloads": max(0, _safe_int(raw.get("download_count"), 0)),
        "rating": max(0, _safe_int(raw.get("rating_count"), 0)),
        "updated": str(raw.get("last_updated") or "").strip(),
        "deprecated": bool(raw.get("is_deprecated")),
        "nsfw": bool(raw.get("is_nsfw")),
        "community": community_identifier,
        "categories": categories,
        "size_bytes": max(0, _safe_int(raw.get("size"), 0)),
        "created": str(raw.get("datetime_created") or "").strip(),
        "pinned": bool(raw.get("is_pinned")),
    }


def _normalize_dependencies(value: Any) -> List[str]:
    dependencies: List[str] = []
    for entry in value or []:
        if isinstance(entry, Mapping):
            namespace = str(entry.get("namespace") or "").strip()
            name = str(entry.get("name") or "").strip()
            version = str(entry.get("version_number") or entry.get("version") or "").strip()
            if namespace and name:
                text = f"{namespace}-{name}"
            elif name:
                text = name
            else:
                text = ""
            if text and version:
                text = f"{text}-{version}"
        else:
            text = str(entry or "").strip()
        if text and text not in dependencies:
            dependencies.append(text)
    return dependencies


def _normalize_latest(raw: Mapping[str, Any]) -> Dict[str, Any]:
    latest = raw if isinstance(raw, Mapping) else {}
    return {
        "full_name": str(latest.get("full_name") or "").strip(),
        "version": str(latest.get("version_number") or latest.get("version") or "").strip(),
        "description": str(latest.get("description") or "").strip(),
        "icon": str(latest.get("icon") or latest.get("icon_url") or "").strip(),
        "dependencies": _normalize_dependencies(latest.get("dependencies")),
        "download_url": _safe_download_url(latest.get("download_url")),
        "website_url": str(latest.get("website_url") or "").strip(),
        "downloads": max(0, _safe_int(latest.get("downloads"), 0)),
        "created": str(latest.get("date_created") or "").strip(),
    }


def _normalize_package_detail(raw: Mapping[str, Any]) -> Dict[str, Any]:
    namespace = str(raw.get("namespace") or "").strip()
    name = str(raw.get("name") or "").strip()
    communities: List[str] = []
    for entry in raw.get("community_listings") or []:
        if isinstance(entry, Mapping):
            community = str(entry.get("community") or "").strip()
            if community and community not in communities:
                communities.append(community)
    page_url = str(raw.get("package_url") or "").strip()
    if communities:
        preferred = community_page_url(communities[0], namespace, name)
        if preferred:
            page_url = preferred
    if not page_url:
        page_url = _package_page_url(namespace, name)
    return {
        "namespace": namespace,
        "name": name,
        "full_name": str(raw.get("full_name") or "").strip() or f"{namespace}-{name}",
        "owner": str(raw.get("owner") or "").strip(),
        "page_url": page_url,
        "date_created": str(raw.get("date_created") or "").strip(),
        "date_updated": str(raw.get("date_updated") or "").strip(),
        "downloads": max(0, _safe_int(raw.get("total_downloads"), 0)),
        "deprecated": bool(raw.get("is_deprecated")),
        "pinned": bool(raw.get("is_pinned")),
        "communities": communities,
        "community": communities[0] if communities else "",
        "latest": _normalize_latest(raw.get("latest") or {}),
    }


def _normalize_version_item(raw: Mapping[str, Any]) -> Dict[str, Any]:
    return {
        "version": str(raw.get("version_number") or raw.get("version") or "").strip(),
        "created": str(raw.get("datetime_created") or raw.get("date_created") or "").strip(),
        "downloads": max(0, _safe_int(raw.get("download_count"), 0)),
        "download_url": _safe_download_url(raw.get("download_url")),
    }


def _normalize_version_detail(raw: Mapping[str, Any]) -> Dict[str, Any]:
    """归一化 experimental 版本详情（含该版本自己的依赖列表）。"""
    namespace = str(raw.get("namespace") or "").strip()
    name = str(raw.get("name") or "").strip()
    version = str(raw.get("version_number") or raw.get("version") or "").strip()
    full_name = str(raw.get("full_name") or "").strip()
    if not full_name and namespace and name:
        full_name = f"{namespace}-{name}"
    return {
        "namespace": namespace,
        "name": name,
        "full_name": full_name,
        "version": version,
        "description": str(raw.get("description") or "").strip(),
        "icon": str(raw.get("icon") or raw.get("icon_url") or "").strip(),
        # 版本级依赖才是「指定版本安装」的准确依赖集合。
        "dependencies": _normalize_dependencies(raw.get("dependencies")),
        "download_url": _safe_download_url(raw.get("download_url")),
        "website_url": str(raw.get("website_url") or "").strip(),
        "downloads": max(0, _safe_int(raw.get("downloads"), 0)),
        "created": str(raw.get("date_created") or "").strip(),
        "is_active": bool(raw.get("is_active", True)),
    }


def _version_sort_key(item: Mapping[str, Any]) -> Tuple[int, str]:
    """版本列表按创建时间倒序（ISO 8601 字符串可直接比较；缺失时排最后）。"""
    created = str(item.get("created") or "").strip()
    return (1 if created else 0, created)


# ---------------------------------------------------------------------------
# 社区列表 / 匹配
# ---------------------------------------------------------------------------


_COMMUNITY_CACHE: Dict[str, Any] = {"items": [], "expires_at": 0.0}


def clear_cache() -> None:
    """清空进程内社区缓存（测试 / 手动刷新用）。"""
    _COMMUNITY_CACHE["items"] = []
    _COMMUNITY_CACHE["expires_at"] = 0.0


def _cache_is_fresh(now: Optional[float] = None) -> bool:
    expires_at = float(_COMMUNITY_CACHE.get("expires_at") or 0.0)
    current = time.monotonic() if now is None else float(now)
    return bool(_COMMUNITY_CACHE.get("items")) and current < expires_at


async def _fetch_communities() -> List[Dict[str, Any]]:
    """分页拉取社区列表（最多 :data:`MAX_COMMUNITY_PAGES` 页）。"""
    url = _build_api_url(API_COMMUNITIES_PATH)
    items: List[Dict[str, Any]] = []
    seen: set = set()
    for _page in range(MAX_COMMUNITY_PAGES):
        payload = await _request_json(url)
        if not isinstance(payload, Mapping):
            raise ThunderstoreError("Thunderstore 社区列表格式异常")
        for raw in payload.get("results") or []:
            if not isinstance(raw, Mapping):
                continue
            item = _normalize_community_item(raw)
            identifier = item["identifier"]
            if not identifier or identifier in seen:
                continue
            seen.add(identifier)
            items.append(item)
            if len(items) >= MAX_COMMUNITIES:
                break
        if len(items) >= MAX_COMMUNITIES:
            break
        pagination = payload.get("pagination")
        next_link = ""
        if isinstance(pagination, Mapping):
            next_link = str(pagination.get("next_link") or "").strip()
        if not next_link:
            break
        url = _validate_api_url(next_link)
    items.sort(key=lambda entry: entry["name"].lower())
    return items


async def list_communities(*, force: bool = False) -> List[Dict[str, Any]]:
    """返回社区列表（``identifier`` / ``name`` / 可选 ``package_count``）。

    进程内缓存 :data:`COMMUNITY_CACHE_TTL_SECONDS` 秒；``force=True`` 强制刷新。
    返回的是副本，调用方修改不会污染缓存。
    """
    if not force and _cache_is_fresh():
        return [dict(item) for item in _COMMUNITY_CACHE["items"]]
    items = await _fetch_communities()
    _COMMUNITY_CACHE["items"] = [dict(item) for item in items]
    _COMMUNITY_CACHE["expires_at"] = time.monotonic() + max(1, int(COMMUNITY_CACHE_TTL_SECONDS))
    return [dict(item) for item in items]


def _match_score(
    item: Mapping[str, Any],
    ascii_variants: Sequence[str],
    loose_variants: Sequence[str],
) -> int:
    """给单个社区打分；0 表示不匹配。"""
    identifier = str(item.get("identifier") or "").strip()
    name = str(item.get("name") or "").strip()
    identifier_ascii = _ascii_key(identifier)
    name_ascii = _ascii_key(name)
    score = 0
    for variant in ascii_variants:
        if variant and (variant == identifier_ascii or variant == name_ascii):
            return 100
    # 别名表：中文常用名 / 英文别名 -> identifier
    for variant in loose_variants:
        alias = COMMUNITY_ALIASES.get(variant)
        if alias and alias.casefold() == identifier.casefold():
            return 100
    for variant in ascii_variants:
        if not variant:
            continue
        for candidate in (identifier_ascii, name_ascii):
            # 社区名出现在标题里（如 "Hades II" 标题 / "hades" 社区不匹配，方向只允许长标题包含短社区名）
            if len(candidate) >= 6 and candidate in variant:
                score = max(score, 70 + min(len(candidate), 20))
    if score:
        return score
    # token 兜底：社区名所有 token 都出现在标题 token 里（允许版本 / 平台等附加词）
    title_tokens = set()
    for variant in ascii_variants:
        title_tokens.update(re.findall(r"[a-z0-9]+", variant))
    community_tokens = set(re.findall(r"[a-z0-9]+", name_ascii))
    if len(community_tokens) >= 2 and title_tokens:
        meaningful = {token for token in community_tokens if len(token) >= 3}
        if meaningful and meaningful <= title_tokens:
            score = 60
    return score


async def find_community(game_title: str) -> Dict[str, Any]:
    """按游戏标题 / 别名模糊匹配 Thunderstore 社区。

    匹配顺序：规范化精确匹配（identifier / name）→ 别名表 → 社区名包含在标题中
    → token 全包含兜底。没有匹配时返回空 dict。
    """
    ascii_variants = _title_ascii_variants(game_title)
    loose_variants = _title_loose_variants(game_title)
    if not ascii_variants and not loose_variants:
        return {}
    communities = await list_communities()
    best: Dict[str, Any] = {}
    best_score = 0
    for item in communities:
        score = _match_score(item, ascii_variants, loose_variants)
        if score > best_score:
            best_score = score
            best = item
    if best_score < 60:
        return {}
    return dict(best)


# ---------------------------------------------------------------------------
# 搜索 / 详情 / 版本 / 安装解析
# ---------------------------------------------------------------------------


def _extract_next_page(payload: Mapping[str, Any], page: int) -> Optional[int]:
    """从 cyberstorm 分页响应提取下一页页码；没有下一页返回 None。"""
    raw_next = payload.get("next")
    if isinstance(raw_next, str) and raw_next.strip():
        try:
            query = parse_qs(urlsplit(raw_next.strip()).query)
            values = query.get("page") or []
            if values:
                return max(1, _safe_int(values[0], page + 1))
        except ValueError:
            pass
    elif isinstance(raw_next, (int, float)) and int(raw_next) > 0:
        return int(raw_next)
    total = max(0, _safe_int(payload.get("count"), 0))
    if total and (page * SEARCH_PAGE_SIZE) < total:
        return page + 1
    return None


async def search_mods(
    community: str,
    query: str = "",
    page: int = 1,
    page_size: int = SEARCH_PAGE_SIZE,
) -> Dict[str, Any]:
    """社区内搜索 / 浏览 Mod。

    返回 ``{"total", "page", "page_size", "next", "results"}``；``next`` 是下一页
    页码（没有下一页为 None）。``page_size`` 仅归一化展示（cyberstorm 固定每页 20）。
    页码超出实际范围（接口 404）时返回空结果而不是抛错。
    """
    community_value = _normalize_community(community)
    query_value = _normalize_query(query)
    page_value = _normalize_page(page)
    page_size_value = _normalize_page_size(page_size)
    path = API_LISTING_TEMPLATE.format(community=community_value)
    params: Dict[str, Any] = {"page": page_value}
    if query_value:
        params["q"] = query_value
    url = _build_api_url(path, params)
    try:
        payload = await _request_json(url)
    except ThunderstoreError as exc:
        if exc.status == 404:
            return {
                "total": 0,
                "page": page_value,
                "page_size": page_size_value,
                "next": None,
                "results": [],
                "community": community_value,
                "query": query_value,
            }
        raise
    if not isinstance(payload, Mapping):
        raise ThunderstoreError("Thunderstore 搜索响应格式异常")
    results: List[Dict[str, Any]] = []
    for raw in payload.get("results") or []:
        if isinstance(raw, Mapping):
            item = _normalize_listing_item(raw, community_value)
            if item["name"] and item["namespace"]:
                results.append(item)
    return {
        "total": max(0, _safe_int(payload.get("count"), len(results))),
        "page": page_value,
        "page_size": page_size_value,
        "next": _extract_next_page(payload, page_value),
        "results": results,
        "community": community_value,
        "query": query_value,
    }


async def get_mod(namespace: str, name: str) -> Dict[str, Any]:
    """包详情 + latest（含社区列表、页面地址、latest 下载地址）。"""
    namespace_value = _normalize_package(namespace, "namespace")
    name_value = _normalize_package(name, "name")
    path = API_PACKAGE_DETAIL_TEMPLATE.format(namespace=namespace_value, name=name_value)
    url = _build_api_url(path)
    payload = await _request_json(url)
    if not isinstance(payload, Mapping):
        raise ThunderstoreError("Thunderstore Mod 详情格式异常")
    return _normalize_package_detail(payload)


async def get_mod_version(namespace: str, name: str, version: str) -> Dict[str, Any]:
    """指定版本详情（``namespace`` / ``name`` / ``version`` / ``dependencies`` ...）。

    Thunderstore 的 experimental 版本接口
    ``/api/experimental/package/<namespace>/<name>/<version>/`` 是「某个版本的
    准确依赖列表」的可靠来源；包详情接口只返回 latest 的依赖。
    """
    namespace_value = _normalize_package(namespace, "namespace")
    name_value = _normalize_package(name, "name")
    version_value = _normalize_version(version)
    path = API_PACKAGE_VERSION_TEMPLATE.format(
        namespace=namespace_value,
        name=name_value,
        version=version_value,
    )
    url = _build_api_url(path)
    payload = await _request_json(url)
    if not isinstance(payload, Mapping):
        raise ThunderstoreError("Thunderstore Mod 版本详情格式异常")
    return _normalize_version_detail(payload)


async def list_versions(namespace: str, name: str) -> List[Dict[str, Any]]:
    """版本列表（按发布时间倒序）。"""
    namespace_value = _normalize_package(namespace, "namespace")
    name_value = _normalize_package(name, "name")
    path = API_VERSIONS_TEMPLATE.format(namespace=namespace_value, name=name_value)
    url = _build_api_url(path)
    payload = await _request_json(url)
    raw_items: Iterable[Any]
    if isinstance(payload, Mapping):
        candidate = payload.get("results")
        raw_items = candidate if isinstance(candidate, list) else []
    elif isinstance(payload, list):
        raw_items = payload
    else:
        raise ThunderstoreError("Thunderstore 版本列表格式异常")
    versions: List[Dict[str, Any]] = []
    for raw in raw_items:
        if not isinstance(raw, Mapping):
            continue
        item = _normalize_version_item(raw)
        if item["version"]:
            versions.append(item)
    versions.sort(key=_version_sort_key, reverse=True)
    return versions


async def resolve_install(namespace: str, name: str, version: str = "") -> Dict[str, Any]:
    """解析安装所需的下载直链 / 版本 / 文件名 / 依赖信息。

    - ``version`` 为空：使用 latest 版本，``dependencies`` 直接取 latest 的依赖；
    - 指定版本：在版本列表中按 ``version_number``（大小写不敏感）查找；
      ``dependencies`` 为 ``None``（版本级依赖需要调用方用 :func:`get_mod_version`
      按版本获取，避免这里多发一次请求），同时返回 ``latest_version`` /
      ``latest_dependencies`` 供调用方在「目标版本就是 latest」时免费回退；
    - 下载地址优先用接口返回的 ``download_url``（仅接受 thunderstore.io 域），
      否则回退到 ``/package/download/<ns>/<name>/<version>/``。
    """
    namespace_value = _normalize_package(namespace, "namespace")
    name_value = _normalize_package(name, "name")
    version_value = _normalize_version(version, allow_empty=True)
    detail = await get_mod(namespace_value, name_value)
    latest = detail.get("latest") if isinstance(detail.get("latest"), Mapping) else {}
    resolved_version = str((latest or {}).get("version") or "").strip()
    latest_version = resolved_version
    latest_dependencies = list((latest or {}).get("dependencies") or [])
    download_url = _safe_download_url((latest or {}).get("download_url"))
    dependencies: Optional[List[str]] = latest_dependencies
    dependencies_known = True
    if version_value:
        versions = await list_versions(namespace_value, name_value)
        matched = None
        for item in versions:
            if str(item.get("version") or "").casefold() == version_value.casefold():
                matched = item
                break
        if matched is None:
            raise ThunderstoreError(
                f"没有找到 {namespace_value}-{name_value} 的版本 {version_value}"
            )
        resolved_version = str(matched.get("version") or "").strip()
        download_url = _safe_download_url(matched.get("download_url"))
        dependencies = None
        dependencies_known = False
    if not resolved_version:
        raise ThunderstoreError("Thunderstore 未返回可用的版本号")
    if not download_url:
        download_url = _download_url(namespace_value, name_value, resolved_version)
    page_url = str(detail.get("page_url") or "").strip()
    if not page_url:
        page_url = _package_page_url(namespace_value, name_value)
    return {
        "namespace": namespace_value,
        "name": name_value,
        "version": resolved_version,
        "download_url": download_url,
        "filename": _download_filename(namespace_value, name_value, resolved_version),
        "page_url": page_url,
        "community": str(detail.get("community") or "").strip(),
        "source": "thunderstore",
        "dependencies": dependencies,
        "dependencies_known": dependencies_known,
        "latest_version": latest_version,
        "latest_dependencies": latest_dependencies,
    }
