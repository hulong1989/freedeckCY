# tianyi_share_resolver.py - 天翼云盘分享解析的纯 Python 兜底实现
#
# py_modules/node_fallback/tianyi_share_resolver.js（Node 子进程版）的替代：同一套兜底链路与请求
# 画像，但只用 aiohttp + 标准库，不再依赖 Node。链路：
#   1. 有提取码先 checkAccessCode.action 换 shareId；
#   2. getShareInfoByCodeV2.action 取 shareId / rootFileId / isFolder；
#   3. 仍缺 shareId 时从响应文本、最终 URL 正则提取；
#   4. listShareDir.action 取文件清单，空清单用 rootFileId 兜底单文件。
# 失败抛 ShareResolveError（稳定 code + 诊断 attempts）。不生成官方下载直链
# （accessToken+签名见 tianyi_client.fetch_download_url）；direct_url 仅在响应体
# 自带 fileDownloadUrl / downloadUrl 时填充。

from __future__ import annotations

import asyncio, contextlib, json, os, re, ssl, time
from dataclasses import dataclass
from pathlib import Path
from typing import AsyncIterator, Dict, Iterator, List, Mapping, Optional, Sequence, Tuple
from urllib.parse import parse_qs, urlencode, urlparse

import aiohttp

USER_AGENT = "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
SHARE_HOSTS = frozenset({"cloud.189.cn", "www.cloud.189.cn"})
BASE_URL = "https://cloud.189.cn"
CHECK_ACCESS_CODE_ENDPOINT = "/api/open/share/checkAccessCode.action"
SHARE_INFO_ENDPOINT = "/api/open/share/getShareInfoByCodeV2.action"
LIST_SHARE_DIR_ENDPOINT = "/api/open/share/listShareDir.action"
DEFAULT_TIMEOUT = 28.0
BODY_PREVIEW_LIMIT = 320
_JSONP_RE = re.compile(r"^\s*[\w.$]+\((?P<body>[\s\S]+)\)\s*;?\s*$")
_SHARE_ID_PATTERNS: Tuple[re.Pattern, ...] = (
    re.compile(r'"share[Ii][Dd]"\s*:\s*"(?P<id>[A-Za-z0-9_-]{4,})"'),
    re.compile(r"\bshare[Ii][Dd]\s*[:=]\s*['\"]?(?P<id>[A-Za-z0-9_-]{4,})['\"]?"),
    re.compile(r"[?&]shareId=(?P<id>[A-Za-z0-9_-]{4,})", re.IGNORECASE),
)
_INT_PREFIX_RE = re.compile(r"^\s*([+-]?\d+)")
_DIRECT_URL_KEYS = ("fileDownloadUrl", "downloadUrl")
_MISSING = object()

__all__ = [
    "ShareLink", "ShareResolveError", "build_headers", "build_tls_context", "detect_body_type",
    "extract_share_id_from_text", "get_deep_array", "get_deep_string", "map_files_from_payload",
    "parse_json_like", "parse_share_url", "request_text", "resolve_share", "resolve_share_result",
]

class ShareResolveError(RuntimeError):
    """分享解析失败异常。

    ``code`` 为稳定错误码：share_url_empty / cookie_empty / share_url_invalid /
    share_host_invalid / share_path_invalid / share_parse_failed_no_share_id /
    network_error / timeout / tls_error / share_resolve_failed（兜底）。
    ``diagnostics`` 带诊断信息（``attempts`` 请求尝试列表等）。
    """

    def __init__(self, message: str, *, code: str = "share_resolve_failed",
                 diagnostics: Optional[Mapping[str, object]] = None) -> None:
        super().__init__(str(message))
        self.code = str(code or "share_resolve_failed")
        self.diagnostics: Dict[str, object] = dict(diagnostics or {})

@dataclass(frozen=True)
class ShareLink:
    """解析后的天翼分享链接（share_url / host / share_code / pwd）。"""

    share_url: str
    host: str
    share_code: str
    pwd: str = ""

    def to_dict(self) -> Dict[str, str]:
        """转为前端/日志可用的普通 dict。"""
        return {"share_url": self.share_url, "host": self.host, "share_code": self.share_code, "pwd": self.pwd}

