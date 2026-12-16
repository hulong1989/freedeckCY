"""GameBanana（香蕉网）Mod 市场客户端（纯 async + aiohttp，只访问 gamebanana.com）。

用途：给 QAM「Mod」页的香蕉网市场弹窗提供后端能力：

- :func:`search_games`：按关键词搜索 GameBanana 游戏（分页，页面上限）；
- :func:`match_game`：按 Decky 游戏标题模糊匹配 GameBanana 游戏；
- :func:`list_mods`：浏览游戏内 Mod（Subfeed 分页）；带关键词时改用
  ``Util/Search/Results`` + ``_idGameRow`` 的游戏内搜索（必须带游戏上下文）；
- :func:`get_mod`：Mod 详情（名称/作者/分类/描述/截图/下载量 + 文件列表）；
- :func:`get_files`：某个 Mod 的规范化文件列表；
- :func:`choose_file`：从文件列表挑选可安装文件（优先分析 clean、未归档、
  体积合理、zip/7z/rar）；
- :func:`resolve_download`：解析安装所需的下载直链 / 文件信息。

安全与稳定性约束：

- **只允许 gamebanana.com**：所有 API 请求必须解析成
  ``https://gamebanana.com/apiv11/...``；接口返回的下载直链只接受
  ``gamebanana.com`` 及其子域（如 CDN），其余一律丢弃并回退到规范下载地址；
- 图片地址同样只接受 gamebanana.com 及其子域；
- 只使用 JSON API，不抓 HTML；不携带任何 token（该 API 无需鉴权，也不会泄露
  Cookie / 密钥）；
- 统一 UA、总超时 / socket 超时、429 / 5xx 指数退避重试、分页与页码上限；
- 默认过滤 NSFW（``_bIsNsfw`` 记录 / 详情字段），需要时显式 ``include_nsfw=True``；
- 所有可展示错误统一抛 :class:`GameBananaError`，消息为中文、可直接进 toast。
"""

from __future__ import annotations

import asyncio
import re
import time
import unicodedata
from datetime import datetime, timezone
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple
from urllib.parse import urlencode, urlsplit, urlunsplit

import aiohttp

from tianyi_client import build_tls_context

__all__ = [
    "GameBananaError",
    "search_games",
    "match_game",
    "list_mods",
    "get_mod",
    "get_files",
    "choose_file",
    "resolve_download",
    "clear_cache",
]

# ---------------------------------------------------------------------------
# 常量
# ---------------------------------------------------------------------------

API_BASE = "https://gamebanana.com"
"""GameBanana 主站（API 与下载页同域）。"""

SITE_HOST = "gamebanana.com"
"""唯一允许访问的站点主机名；图片 / 下载允许其子域。"""

API_PREFIX = "/apiv11/"
"""APIV11 路径前缀。"""

API_GAME_SEARCH_PATH = "/apiv11/Util/Search/Results"
API_MOD_SEARCH_PATH = "/apiv11/Util/Search/Results"
API_SUBFEED_TEMPLATE = "/apiv11/Game/{game_id}/Subfeed"
API_MOD_DETAIL_TEMPLATE = "/apiv11/Mod/{mod_id}"

MOD_DETAIL_PROPERTIES = (
    "_aFiles",
    "_aGame",
    "_aCategory",
    "_aPreviewMedia",
    "_sName",
    "_sText",
    "_aSubmitter",
    "_nDownloadCount",
    "_bIsNsfw",
    "_tsDateModified",
    "_sVersion",
)
"""详情接口 ``_csvProperties``：「文件/游戏/分类/预览图」是基础，其余字段用于
详情展示（名称 / 描述 / 作者 / 下载量 / NSFW / 更新时间）；只请求实测有效的
属性，非法属性会让 GameBanana 直接返回 400。"""

DOWNLOAD_URL_TEMPLATE = "https://gamebanana.com/dl/{file_id}"
"""接口未给 ``_sDownloadUrl`` 时的规范下载地址。"""

MOD_PAGE_TEMPLATE = "https://gamebanana.com/mods/{mod_id}"
GAME_PAGE_TEMPLATE = "https://gamebanana.com/games/{game_id}"

DOWNLOAD_HOST_SUFFIX = ".gamebanana.com"
"""下载 / 图片直链允许的 CDN 子域后缀。"""

USER_AGENT = "freedeckCY-gamebanana-client/1.0 (+https://github.com/hulong1989/freedeckCY)"
"""固定 User-Agent：GameBanana 对无 UA 的请求可能返回 403。"""

ACCEPT_HEADER = "application/json"

REQUEST_TIMEOUT_TOTAL_SECONDS = 20
"""单次 HTTP 请求总超时。"""

REQUEST_TIMEOUT_SOCK_SECONDS = 10
"""连接 / 读取 socket 超时。"""

MAX_RETRIES = 2
"""429 / 5xx / 网络错误的最大重试次数（首次请求 + 2 次重试 = 3 次尝试）。"""

RETRY_BASE_DELAY_SECONDS = 0.5
"""指数退避基数（秒）；测试可 monkeypatch 为 0。"""

RETRY_MAX_DELAY_SECONDS = 4.0
"""单次重试等待上限（秒）。"""

MAX_SEARCH_PAGE = 50
"""搜索 / 浏览页码上限（防止构造超大 page 请求）。"""

SEARCH_PAGE_SIZE = 15
"""GameBanana 列表接口默认每页 15 条（接口会回传真实 _nPerpage）。"""

MAX_QUERY_LENGTH = 100
"""搜索词最大长度。"""