def parse_share_url(share_url: str) -> ShareLink:
    """解析天翼分享链接，返回 :class:`ShareLink`。

    支持 ``https://cloud.189.cn/t/<shareCode>[?pwd=xxxx]``、``https://www.cloud.189.cn/t/...``
    以及网页端 ``https://cloud.189.cn/web/share?code=<shareCode>[&pwd=xxxx]``（Python 版扩展）。
    失败抛 :class:`ShareResolveError`：空链接 ``share_url_empty``；非 http(s) 绝对地址
    ``share_url_invalid``；域名不符 ``share_host_invalid``；缺少 shareCode ``share_path_invalid``。
    """
    raw = str(share_url or "").strip()
    if not raw:
        raise ShareResolveError("分享链接为空", code="share_url_empty")
    parsed = urlparse(raw)
    scheme = str(parsed.scheme or "").strip().lower()
    host = str(parsed.hostname or "").strip().lower()
    if not host or scheme not in {"http", "https"}:
        raise ShareResolveError("分享链接格式无效", code="share_url_invalid")
    if host not in SHARE_HOSTS:
        raise ShareResolveError("仅支持 cloud.189.cn 分享链接", code="share_host_invalid")
    parts = [part for part in str(parsed.path or "").split("/") if part.strip()]
    query = parse_qs(str(parsed.query or ""), keep_blank_values=True)
    pwd = str(query.get("pwd", [""])[0] or "").strip()
    share_code = ""
    if len(parts) >= 2 and parts[0] == "web" and parts[1] == "share":
        share_code = str(query.get("code", [""])[0] or "").strip()
    elif len(parts) >= 2 and parts[0] == "t":
        share_code = parts[1].strip()
    if not share_code:
        raise ShareResolveError("分享链接缺少 shareCode", code="share_path_invalid")
    return ShareLink(share_url=raw, host=host, share_code=share_code, pwd=pwd)

def detect_body_type(text: str) -> str:
    """识别响应体类型：empty / json / jsonp / html / xml / text（对齐 JS 版）。"""
    raw = str(text or "").strip()
    if not raw:
        return "empty"
    head = raw[:120].lower()
    if raw.startswith("{") or raw.startswith("["):
        return "json"
    if _JSONP_RE.match(raw):
        return "jsonp"
    if raw.startswith("<"):
        return "html" if ("<!doctype html" in head or "<html" in head) else "xml"
    return "text"

def parse_json_like(text: str) -> object:
    """解析 JSON 或 JSONP 文本；无法解析时返回 ``None``（对齐 JS parseJsonLike）。"""
    raw = str(text or "").strip()
    if not raw:
        return None
    try:
        return json.loads(raw)
    except Exception:
        pass
    jsonp = _JSONP_RE.match(raw)
    if not jsonp:
        return None
    try:
        return json.loads(str(jsonp.group("body") or "").strip())
    except Exception:
        return None

def _iter_deep_entries(payload: object) -> Iterator[Tuple[object, object]]:
    """按 JS 版 getDeepString/getDeepArray 顺序产出 (key, value)。

    栈式深度遍历：数组先展开元素，同一对象只访问一次；顺序与 JS 实现一致。
    """
    stack: List[object] = [payload]
    visited: set = set()
    while stack:
        current = stack.pop()
        if not isinstance(current, (dict, list)) or id(current) in visited:
            continue
        visited.add(id(current))
        if isinstance(current, list):
            stack.extend(item for item in current if isinstance(item, (dict, list)))
            continue
        for raw_key, raw_value in current.items():
            yield raw_key, raw_value
            if isinstance(raw_value, (dict, list)):
                stack.append(raw_value)

def _wanted(keys: Sequence[str]) -> set:
    return {str(key or "").strip().lower() for key in keys if str(key or "").strip()}

def get_deep_string(payload: object, keys: Sequence[str]) -> str:
    """在任意层级查找 keys（忽略大小写），返回首个非空字符串值；找不到返回 ``""``。"""
    wanted = _wanted(keys)
    if not wanted or not isinstance(payload, (dict, list)):
        return ""
    for raw_key, raw_value in _iter_deep_entries(payload):
        if str(raw_key or "").strip().lower() in wanted:
            text = str(raw_value or "").strip()
            if text:
                return text
    return ""

def get_deep_array(payload: object, keys: Sequence[str]) -> List[object]:
    """在任意层级查找 keys（忽略大小写）对应的数组；找不到返回 ``[]``。"""
    wanted = _wanted(keys)
    if not wanted or not isinstance(payload, (dict, list)):
        return []
    for raw_key, raw_value in _iter_deep_entries(payload):
        if str(raw_key or "").strip().lower() in wanted and isinstance(raw_value, list):
            return list(raw_value)
    return []

def extract_share_id_from_text(text: str) -> str:
    """从 HTML/JSON/URL 文本中正则提取 shareId；找不到返回 ``""``（对齐 JS 版）。"""
    raw = str(text or "")
    if not raw:
        return ""
    for pattern in _SHARE_ID_PATTERNS:
        matched = pattern.search(raw)
        if matched:
            share_id = str(matched.group("id") or "").strip()
            if share_id:
                return share_id
    return ""

def _short_text(text: object, limit: int = BODY_PREVIEW_LIMIT) -> str:
    """裁剪长文本并转单行，避免日志/诊断污染（对齐 JS shortText）。"""
    raw = str(text or "").replace("\r", "\\r").replace("\n", "\\n")
    return raw if len(raw) <= int(limit) else raw[: int(limit)] + "..."

def _as_int(value: object, default: int = 0) -> int:
    """模拟 JS ``Number.parseInt(String(value), 10)``：取数字前缀，失败用默认值。"""
    matched = _INT_PREFIX_RE.match(str(value if value is not None else ""))
    try:
        return int(matched.group(1)) if matched else int(default)
    except Exception:
        return int(default)

def _to_folder_flag(value: object) -> bool:
    """把 ``1`` / ``true``（忽略大小写与空白）视为文件夹。"""
    return str(value if value is not None else "").strip().lower() in {"1", "true"}

def _lookup(payload: object, key: str) -> object:
    """按精确键再按忽略大小写键取值；缺失返回 :data:`_MISSING`。"""
    if not isinstance(payload, dict):
        return _MISSING
    if key in payload:
        return payload[key]
    target = str(key or "").strip().lower()
    for raw_key, raw_value in payload.items():
        if str(raw_key or "").strip().lower() == target:
            return raw_value
    return _MISSING

def _first_truthy(payload: object, keys: Sequence[str]) -> object:
    """返回首个 JS 真值字段；全部缺失/为空返回 ``None``。"""
    for key in keys:
        value = _lookup(payload, key)
        if value is not _MISSING and value is not None and bool(value):
            return value
    return None

def _extract_direct_url(payload: object) -> str:
    """从响应体中提取 http(s) 下载直链；没有则返回 ``""``。"""
    text = str(_first_truthy(payload, _DIRECT_URL_KEYS) or "").strip()
    return text if text.lower().startswith(("http://", "https://")) else ""

def build_headers(cookie: str, extra_headers: Optional[Mapping[str, str]] = None) -> Dict[str, str]:
    """构建分享接口请求头（对齐 JS buildHeaders）。

    默认 ``User-Agent`` / ``Accept: application/json;charset=UTF-8`` / ``Cookie``；
    ``extra_headers`` 可追加 ``Sign-Type`` 等画像头并覆盖同名默认值。
    """
    headers: Dict[str, str] = {
        "User-Agent": USER_AGENT,
        "Accept": "application/json;charset=UTF-8",
        "Cookie": str(cookie or ""),
    }
    for raw_key, raw_value in (extra_headers or {}).items():
        key = str(raw_key or "").strip()
        if key:
            headers[key] = str(raw_value if raw_value is not None else "")
    return headers

def _build_query_url(endpoint: str, params: Mapping[str, object]) -> str:
    """拼接 ``BASE_URL + endpoint + ?query``（与 JS 版 URL 构造一致）。"""
    query = urlencode({str(key): str(value) for key, value in params.items() if value is not None})
    return f"{BASE_URL}{endpoint}?{query}" if query else f"{BASE_URL}{endpoint}"

def _now_ms() -> int:
    """毫秒时间戳（noCache 参数；测试可 monkeypatch）。"""
    return int(time.time() * 1000)

def build_tls_context() -> ssl.SSLContext:
    """构建 TLS 上下文：优先复用 :func:`tianyi_client.build_tls_context`。

    与 tianyi_client 的 CA 选择逻辑一致（内置 cacert.pem 优先，兼容 SteamOS 证书链），
    延迟导入避免循环依赖；失败时退化到本目录 ``cacert.pem``，再退系统默认 CA。
    """
    try:
        from tianyi_client import build_tls_context as shared_builder  # 延迟导入，避免循环依赖
        try:
            return shared_builder()
        except Exception:
            pass
    except Exception:
        pass
    bundled = Path(__file__).resolve().with_name("cacert.pem")
    try:
        if bundled.is_file():
            return ssl.create_default_context(cafile=str(bundled))
    except Exception:
        pass
    return ssl.create_default_context()

@contextlib.asynccontextmanager
async def _open_session(timeout: float) -> AsyncIterator[aiohttp.ClientSession]:
    """创建带 TLS 修复的 aiohttp 会话（对齐 tianyi_client._create_session）。"""
    connector = aiohttp.TCPConnector(ssl=build_tls_context())
    session = aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=float(timeout)), connector=connector)
    try:
        yield session
    finally:
        await session.close()