MAX_MOD_ID = 10**12
"""Mod / 游戏 / 文件 ID 上限（纯数字，防止超长数字串）。"""

MAX_FILE_BYTES = 2 * 1024 * 1024 * 1024
"""单个文件体积上限（2 GiB，与 URL 安装链路下载上限保持一致）。"""

MAX_IMAGES = 8
"""详情最多保留的截图数量。"""

MAX_DESCRIPTION_LENGTH = 4000
"""描述文本最大长度（避免超长 BBCode 撑爆前端）。"""

MAX_TEXT_LENGTH = 500
"""名称 / 分类等短文本最大长度。"""

MATCH_CACHE_TTL_SECONDS = 600
"""游戏匹配结果进程内缓存 TTL（秒）。"""

MATCH_SCORE_THRESHOLD = 60
"""游戏标题匹配分数阈值（低于该分数视为未匹配）。"""

SUPPORTED_ARCHIVE_SUFFIXES = (".zip", ".7z", ".rar")
"""可安装的压缩包后缀（与 Mod 安装链路一致；有顺序，取最长匹配）。"""

MAX_DOWNLOAD_RECORDS = 20
"""列表响应最多保留条数（防止异常响应把结果撑爆）。"""

_CONTROL_CHAR_RE = re.compile(r"[\x00-\x1f\x7f]")
_BBCODE_RE = re.compile(r"\[(?:/?[a-zA-Z*][^\]]*)\]")
_HTML_TAG_RE = re.compile(r"<[^>]{1,200}>")
_EXTRA_SPACE_RE = re.compile(r"[ \t]{2,}")

# 中文 / 英文常见写法里指向 GameBanana 游戏名的别名（仅在搜索结果里存在时生效）。
GAME_ALIASES: Dict[str, str] = {
    "哈迪斯": "Hades",
    "哈迪斯2": "Hades II",
    "哈迪斯ii": "Hades II",
    "雨中冒险2": "Risk of Rain 2",
    "雨中冒险": "Risk of Rain 2",
    "泰拉瑞亚": "Terraria",
    "星露谷物语": "Stardew Valley",
    "我的世界": "Minecraft",
    "上古卷轴5": "Skyrim",
    "上古卷轴": "Skyrim",
    "辐射4": "Fallout 4",
    "赛博朋克2077": "Cyberpunk 2077",
    "艾尔登法环": "Elden Ring",
    "只狼": "Sekiro",
    "怪物猎人世界": "Monster Hunter: World",
    "怪物猎人崛起": "Monster Hunter Rise",
    "鬼泣5": "Devil May Cry 5",
    "求生之路2": "Left 4 Dead 2",
    "传送门2": "Portal 2",
    "gta5": "Grand Theft Auto V",
    "gta v": "Grand Theft Auto V",
}


# ---------------------------------------------------------------------------
# 异常
# ---------------------------------------------------------------------------


class GameBananaError(RuntimeError):
    """GameBanana 统一错误；消息为可展示中文，不包含任何凭据。"""

    def __init__(self, message: str, *, status: int = 0) -> None:
        text = str(message or "").strip() or "GameBanana 请求失败"
        super().__init__(text)
        self.status = int(status or 0)

    def __str__(self) -> str:  # pragma: no cover - RuntimeError 默认行为即可
        return str(self.args[0]) if self.args else "GameBanana 请求失败"


class _RetryableError(GameBananaError):
    """内部使用：可重试错误（429 / 5xx / 网络异常）。"""


# ---------------------------------------------------------------------------
# 参数校验 / 文本规范化
# ---------------------------------------------------------------------------


def _safe_int(value: Any, default: int = 0) -> int:
    try:
        if isinstance(value, bool):
            return int(value)
        return int(value)
    except (TypeError, ValueError):
        return int(default)


def _normalize_id(value: Any, label: str) -> int:
    """GameBanana ID 归一化：必须是正整数（允许数字字符串）。"""
    if isinstance(value, bool):
        raise GameBananaError(f"GameBanana {label} 不合法")
    if isinstance(value, int):
        number = value
    elif isinstance(value, str) and value.strip().isdigit():
        number = int(value.strip())
    else:
        raise GameBananaError(f"GameBanana {label} 不合法")
    if number <= 0 or number > MAX_MOD_ID:
        raise GameBananaError(f"GameBanana {label} 不合法")
    return number


def _optional_id(value: Any) -> int:
    try:
        return _normalize_id(value, "ID")
    except GameBananaError:
        return 0


def _normalize_query(value: Any) -> str:
    text = str(value or "").strip()
    if len(text) > MAX_QUERY_LENGTH:
        text = text[:MAX_QUERY_LENGTH]
    return _CONTROL_CHAR_RE.sub(" ", text).strip()


def _normalize_page(value: Any) -> int:
    """页码归一化：非法值回落到 1，超过上限抛可读错误。"""
    try:
        page = int(value)
    except (TypeError, ValueError):
        page = 1
    if page < 1:
        page = 1
    if page > MAX_SEARCH_PAGE:
        raise GameBananaError(f"页码超出上限（最多 {MAX_SEARCH_PAGE} 页）")
    return page


def _short_text(value: Any, limit: int = MAX_TEXT_LENGTH) -> str:
    text = _CONTROL_CHAR_RE.sub(" ", str(value or "")).strip()
    if len(text) > limit:
        text = text[:limit]
    return text


def _clean_description(value: Any) -> str:
    """BBCode / 简单 HTML -> 纯文本（保留换行，去掉控制字符）。"""
    text = str(value or "")
    if not text:
        return ""
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    text = _BBCODE_RE.sub("", text)
    text = _HTML_TAG_RE.sub("", text)
    text = text.replace("[br]", "\n").replace("[br/]", "\n")
    text = _CONTROL_CHAR_RE.sub(" ", text)
    text = _EXTRA_SPACE_RE.sub(" ", text)
    lines = [line.strip() for line in text.split("\n")]
    text = "\n".join(lines).strip()
    if len(text) > MAX_DESCRIPTION_LENGTH:
        text = text[:MAX_DESCRIPTION_LENGTH]
    return text


def _ascii_key(value: Any) -> str:
    """标题 / 名称归一化：去重音、小写、只保留 ASCII 字母数字。"""
    text = unicodedata.normalize("NFKD", str(value or ""))
    text = text.encode("ascii", "ignore").decode("ascii").lower()
    return re.sub(r"[^a-z0-9]+", "", text)


def _loose_key(value: Any) -> str:
    """宽松归一化：小写、去掉空白与常见标点，保留 CJK（用于别名表）。"""
    text = unicodedata.normalize("NFKC", str(value or "")).strip().lower()
    return re.sub(r"[\s\-_:'\".,!?()\[\]{}，。！？、：；（）【】《》/\\|]+", "", text)


def _title_parts(game_title: Any) -> List[str]:
    """游戏标题 -> 候选查询串（原始 / ``中文/English`` 的英文部分 / 去括号后缀）。"""
    raw = str(game_title or "").strip()
    if not raw:
        return []
    parts: List[str] = [raw]
    for part in re.split(r"[/|｜\n]+", raw):
        text = part.strip()
        if text and text not in parts:
            parts.append(text)
    for part in list(parts):
        stripped = re.sub(
            r"\s*(?:\([^()]{1,40}\)|\[[^\[\]]{1,40}\]|（[^（）]{1,40}）|【[^【】]{1,40}】)\s*$",
            "",
            part,
        ).strip()
        if stripped and stripped not in parts:
            parts.append(stripped)
    # 优先用英文（ASCII）候选查询，中文标题命中率低；同组内更长的标题更具体，
    # 含分隔符的原始整串排在拆分出的单段候选之后。
    parts.sort(key=lambda item: (0 if _ascii_key(item) else 1, 1 if item == raw else 0, -len(item)))
    return parts


def _normalize_timestamp(value: Any) -> Tuple[int, str]:
    """Unix 秒 -> ``(ts_int, ISO-8601 UTC 字符串)``；无效值返回 (0, "")。"""
    timestamp = _safe_int(value, 0)
    if timestamp <= 0:
        return 0, ""
    # GameBanana 返回的是秒级时间戳；毫秒级也做一次兜底归一。
    if timestamp > 10**12:
        timestamp = timestamp // 1000
    try:
        iso = datetime.fromtimestamp(timestamp, tz=timezone.utc).isoformat()
    except (OverflowError, OSError, ValueError):
        return timestamp, ""
    return timestamp, iso.replace("+00:00", "Z")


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
    """只允许 ``https://gamebanana.com/apiv11/...`` 的 API 地址。"""
    raw = str(url or "").strip()
    if not raw:
        raise GameBananaError("GameBanana 请求地址为空")
    parsed = urlsplit(raw)
    if parsed.scheme != "https":
        raise GameBananaError("GameBanana 请求必须使用 https")
    if parsed.username or parsed.password:
        raise GameBananaError("GameBanana 请求地址不合法")
    try:
        port = parsed.port
    except ValueError as exc:
        raise GameBananaError("GameBanana 请求地址不合法") from exc
    if port not in (None, 443):
        raise GameBananaError("GameBanana 请求端口不合法")
    if not _validate_host(parsed.hostname or ""):
        raise GameBananaError("GameBanana 请求地址不受信任")
    if not parsed.path.startswith(API_PREFIX):
        raise GameBananaError("GameBanana 请求路径不合法")
    return urlunsplit(("https", SITE_HOST, parsed.path, parsed.query, ""))


def _build_api_url(path: str, params: Optional[Mapping[str, Any]] = None) -> str:
    """拼接并校验 API 地址（参数按标准 urlencode 编码）。"""
    raw_path = str(path or "").strip()
    if not raw_path.startswith("/") or raw_path.startswith("//"):
        raise GameBananaError("GameBanana 请求路径不合法")
    query = ""
    if params:
        pairs = [(str(key), str(value)) for key, value in params.items() if value is not None]
        query = urlencode(pairs)
    target = API_BASE + raw_path + (("?" + query) if query else "")
    return _validate_api_url(target)


def _safe_https_url(
    value: Any,
    *,
    allow_subdomain: bool = True,
    path_prefixes: Sequence[str] = (),
) -> str:
    """校验接口返回的地址；不合法返回空串（调用方回退规范地址）。"""
    raw = str(value or "").strip()
    if not raw:
        return ""
    if _CONTROL_CHAR_RE.search(raw):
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
    if not _validate_host(parsed.hostname or "", allow_subdomain=allow_subdomain):
        return ""
    if not parsed.path.startswith("/"):
        return ""
    if path_prefixes and not any(parsed.path.startswith(prefix) for prefix in path_prefixes):
        return ""
    return urlunsplit(("https", parsed.hostname or "", parsed.path, parsed.query, ""))


def _safe_download_url(value: Any) -> str:
    """下载直链只接受 gamebanana.com 及其子域。"""
    return _safe_https_url(value, allow_subdomain=True)


def _safe_image_url(value: Any) -> str:
    """图片地址只接受 gamebanana.com 及其子域。"""
    return _safe_https_url(value, allow_subdomain=True)