async def request_text(
    url: str,
    cookie: str,
    extra_headers: Optional[Mapping[str, str]] = None,
    *,
    session: Optional[aiohttp.ClientSession] = None,
    timeout: float = DEFAULT_TIMEOUT,
) -> Dict[str, object]:
    """GET 一个分享接口地址，返回 ``{status, url, text, body_type, payload}``。

    ``url`` 是跟随重定向后的最终地址（对齐 JS ``response.url``）；``body_type`` /
    ``payload`` 由 :func:`detect_body_type` / :func:`parse_json_like` 得出。
    传入 ``session`` 复用连接池/cookie（也用于测试注入假会话），否则临时建会话并关闭。
    TLS 证书错误抛 ``tls_error``、超时抛 ``timeout``、其余连接错误抛 ``network_error``。
    """
    headers = build_headers(cookie, extra_headers)
    active = session
    owns_session = active is None
    if active is None:
        connector = aiohttp.TCPConnector(ssl=build_tls_context())
        active = aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=float(timeout)), connector=connector)
    try:
        async with active.get(str(url), headers=headers, allow_redirects=True) as response:
            text = await response.text()
            return {"status": int(getattr(response, "status", 0) or 0),
                    "url": str(getattr(response, "url", "") or url), "text": text,
                    "body_type": detect_body_type(text), "payload": parse_json_like(text)}
    except aiohttp.ClientConnectorCertificateError as exc:
        raise ShareResolveError(f"TLS证书校验失败: {exc}", code="tls_error", diagnostics={"url": str(url)}) from exc
    except aiohttp.ClientSSLError as exc:
        raise ShareResolveError(f"TLS连接失败: {exc}", code="tls_error", diagnostics={"url": str(url)}) from exc
    except asyncio.TimeoutError as exc:
        raise ShareResolveError(f"请求超时: {url}", code="timeout", diagnostics={"url": str(url)}) from exc
    except aiohttp.ClientError as exc:
        raise ShareResolveError(f"网络请求失败: {exc}", code="network_error", diagnostics={"url": str(url)}) from exc
    finally:
        if owns_session and active is not None:
            await active.close()

def map_files_from_payload(payload: object, *, folder_path: str = "") -> List[Dict[str, object]]:
    """从 listShareDir 响应中提取文件列表（对齐 JS mapFilesFromPayload）。

    返回规范化 dict：``file_id`` / ``file_name`` / ``size`` / ``is_folder`` / ``direct_url``。
    行内 id 支持 ``id`` / ``fileId``，名称支持 ``name`` / ``fileName``（缺省 ``file-<id>``），
    大小接受字符串并下限 0，文件夹判定 ``1`` / ``true``；``direct_url`` 仅在行内自带
    ``fileDownloadUrl`` / ``downloadUrl`` 时填充，否则为空串。

    现网 listShareDir 把子目录单独放在 ``fileListAO.folderList``（行内没有 ``isFolder``
    字段）；这里与 ``fileList`` 一并收进结果并标记 ``is_folder=True``，否则目录分享
    的整层子目录会丢失。

    ``folder_path`` 非空（递归列子目录）时，额外带 ``path`` / ``folder_path`` 相对路径
    字段；顶层条目保持旧的 5 字段结构，与 JS 信封兼容。
    """
    base_folder = str(folder_path or "").replace("\\", "/").strip("/")

    def _attach_path(entry: Dict[str, object]) -> Dict[str, object]:
        if base_folder:
            entry["path"] = f"{base_folder}/{entry['file_name']}"
            entry["folder_path"] = base_folder
        return entry

    files: List[Dict[str, object]] = []
    for row in get_deep_array(payload, ("fileList", "files", "rows", "list")):
        if not isinstance(row, dict):
            continue
        file_id = str(_first_truthy(row, ("id", "fileId")) or "").strip()
        if not file_id:
            continue
        name_value = _first_truthy(row, ("name", "fileName"))
        size_value = _lookup(row, "size")
        if size_value is _MISSING or size_value is None:
            size_value = _lookup(row, "fileSize")
        folder_value = _lookup(row, "isFolder")
        files.append(_attach_path({
            "file_id": file_id,
            "file_name": str(name_value) if name_value is not None else f"file-{file_id}",
            "size": max(0, _as_int(None if size_value is _MISSING else size_value, 0)),
            "is_folder": _to_folder_flag(None if folder_value is _MISSING else folder_value),
            "direct_url": _extract_direct_url(row),
        }))
    for row in get_deep_array(payload, ("folderList",)):
        if not isinstance(row, dict):
            continue
        folder_id = str(_first_truthy(row, ("id", "fileId", "folderId")) or "").strip()
        if not folder_id:
            continue
        name_value = _first_truthy(row, ("name", "fileName"))
        files.append(_attach_path({
            "file_id": folder_id,
            "file_name": str(name_value) if name_value is not None else f"folder-{folder_id}",
            "size": 0,
            "is_folder": True,
            "direct_url": "",
        }))
    return files

def _payload_object(payload: object) -> object:
    """JS ``payload && typeof payload === "object" ? payload : {}``（数组也算对象）。"""
    return payload if isinstance(payload, (dict, list)) else {}

def _payload_keys(payload: object) -> List[str]:
    """诊断用的顶层键列表（数组返回下标）。"""
    if isinstance(payload, dict):
        return [str(key) for key in payload.keys()]
    if isinstance(payload, list):
        return [str(index) for index in range(len(payload))]
    return []

def _append_attempt(
    attempts: List[Dict[str, object]],
    *,
    step: str,
    endpoint: str,
    ok: bool,
    resp: Optional[Mapping[str, object]] = None,
    status: object = 0,
    message: str = "",
    share_id: str = "",
) -> None:
    """记录一次分享解析尝试（对齐 JS appendAttempt 字段与默认值）。"""
    item: Dict[str, object] = {"ok": bool(ok), "status": _as_int(status, 0),
                               "endpoint": str(endpoint or ""), "step": str(step or "")}
    if message:
        item["message"] = _short_text(message)
    if resp is not None:
        body_type = str(resp.get("body_type", "") or "")
        body_preview = str(resp.get("text", "") or "")
        if body_type:
            item["body_type"] = body_type
        if body_preview:
            item["body_preview"] = _short_text(body_preview)
    if share_id:
        item["share_id"] = str(share_id)
    attempts.append(item)

async def _request_step(
    attempts: List[Dict[str, object]],
    url: str,
    cookie: str,
    *,
    session: Optional[aiohttp.ClientSession],
    extra_headers: Optional[Mapping[str, str]] = None,
) -> Dict[str, object]:
    """执行一次请求；失败时把已有 attempts 挂到异常诊断上（便于排障）。"""
    try:
        return await request_text(url, cookie, extra_headers, session=session)
    except ShareResolveError as exc:
        exc.diagnostics.setdefault("attempts", attempts)
        exc.diagnostics.setdefault("url", url)
        raise