def _download_url(file_id: int) -> str:
    """规范下载地址（file_id 已校验为纯数字，可安全格式化）。"""
    return DOWNLOAD_URL_TEMPLATE.format(file_id=int(file_id))


def _mod_page_url(mod_id: int) -> str:
    return MOD_PAGE_TEMPLATE.format(mod_id=int(mod_id))


def _game_page_url(game_id: int) -> str:
    return GAME_PAGE_TEMPLATE.format(game_id=int(game_id))


# ---------------------------------------------------------------------------
# HTTP 层（重试 / 错误归一化）
# ---------------------------------------------------------------------------


async def _decode_json(response: Any) -> Any:
    """读取 JSON；解析失败抛不可重试的 GameBananaError。"""
    try:
        return await response.json(content_type=None)
    except GameBananaError:
        raise
    except Exception as exc:  # json.JSONDecodeError / aiohttp.ContentTypeError 等
        raise GameBananaError("GameBanana 返回了无法解析的数据") from exc


def _http_error_message(status: int) -> str:
    if status == 404:
        return "GameBanana 资源不存在（404）"
    if status == 429:
        return "GameBanana 请求过于频繁（429），请稍后重试"
    if status == 403:
        return "GameBanana 拒绝了请求（403），请稍后重试"
    if 500 <= status < 600:
        return f"GameBanana 服务暂时不可用（{status}），请稍后重试"
    if 400 <= status < 500:
        return f"GameBanana 请求失败（HTTP {status}）"
    return f"GameBanana 返回了异常状态（HTTP {status}）"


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
                raise GameBananaError(message, status=status)
    except GameBananaError:
        raise
    except asyncio.TimeoutError as exc:
        raise _RetryableError("连接 GameBanana 超时，请稍后重试") from exc
    except aiohttp.ClientError as exc:
        raise _RetryableError("无法连接 GameBanana（网络错误）") from exc
    except OSError as exc:
        raise _RetryableError("无法连接 GameBanana（网络错误）") from exc


async def _request_json(url: str, *, allow_404: bool = False) -> Any:
    """带重试的 JSON GET：429 / 5xx / 网络错误指数退避，其余错误直接抛。"""
    attempts = max(1, MAX_RETRIES + 1)
    last_error: Optional[GameBananaError] = None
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


def _preview_images(raw: Mapping[str, Any]) -> Tuple[str, List[str]]:
    """从 ``_aPreviewMedia`` 提取 (封面图, 截图列表)，地址只允许 gamebanana 域。"""
    media = raw.get("_aPreviewMedia")
    images_raw = media.get("_aImages") if isinstance(media, Mapping) else None
    icon = ""
    images: List[str] = []
    if not isinstance(images_raw, list):
        images_raw = []
    for image in images_raw:
        if not isinstance(image, Mapping):
            continue
        direct = _safe_image_url(image.get("_sUrl"))
        if direct:
            # 游戏搜索结果直接给 ``_sUrl``（icon / banner 两种类型）。
            if not icon:
                icon = direct
            if direct not in images:
                images.append(direct)
            if len(images) >= MAX_IMAGES:
                break
            continue
        base = str(image.get("_sBaseUrl") or "").strip().rstrip("/")
        if not base:
            continue
        icon_file = (
            str(image.get("_sFile220") or "").strip()
            or str(image.get("_sFile100") or "").strip()
            or str(image.get("_sFile530") or "").strip()
            or str(image.get("_sFile") or "").strip()
        )
        if not icon and icon_file:
            icon = _safe_image_url(f"{base}/{icon_file}")
        image_file = (
            str(image.get("_sFile800") or "").strip()
            or str(image.get("_sFile530") or "").strip()
            or str(image.get("_sFile") or "").strip()
        )
        if image_file:
            url = _safe_image_url(f"{base}/{image_file}")
            if url and url not in images:
                images.append(url)
        if len(images) >= MAX_IMAGES:
            break
    direct_icon = _safe_image_url(raw.get("_sIconUrl"))
    if not icon and direct_icon:
        icon = direct_icon
    if not icon and images:
        icon = images[0]
    return icon, images


def _record_is_nsfw(raw: Mapping[str, Any]) -> bool:
    """NSFW 判定：优先 ``_bIsNsfw``；兼容 ``_aGame._bIsNsfw`` / 内容分级。"""
    if bool(raw.get("_bIsNsfw")):
        return True
    game = raw.get("_aGame")
    if isinstance(game, Mapping) and bool(game.get("_bIsNsfw")):
        return True
    ratings = raw.get("_aContentRatings")
    if isinstance(ratings, list):
        for rating in ratings:
            text = ""
            if isinstance(rating, Mapping):
                text = str(rating.get("_sName") or rating.get("_sTitle") or "").strip().lower()
            else:
                text = str(rating or "").strip().lower()
            if text in {"nsfw", "sexual content", "nudity", "mature", "18+"}:
                return True
    return False


def _normalize_game(raw: Mapping[str, Any]) -> Dict[str, Any]:
    """规范化 GameBanana 游戏记录；ID / 名称缺失时返回空 dict。"""
    game_id = _optional_id(raw.get("_idRow"))
    name = _short_text(raw.get("_sName"))
    if game_id <= 0 or not name:
        return {}
    icon, images = _preview_images(raw)
    return {
        "id": game_id,
        "name": name,
        "abbreviation": _short_text(raw.get("_sAbbreviation"), 32),
        "profile_url": _game_page_url(game_id),
        "icon": icon,
        "images": images,
        "nsfw": _record_is_nsfw(raw),
    }