async def _resolve_with_session(
    share_url: str,
    link: ShareLink,
    cookie: str,
    *,
    session: Optional[aiohttp.ClientSession],
    target_name: str = "",
) -> Dict[str, object]:
    """在给定 aiohttp 会话上执行 JS 版同序兜底链，返回规范化结果。"""
    no_cache = str(_now_ms())
    attempts: List[Dict[str, object]] = []
    share_id = ""
    root_file_id = ""
    share_id_source = ""
    is_folder = False
    info_payload: object = {}
    check_payload: object = {}

    # 1) 有提取码时先 checkAccessCode 换 shareId（与 JS 版一致）。
    if link.pwd:
        check_url = _build_query_url(CHECK_ACCESS_CODE_ENDPOINT,
                                     {"noCache": no_cache, "shareCode": link.share_code, "accessCode": link.pwd})
        check_resp = await _request_step(attempts, check_url, cookie, session=session)
        check_payload = _payload_object(check_resp.get("payload"))
        share_id = get_deep_string(check_payload, ("shareId", "shareID", "shareid")) or share_id
        if share_id:
            share_id_source = "check_access_code"
        _append_attempt(attempts, step="check_access_code_primary_py", endpoint=CHECK_ACCESS_CODE_ENDPOINT,
                        ok=bool(share_id), resp=check_resp, status=check_resp.get("status"), share_id=share_id)
    else:
        _append_attempt(attempts, step="check_access_code_primary_py", endpoint=CHECK_ACCESS_CODE_ENDPOINT,
                        ok=False, status=0, message="pwd_missing_skip")

    # 2) getShareInfoByCodeV2 获取 shareId / rootFileId / isFolder。
    info_url = _build_query_url(SHARE_INFO_ENDPOINT, {"noCache": no_cache, "shareCode": link.share_code})
    info_resp = await _request_step(attempts, info_url, cookie, session=session)
    info_payload = _payload_object(info_resp.get("payload"))
    payload_share_id = get_deep_string(info_payload, ("shareId", "shareID", "shareid"))
    if payload_share_id:
        share_id = payload_share_id
        share_id_source = "info_payload"
    root_file_id = get_deep_string(info_payload, ("fileId", "fileID", "fileid")) or root_file_id
    folder_text = get_deep_string(info_payload, ("isFolder",))
    if folder_text:
        is_folder = _to_folder_flag(folder_text)
    _append_attempt(attempts, step="get_share_info_py", endpoint=SHARE_INFO_ENDPOINT,
                    ok=bool(share_id), resp=info_resp, status=info_resp.get("status"), share_id=share_id)

    # 3) 文本 / 最终 URL 兜底提取 shareId（与 JS 版一致）。
    if not share_id:
        share_id = extract_share_id_from_text(str(info_resp.get("text", "")))
        if share_id:
            share_id_source = "info_body"
    if not share_id:
        share_id = extract_share_id_from_text(str(info_resp.get("url", "")))
        if share_id:
            share_id_source = "final_url"
    if not root_file_id:
        root_file_id = share_id
    if not share_id:
        raise ShareResolveError(
            "分享解析失败：未获取shareId", code="share_parse_failed_no_share_id",
            diagnostics={"share_code": link.share_code, "share_url": share_url, "attempts": attempts,
                         "check_payload_keys": _payload_keys(check_payload),
                         "info_payload_keys": _payload_keys(info_payload)},
        )

    # 4) listShareDir 拉文件清单：文件夹/单文件使用不同请求画像（对齐 JS 版）。
    # 注意：文件夹分享的列表必须用 root_file_id（info.fileId）作 fileId/shareDirFileId；
    # 现网误用 shareId 会返回 400 FileNotFound（"checkShareFileReadRight() ... file not found"）。
    list_root_id = root_file_id or share_id
    if is_folder:
        list_params = dict(noCache=no_cache, pageNum="1", pageSize="60", fileId=list_root_id,
                           shareDirFileId=list_root_id, isFolder="true", shareId=share_id, shareMode="1",
                           iconOption="5", orderBy="lastOpTime", descending="true", accessCode=link.pwd)
    else:
        list_params = dict(noCache=no_cache, fileId=root_file_id or share_id, shareMode="1",
                           isFolder="false", shareId=share_id, iconOption="5", pageNum="1",
                           pageSize="10", accessCode=link.pwd)
    list_resp = await _request_step(attempts, _build_query_url(LIST_SHARE_DIR_ENDPOINT, list_params),
                                    cookie, session=session, extra_headers={"Sign-Type": "1"})
    list_payload = _payload_object(list_resp.get("payload"))
    list_status = _as_int(list_resp.get("status"), 0)
    _append_attempt(attempts, step="list_share_dir_py", endpoint=LIST_SHARE_DIR_ENDPOINT,
                    ok=200 <= list_status < 400, resp=list_resp, status=list_status, share_id=share_id)

    files = map_files_from_payload(list_payload)
    if not files and root_file_id and not is_folder:
        files.append({
            "file_id": str(root_file_id),
            "file_name": get_deep_string(info_payload, ("name", "fileName")) or "single-file",
            "size": max(0, _as_int(get_deep_string(info_payload, ("size", "fileSize")), 0)),
            "is_folder": False,
            "direct_url": _extract_direct_url(info_payload),
        })

    # 4a) 根目录分页：folderList 同样按 60 条/页返回（如 PS3 根目录有 180 个 CHxxx），
    # 目标目录可能在第 2/3 页；只拉第 1 页会漏掉 target 并把无关目录全部扫描。
    if is_folder:
        root_page = 2
        root_page_one_count = len(files)
        while root_page <= 10 and root_page_one_count >= 60:
            root_params = dict(list_params)
            root_params["pageNum"] = str(root_page)
            try:
                root_resp = await _request_step(
                    attempts,
                    _build_query_url(LIST_SHARE_DIR_ENDPOINT, root_params),
                    cookie,
                    session=session,
                    extra_headers={"Sign-Type": "1"},
                )
            except ShareResolveError as exc:
                _append_attempt(
                    attempts, step="list_share_dir_page_py", endpoint=LIST_SHARE_DIR_ENDPOINT,
                    ok=False, status=0, message=str(exc), share_id=share_id,
                )
                break
            root_payload = _payload_object(root_resp.get("payload"))
            root_status = _as_int(root_resp.get("status"), 0)
            _append_attempt(
                attempts, step="list_share_dir_page_py", endpoint=LIST_SHARE_DIR_ENDPOINT,
                ok=200 <= root_status < 400, resp=root_resp, status=root_status,
                share_id=share_id,
            )
            root_items = map_files_from_payload(root_payload)
            if not root_items:
                break
            known_ids = {str(item.get("file_id", "") or "") for item in files}
            fresh_items = [
                item for item in root_items
                if str(item.get("file_id", "") or "") not in known_ids
            ]
            if not fresh_items:
                break
            files.extend(fresh_items)
            if len(root_items) < 60:
                break
            root_page += 1

    # 4b) 文件夹分享递归：folderList 只是首层，需按目录 id 继续 listShareDir。
    # 目标为目录名时（如 PS3 openpath=CH097）只展开该目录及其后代；否则按 BFS
    # 有界展开（<=24 个目录、每目录 <=10 页），找不到目标就返回已扫描部分。
    wanted = os.path.basename(str(target_name or "").replace("\\", "/")).strip().lower()
    folder_queue = [item for item in files if bool(item.get("is_folder", False))]
    seen_ids = {str(item.get("file_id", "") or "") for item in files}
    target_folder = next(
        (
            item
            for item in folder_queue
            if wanted and str(item.get("file_name", "")).strip().lower() == wanted
        ),
        None,
    )
    if target_folder is not None:
        folder_queue = [target_folder]
    leaf_hit = any(
        not bool(item.get("is_folder", False))
        and wanted
        and str(item.get("file_name", "")).strip().lower() == wanted
        for item in files
    )
    listed_folders = 0
    while folder_queue and listed_folders < 24 and (target_folder is not None or not leaf_hit):
        folder = folder_queue.pop(0)
        folder_id = str(folder.get("file_id", "") or "").strip()
        if not folder_id:
            continue
        listed_folders += 1
        page_num = 1
        while page_num <= 10:
            folder_params = {
                "noCache": no_cache,
                "pageNum": str(page_num),
                "pageSize": "60",
                "fileId": folder_id,
                "shareDirFileId": folder_id,
                "isFolder": "true",
                "shareId": share_id,
                "shareMode": "1",
                "iconOption": "5",
                "orderBy": "lastOpTime",
                "descending": "true",
                "accessCode": link.pwd,
            }
            try:
                folder_resp = await _request_step(
                    attempts,
                    _build_query_url(LIST_SHARE_DIR_ENDPOINT, folder_params),
                    cookie,
                    session=session,
                    extra_headers={"Sign-Type": "1"},
                )
            except ShareResolveError as exc:
                _append_attempt(
                    attempts, step="list_folder_py", endpoint=LIST_SHARE_DIR_ENDPOINT,
                    ok=False, status=0, message=str(exc), share_id=share_id,
                )
                break
            folder_payload = _payload_object(folder_resp.get("payload"))
            folder_status = _as_int(folder_resp.get("status"), 0)
            _append_attempt(
                attempts, step="list_folder_py", endpoint=LIST_SHARE_DIR_ENDPOINT,
                ok=200 <= folder_status < 400, resp=folder_resp, status=folder_status,
                share_id=share_id,
            )
            folder_rel = (
                str(folder.get("path", "") or "").strip("/")
                or str(folder.get("file_name", "") or "").strip().strip("/")
            )
            children = map_files_from_payload(folder_payload, folder_path=folder_rel)
            if not children:
                break
            added = 0
            for child in children:
                child_id = str(child.get("file_id", "") or "").strip()
                if not child_id or child_id in seen_ids:
                    continue
                seen_ids.add(child_id)
                files.append(child)
                added += 1
                if bool(child.get("is_folder", False)):
                    if wanted and str(child.get("file_name", "")).strip().lower() == wanted:
                        target_folder = child
                        folder_queue = [child]
                    else:
                        folder_queue.append(child)
                elif wanted and str(child.get("file_name", "")).strip().lower() == wanted:
                    leaf_hit = True
            if leaf_hit and target_folder is None:
                break
            if added == 0 or len(children) < 60:
                break
            page_num += 1

    primary: Mapping[str, object] = files[0] if files else {
        "file_id": str(root_file_id or share_id), "file_name": "", "size": 0,
        "is_folder": False, "direct_url": "",
    }

    # 5) 规范化结果 + 诊断 attempts（字段对齐 JS 返回，并补 file_* 快捷字段）。
    return {
        "ok": True, "share_url": share_url, "share_code": link.share_code, "pwd": link.pwd,
        "share_id": share_id, "root_file_id": root_file_id, "is_folder": bool(is_folder),
        "file_id": str(primary.get("file_id", "") or ""),
        "file_name": str(primary.get("file_name", "") or ""),
        "size": _as_int(primary.get("size"), 0),
        "direct_url": str(primary.get("direct_url", "") or ""),
        "files": files,
        "diagnostics": {"attempts": attempts, "share_id_source": share_id_source or "info_payload",
                        "check_payload_keys": _payload_keys(check_payload),
                        "info_payload_keys": _payload_keys(info_payload),
                        "folders_listed": listed_folders},
    }