def _normalize_file(raw: Mapping[str, Any]) -> Dict[str, Any]:
    """规范化下载文件；file_id 非法的记录返回空 dict。"""
    file_id = _optional_id(raw.get("_idRow"))
    if file_id <= 0:
        return {}
    filename = _short_text(raw.get("_sFile") or f"gamebanana-{file_id}.zip", 200)
    size_bytes = max(0, _safe_int(raw.get("_nFilesize"), 0))
    added_at, added = _normalize_timestamp(raw.get("_tsDateAdded"))
    safe_download = _safe_download_url(raw.get("_sDownloadUrl"))
    download_url = safe_download or _download_url(file_id)
    analysis_state = _short_text(raw.get("_sAnalysisState"), 40).lower()
    analysis_result = _short_text(raw.get("_sAnalysisResult"), 120)
    av_state = _short_text(raw.get("_sAvState"), 40).lower()
    av_result = _short_text(raw.get("_sAvResult"), 40).lower()
    archived = bool(raw.get("_bIsArchived"))
    lowered = filename.lower()
    supported = any(lowered.endswith(suffix) for suffix in SUPPORTED_ARCHIVE_SUFFIXES)
    clean = av_result == "clean" or (
        analysis_state in {"done", "clean"} and analysis_result.lower() in {"ok", "clean", ""}
    )
    return {
        "file_id": file_id,
        "filename": filename,
        "size_bytes": size_bytes,
        "added_at": added_at,
        "added": added,
        "downloads": max(0, _safe_int(raw.get("_nDownloadCount"), 0)),
        "download_url": download_url,
        "md5": _short_text(raw.get("_sMd5Checksum"), 64).lower(),
        "analysis_state": analysis_state,
        "analysis_result": analysis_result,
        "av_state": av_state,
        "av_result": av_result,
        "analysis_clean": bool(clean),
        "archived": archived,
        "supported": bool(supported),
        "has_contents": bool(raw.get("_bHasContents", True)),
    }


def _normalize_files(raw: Mapping[str, Any]) -> List[Dict[str, Any]]:
    files_raw = raw.get("_aFiles")
    files: List[Dict[str, Any]] = []
    seen = set()
    for entry in files_raw if isinstance(files_raw, list) else []:
        if not isinstance(entry, Mapping):
            continue
        item = _normalize_file(entry)
        file_id = item.get("file_id") if item else 0
        if not file_id or file_id in seen:
            continue
        seen.add(file_id)
        files.append(item)
    return files


def _normalize_mod_item(
    raw: Mapping[str, Any],
    *,
    fallback_game_id: int = 0,
    fallback_game_name: str = "",
    override_id: int = 0,
) -> Dict[str, Any]:
    """规范化 Mod 列表 / 搜索结果条目；ID / 名称缺失时返回空 dict。"""
    mod_id = _optional_id(raw.get("_idRow")) or int(override_id or 0)
    name = _short_text(raw.get("_sName"))
    if mod_id <= 0 or not name:
        return {}
    game = raw.get("_aGame") if isinstance(raw.get("_aGame"), Mapping) else {}
    game_id = _optional_id(game.get("_idRow")) or int(fallback_game_id or 0)
    game_name = _short_text(game.get("_sName")) or str(fallback_game_name or "").strip()
    category = raw.get("_aSubCategory") if isinstance(raw.get("_aSubCategory"), Mapping) else {}
    if not category and isinstance(raw.get("_aCategory"), Mapping):
        category = raw.get("_aCategory") or {}
    root_category = raw.get("_aRootCategory") if isinstance(raw.get("_aRootCategory"), Mapping) else {}
    submitter = raw.get("_aSubmitter") if isinstance(raw.get("_aSubmitter"), Mapping) else {}
    icon, images = _preview_images(raw)
    updated_at, updated = _normalize_timestamp(
        raw.get("_tsDateModified") or raw.get("_tsDateUpdated") or raw.get("_tsDateAdded")
    )
    return {
        "id": mod_id,
        "name": name,
        "game_id": game_id,
        "game_name": game_name,
        "page_url": _mod_page_url(mod_id),
        "category": _short_text(category.get("_sName"), 120),
        "root_category": _short_text(root_category.get("_sName"), 120),
        "author": _short_text(submitter.get("_sName"), 120),
        "version": _short_text(raw.get("_sVersion"), 64),
        "description": _clean_description(raw.get("_sText")),
        "icon": icon,
        "images": images,
        "updated_at": updated_at,
        "updated": updated,
        "downloads": max(0, _safe_int(raw.get("_nDownloadCount"), 0)),
        "likes": max(0, _safe_int(raw.get("_nLikeCount"), 0)),
        "views": max(0, _safe_int(raw.get("_nViewCount"), 0)),
        "has_files": bool(raw.get("_bHasFiles")),
        "obsolete": bool(raw.get("_bIsObsolete")),
        "nsfw": _record_is_nsfw(raw),
    }