async def resolve_share(
    share_url: str,
    cookie: str,
    *,
    timeout: float = DEFAULT_TIMEOUT,
    session: Optional[aiohttp.ClientSession] = None,
    target_name: str = "",
) -> Dict[str, object]:
    """解析天翼分享链接，返回规范化 dict；失败抛 :class:`ShareResolveError`。

    兜底链与 py_modules/node_fallback/tianyi_share_resolver.js 一致：有提取码先 checkAccessCode，再
    getShareInfoByCodeV2；仍无 shareId 时从响应文本 / 最终 URL 正则提取；最后
    listShareDir，空清单用 rootFileId 兜底单文件。

    返回字段：``ok``（成功恒 True）、``share_url`` / ``share_code`` / ``pwd``、
    ``share_id`` / ``root_file_id``、``is_folder``（分享根是否文件夹，对齐 JS isFolder）、
    ``files``（元素 ``{file_id, file_name, size, is_folder, direct_url}``）、
    ``file_id`` / ``file_name`` / ``size`` / ``direct_url``（主文件即 ``files[0]`` 的快捷
    字段；``direct_url`` 仅接口自带直链时非空），以及 ``diagnostics``（attempts、
    share_id_source：info_payload / check_access_code / info_body / final_url）。
    ``session`` 复用连接池/cookie（测试可注入假会话）；``timeout`` 仅在内部自建会话时生效。
    """
    raw_url = str(share_url or "").strip()
    if not raw_url:
        raise ShareResolveError("分享链接为空", code="share_url_empty")
    cookie_text = str(cookie or "").strip()
    if not cookie_text:
        raise ShareResolveError("cookie 为空", code="cookie_empty")
    link = parse_share_url(raw_url)
    if session is not None:
        return await _resolve_with_session(
            raw_url, link, cookie_text, session=session, target_name=target_name
        )
    async with _open_session(timeout) as own_session:
        return await _resolve_with_session(
            raw_url, link, cookie_text, session=own_session, target_name=target_name
        )