def _normalize_mod_detail(raw: Mapping[str, Any], *, mod_id: int) -> Dict[str, Any]:
    """规范化 Mod 详情（在列表条目基础上补游戏信息 / 描述 / 文件列表）。"""
    game_raw = raw.get("_aGame") if isinstance(raw.get("_aGame"), Mapping) else {}
    game = _normalize_game(game_raw)
    item = _normalize_mod_item(
        raw,
        fallback_game_id=int(game.get("id") or 0),
        fallback_game_name=str(game.get("name") or ""),
        override_id=mod_id,
    )
    if not item:
        item = {
            "id": mod_id,
            "name": f"Mod {mod_id}",
            "game_id": int(game.get("id") or 0),
            "game_name": str(game.get("name") or ""),
            "page_url": _mod_page_url(mod_id),
            "category": "",
            "root_category": "",
            "author": "",
            "version": "",
            "description": "",
            "icon": "",
            "images": [],
            "updated_at": 0,
            "updated": "",
            "downloads": 0,
            "likes": 0,
            "views": 0,
            "has_files": False,
            "obsolete": False,
            "nsfw": False,
        }
    item["id"] = mod_id
    item["page_url"] = _mod_page_url(mod_id)
    files = _normalize_files(raw)
    item["files"] = files
    item["files_count"] = len(files)
    item["has_files"] = bool(item.get("has_files")) or bool(files)
    if game:
        item["game"] = game
        item["game_id"] = int(game.get("id") or 0)
        item["game_name"] = str(game.get("name") or "")
    else:
        item["game"] = {
            "id": int(item.get("game_id") or 0),
            "name": str(item.get("game_name") or ""),
        }
    item["description"] = _clean_description(raw.get("_sText"))
    return item


def _records_payload(payload: Any, *, label: str) -> Tuple[List[Mapping[str, Any]], Mapping[str, Any]]:
    """校验列表响应结构，返回 (records, metadata)。"""
    if not isinstance(payload, Mapping):
        raise GameBananaError(f"GameBanana {label}响应格式异常")
    records_raw = payload.get("_aRecords")
    if records_raw is None:
        records_raw = []
    if not isinstance(records_raw, list):
        raise GameBananaError(f"GameBanana {label}响应格式异常")
    metadata = payload.get("_aMetadata")
    return (
        [item for item in records_raw if isinstance(item, Mapping)],
        metadata if isinstance(metadata, Mapping) else {},
    )


def _next_page(metadata: Mapping[str, Any], page: int) -> Optional[int]:
    """根据 ``_aMetadata._bIsComplete`` 计算下一页（没有下一页返回 None）。"""
    complete = bool(metadata.get("_bIsComplete"))
    if complete or page >= MAX_SEARCH_PAGE:
        return None
    return page + 1


# ---------------------------------------------------------------------------
# 游戏搜索 / 匹配
# ---------------------------------------------------------------------------


_MATCH_CACHE: Dict[str, Any] = {}


def clear_cache() -> None:
    """清空进程内游戏匹配缓存（测试 / 手动刷新用）。"""
    _MATCH_CACHE.clear()


def _cache_lookup(key: str) -> Dict[str, Any]:
    entry = _MATCH_CACHE.get(key)
    if not isinstance(entry, Mapping):
        return {}
    if float(entry.get("expires_at") or 0.0) <= time.monotonic():
        _MATCH_CACHE.pop(key, None)
        return {}
    item = entry.get("game")
    return dict(item) if isinstance(item, Mapping) else {}


def _cache_store(key: str, game: Mapping[str, Any]) -> None:
    _MATCH_CACHE[key] = {
        "expires_at": time.monotonic() + max(1, int(MATCH_CACHE_TTL_SECONDS)),
        "game": dict(game),
    }


async def search_games(query: Any, page: int = 1) -> Dict[str, Any]:
    """搜索 GameBanana 游戏（分页 15 条，页码有上限）。"""
    query_value = _normalize_query(query)
    page_value = _normalize_page(page)
    params: Dict[str, Any] = {
        "_sSearchString": query_value,
        "_sModelName": "Game",
        "_nPage": page_value,
    }
    url = _build_api_url(API_GAME_SEARCH_PATH, params)
    payload = await _request_json(url)
    records, metadata = _records_payload(payload, label="游戏搜索")
    results: List[Dict[str, Any]] = []
    seen = set()
    for raw in records:
        item = _normalize_game(raw)
        game_id = item.get("id") if item else 0
        if not game_id or game_id in seen:
            continue
        seen.add(game_id)
        results.append(item)
        if len(results) >= MAX_DOWNLOAD_RECORDS:
            break
    page_size = max(1, _safe_int(metadata.get("_nPerpage"), SEARCH_PAGE_SIZE) or SEARCH_PAGE_SIZE)
    return {
        "total": max(0, _safe_int(metadata.get("_nRecordCount"), len(results))),
        "page": page_value,
        "page_size": page_size,
        "next": _next_page(metadata, page_value),
        "results": results,
        "query": query_value,
    }


def _score_game(
    game: Mapping[str, Any],
    *,
    ascii_title: str,
    loose_title: str,
    tokens: Sequence[str],
) -> int:
    """给单个游戏候选打分；0 表示不匹配。"""
    name = str(game.get("name") or "").strip()
    abbreviation = str(game.get("abbreviation") or "").strip()
    name_ascii = _ascii_key(name)
    abbreviation_ascii = _ascii_key(abbreviation)
    if ascii_title and ascii_title in {name_ascii, abbreviation_ascii}:
        return 100
    if loose_title and loose_title == _loose_key(name):
        return 98
    score = 0
    if ascii_title:
        if abbreviation_ascii and len(abbreviation_ascii) >= 3 and abbreviation_ascii == ascii_title:
            return 100
        for candidate in (name_ascii, abbreviation_ascii):
            if not candidate or len(candidate) < 4:
                continue
            # 只允许「游戏名包含在更长的标题里」（"Deadlock" -> "Deadlock (PC)"）；
            # 反方向（标题是游戏名子串）容易把 Soundtrack / DLC 误判成主游戏。
            if candidate in ascii_title:
                score = max(score, 72 + min(len(candidate), 20))
    if score:
        return score
    # token 兜底：游戏名的所有有意义 token 都出现在标题 token 里。
    title_tokens = set(tokens)
    name_tokens = {token for token in re.findall(r"[a-z0-9]+", name.lower()) if len(token) >= 3}
    if len(name_tokens) >= 2 and title_tokens and name_tokens <= title_tokens:
        return MATCH_SCORE_THRESHOLD
    return 0


async def match_game(game_title: Any) -> Dict[str, Any]:
    """按游戏标题模糊匹配 GameBanana 游戏。

    归一化精确匹配（名称 / 缩写）→ 别名表 → 名称包含关系 → token 全包含兜底。
    匹配不到返回空 dict；结果进程内缓存 :data:`MATCH_CACHE_TTL_SECONDS` 秒。
    """
    raw_title = str(game_title or "").strip()
    if not raw_title:
        return {}
    cache_key = _loose_key(raw_title)
    if cache_key:
        cached = _cache_lookup(cache_key)
        if cached:
            return cached
    variants = _title_parts(raw_title)
    if not variants:
        return {}
    loose_title = _loose_key(raw_title)
    for variant in variants:
        loose_variant = _loose_key(variant)
        alias = GAME_ALIASES.get(loose_variant)
        query = alias or variant
        # 走别名时，用别名（英文）本身参与匹配打分，否则中文标题打不出分。
        effective = alias or variant
        try:
            searched = await search_games(query)
        except GameBananaError:
            raise
        results = searched.get("results") if isinstance(searched, Mapping) else []
        ascii_title = _ascii_key(effective)
        tokens = re.findall(r"[a-z0-9]+", ascii_title)
        best: Dict[str, Any] = {}
        best_score = 0
        for game in results if isinstance(results, list) else []:
            if not isinstance(game, Mapping):
                continue
            score = _score_game(
                game,
                ascii_title=ascii_title,
                loose_title=_loose_key(effective),
                tokens=tokens,
            )
            if score > best_score:
                best_score = score
                best = dict(game)
        if best and best_score >= MATCH_SCORE_THRESHOLD:
            if cache_key:
                _cache_store(cache_key, best)
            return best
    return {}


# ---------------------------------------------------------------------------
# Mod 列表 / 详情 / 文件
# ---------------------------------------------------------------------------


async def list_mods(
    game_id: Any,
    page: int = 1,
    query: Any = "",
    *,
    include_nsfw: bool = False,
) -> Dict[str, Any]:
    """浏览 / 搜索某个 GameBanana 游戏内的 Mod。

    - 无关键词：``Game/<id>/Subfeed`` 分页浏览；
    - 有关键词：``Util/Search/Results`` + ``_idGameRow`` 游戏内搜索（必须带游戏
      上下文，避免返回其它游戏的 Mod），结果再做一次游戏 ID 过滤兜底。

    返回 ``{"total","page","page_size","next","results","game_id","query"}``；
    越界页（404）返回空结果而不是抛错；默认过滤 NSFW。
    """
    game_id_value = _normalize_id(game_id, "游戏 ID")
    page_value = _normalize_page(page)
    query_value = _normalize_query(query)
    if query_value:
        params: Dict[str, Any] = {
            "_sSearchString": query_value,
            "_sModelName": "Mod",
            "_idGameRow": game_id_value,
            "_nPage": page_value,
        }
        url = _build_api_url(API_MOD_SEARCH_PATH, params)
    else:
        params = {"_nPage": page_value, "_sSort": "default"}
        url = _build_api_url(API_SUBFEED_TEMPLATE.format(game_id=game_id_value), params)
    try:
        payload = await _request_json(url)
    except GameBananaError as exc:
        if exc.status == 404:
            return {
                "game_id": game_id_value,
                "query": query_value,
                "total": 0,
                "page": page_value,
                "page_size": SEARCH_PAGE_SIZE,
                "next": None,
                "results": [],
            }
        raise
    records, metadata = _records_payload(payload, label="Mod 列表")
    results: List[Dict[str, Any]] = []
    seen = set()
    for raw in records:
        if not include_nsfw and _record_is_nsfw(raw):
            continue
        item = _normalize_mod_item(raw, fallback_game_id=game_id_value)
        mod_id = item.get("id") if item else 0
        if not mod_id or mod_id in seen:
            continue
        # 游戏内搜索兜底：带游戏上下文的记录必须属于当前游戏。
        if query_value and item.get("game_id") and int(item["game_id"]) != game_id_value:
            continue
        seen.add(mod_id)
        results.append(item)
        if len(results) >= MAX_DOWNLOAD_RECORDS:
            break
    page_size = max(1, _safe_int(metadata.get("_nPerpage"), SEARCH_PAGE_SIZE) or SEARCH_PAGE_SIZE)
    total = max(0, _safe_int(metadata.get("_nRecordCount"), len(results)))
    if query_value:
        # 搜索结果里可能混入其它游戏（防御性过滤），总数至少不少于过滤后的条数。
        total = max(len(results), total)
    return {
        "game_id": game_id_value,
        "query": query_value,
        "total": total,
        "page": page_value,
        "page_size": page_size,
        "next": _next_page(metadata, page_value),
        "results": results,
    }