async def resolve_share_result(
    share_url: str,
    cookie: str,
    *,
    timeout: float = DEFAULT_TIMEOUT,
    session: Optional[aiohttp.ClientSession] = None,
    target_name: str = "",
) -> Dict[str, object]:
    """JS 兼容信封：不抛异常，返回 ``{ok, data|error, diagnostics}``。

    成功结构对齐 Node 版 ``tianyi_share_resolver.js`` 的 stdout JSON：
    ``{"ok": true, "data": {"share_code","share_id","pwd","files":
    [{"file_id","name","size","is_folder"}]}, "diagnostics":{"attempts":[...]}}``，
    便于 tianyi_client 在保留 Node 兜底的同时切换到纯 Python 实现；失败返回
    ``{"ok": false, "error": code, "message": ..., "diagnostics": ...}``。
    """
    try:
        data = await resolve_share(
            share_url, cookie, timeout=timeout, session=session, target_name=target_name
        )
    except ShareResolveError as exc:
        return {"ok": False, "error": exc.code, "message": str(exc), "diagnostics": dict(exc.diagnostics)}
    except Exception as exc:  # 兜底：内部异常也不冒泡，避免变成进程崩溃
        return {"ok": False, "error": "share_resolver_exception",
                "message": f"{type(exc).__name__}: {exc}", "diagnostics": {}}
    files: List[Dict[str, object]] = []
    for item in (data.get("files") or []):
        if not isinstance(item, dict):
            continue
        entry: Dict[str, object] = {
            "file_id": str(item.get("file_id", "") or ""),
            "name": str(item.get("file_name", "") or ""),
            "size": _as_int(item.get("size"), 0),
            "is_folder": bool(item.get("is_folder", False)),
        }
        path_text = str(item.get("path", "") or "").strip()
        folder_text = str(item.get("folder_path", "") or "").strip()
        if path_text:
            entry["path"] = path_text
        if folder_text:
            entry["folder_path"] = folder_text
        files.append(entry)
    diagnostics = data.get("diagnostics")
    return {
        "ok": True,
        "data": {"share_code": str(data.get("share_code", "") or ""),
                 "share_id": str(data.get("share_id", "") or ""),
                 "pwd": str(data.get("pwd", "") or ""), "files": files},
        "diagnostics": {"attempts": diagnostics.get("attempts", []) if isinstance(diagnostics, dict) else []},
    }