async def get_mod(mod_id: Any, *, include_nsfw: bool = False) -> Dict[str, Any]:
    """Mod 详情（含文件列表、截图、描述、作者、下载量、更新时间）。

    默认过滤 NSFW：详情被标记 NSFW 时抛 :class:`GameBananaError`（前端默认
    不展示这类内容）；需要时显式 ``include_nsfw=True``。
    """
    mod_id_value = _normalize_id(mod_id, "Mod ID")
    params = {"_csvProperties": ",".join(MOD_DETAIL_PROPERTIES)}
    url = _build_api_url(API_MOD_DETAIL_TEMPLATE.format(mod_id=mod_id_value), params)
    payload = await _request_json(url)
    if not isinstance(payload, Mapping):
        raise GameBananaError("GameBanana Mod 详情格式异常")
    detail = _normalize_mod_detail(payload, mod_id=mod_id_value)
    if bool(detail.get("nsfw")) and not include_nsfw:
        raise GameBananaError("该 Mod 已被标记为 NSFW，默认不显示")
    return detail


async def get_files(mod_id: Any, *, include_nsfw: bool = False) -> List[Dict[str, Any]]:
    """某个 Mod 的规范化文件列表（默认过滤 NSFW Mod）。"""
    detail = await get_mod(mod_id, include_nsfw=include_nsfw)
    files = detail.get("files")
    return [dict(item) for item in files if isinstance(item, Mapping)] if isinstance(files, list) else []


def _file_sort_key(item: Mapping[str, Any]) -> Tuple[int, int, int]:
    """默认选择排序：分析 clean 优先、未归档优先、file_id 新优先。"""
    clean_rank = 0 if bool(item.get("analysis_clean")) else 1
    archived_rank = 1 if bool(item.get("archived")) else 0
    return (archived_rank, clean_rank, -int(item.get("file_id") or 0))


def choose_file(
    files: Any,
    file_id: Any = None,
) -> Dict[str, Any]:
    """从文件列表挑选可安装文件（优先 clean / 未归档 / 体积合理 / zip/7z/rar）。

    - ``file_id`` 指定时按 ID 精确选择，但归档 / 超大 / 非压缩包文件会被拒绝；
    - 未指定时优先通过安全分析（clean）、未归档、体积合理、受支持压缩包的
      文件，同类里取 file_id 最新的一个；
    - 没有可安装文件时抛 :class:`GameBananaError`（消息可直接展示）。
    """
    normalized: List[Dict[str, Any]] = [
        dict(item) for item in files if isinstance(item, Mapping) and item.get("file_id")
    ] if isinstance(files, (list, tuple)) else []
    if not normalized:
        raise GameBananaError("该 Mod 没有可下载的文件")
    wanted = 0
    if file_id is not None and str(file_id).strip():
        wanted = _normalize_id(file_id, "文件 ID")
        target = next(
            (item for item in normalized if int(item.get("file_id") or 0) == wanted),
            None,
        )
        if target is None:
            raise GameBananaError(f"没有找到文件 {wanted}")
        if target.get("archived"):
            raise GameBananaError("该文件已归档，无法安装")
        if int(target.get("size_bytes") or 0) > MAX_FILE_BYTES:
            raise GameBananaError("文件体积超出安装上限（最大 2 GiB）")
        if not target.get("supported"):
            raise GameBananaError("该文件不是受支持的压缩包（仅支持 zip / 7z / rar）")
        return target
    installable = [
        item
        for item in normalized
        if not item.get("archived")
        and int(item.get("size_bytes") or 0) <= MAX_FILE_BYTES
        and item.get("supported")
    ]
    if not installable:
        # 给出最贴近失败原因的文案（全部归档 / 全部非压缩包 / 全部超大）。
        for item in sorted(normalized, key=lambda entry: -int(entry.get("file_id") or 0)):
            if item.get("archived"):
                continue
            if not item.get("supported"):
                raise GameBananaError("没有可安装的压缩包（仅支持 zip / 7z / rar）")
            raise GameBananaError("文件体积超出安装上限（最大 2 GiB）")
        raise GameBananaError("该 Mod 的文件均已归档，无法安装")
    installable.sort(key=_file_sort_key)
    return installable[0]


async def resolve_download(mod_id: Any, file_id: Any = None) -> Dict[str, Any]:
    """解析安装所需的下载直链 / 文件名 / 体积 / 分析状态。"""
    mod_id_value = _normalize_id(mod_id, "Mod ID")
    detail = await get_mod(mod_id_value)
    files = detail.get("files")
    file_items = [item for item in files if isinstance(item, Mapping)] if isinstance(files, list) else []
    chosen = choose_file(file_items, file_id)
    warnings: List[str] = []
    if not chosen.get("analysis_clean"):
        warnings.append("该文件尚未通过 GameBanana 安全分析，请只安装可信来源")
    return {
        "source": "gamebanana",
        "mod_id": int(detail.get("id") or mod_id_value),
        "name": str(detail.get("name") or ""),
        "game_id": int(detail.get("game_id") or 0),
        "game_name": str(detail.get("game_name") or ""),
        "page_url": str(detail.get("page_url") or ""),
        "description": str(detail.get("description") or ""),
        "icon": str(detail.get("icon") or ""),
        "images": list(detail.get("images") or []),
        "author": str(detail.get("author") or ""),
        "category": str(detail.get("category") or ""),
        "downloads": int(detail.get("downloads") or 0),
        "updated": str(detail.get("updated") or ""),
        "file_id": int(chosen.get("file_id") or 0),
        "filename": str(chosen.get("filename") or ""),
        "size_bytes": int(chosen.get("size_bytes") or 0),
        "download_url": str(chosen.get("download_url") or ""),
        "analysis_state": str(chosen.get("analysis_state") or ""),
        "analysis_clean": bool(chosen.get("analysis_clean")),
        "archived": bool(chosen.get("archived")),
        "files_count": len(file_items),
        "files": [dict(item) for item in file_items],
        "warnings": warnings,
    }
