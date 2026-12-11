# xunlei_client.py - 迅雷网盘（pan.xunlei.com）分享解析与直链客户端
#
# 该模块只依赖标准库 + aiohttp，纯异步实现迅雷分享链接解析、目录递归、分页列表与
# 文件直链获取，供插件安装链路（自定义源导入）复用。
#
# 设计要点：
# - 所有 HTTP 请求统一走 `_request_json`，错误统一映射为 XunleiApiError(code/status/
#   stage/diagnostics)，测试可 monkeypatch `_request_json` 或 `_http_json_once`，完全不联网；
# - 分享解析复用 tianyi_client 的 ResolvedShare / ResolvedFile，便于安装链路统一处理；
# - 迅雷分享 API 需要短时 captcha token：token 由 MD5 盐链签名在本地生成，等价于
#   官方网页 / gopeed 扩展的 captchaSign，不需要账号密码；
# - Authorization / Cookie 都是可选项：公开分享不登录即可解析；用户手动填入后，解析/取直链
#   的请求会带上它们（401/403 时由上层提示重新填写）；
# - device_id 可由调用方传入；不传时自动生成 32 位 hex。本模块不写磁盘、不持久化任何凭据，
#   device_id 是否复用由调用方决定（解析结果 ctx["device_id"] 可随任务上下文持久化）。
# - 永不把 Authorization / Cookie 写进日志或异常的 diagnostics。

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import re
import ssl
import time
from typing import Any, Dict, List, Mapping, Optional, Tuple
from urllib.parse import parse_qs, unquote, urlparse

import aiohttp

from tianyi_client import ResolvedFile, ResolvedShare

_LOGGER = logging.getLogger("freedeckcy")

XUNLEI_CLIENT_REV = "2026-12-11.1"

# ---------------------------------------------------------------------------
# 公开常量（对齐 pan.xunlei.com 网页端 / gopeed-extension-xunlei 参考实现）
# ---------------------------------------------------------------------------

# 云盘 API 根地址与账号体系（验证码）地址。
XUNLEI_API_BASE = "https://api-pan.xunlei.com/drive/v1"
XUNLEI_CAPTCHA_API = "https://xluser-ssl.xunlei.com/v1/shield/captcha/init"
# 网页端使用的客户端凭据；captcha_sign 必须与它保持一致。
XUNLEI_CLIENT_ID = "Xqp0kJBXWhwaTpB6"
XUNLEI_CLIENT_VERSION = "1.92.89"
XUNLEI_PACKAGE_NAME = "pan.xunlei.com"
# 分享页 Referer 与网页端 Chrome UA（不要带 xunlei/electron 标记，分享接口更稳）。
XUNLEI_REFERER = "https://pan.xunlei.com/"
XUNLEI_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)
# 下载直链属于签名 CDN 地址，下载时带网页 UA + Referer 即可（与参考实现一致）。
XUNLEI_DOWNLOAD_UA = XUNLEI_UA
XUNLEI_DOWNLOAD_REFERER = XUNLEI_REFERER

XUNLEI_SHARE_ACTION = "get:/drive/v1/share"
XUNLEI_FILES_ACTION = "get:/drive/v1/files"

# captcha_sign 的 MD5 盐链（顺序敏感，逐字对齐网页端）。
XUNLEI_CAPTCHA_SALTS: Tuple[str, ...] = (
    "q1FLg",
    "OECaw0higFYs7qCdOWvMEe",
    "1UQvF/CWht+RATnmBnyakvJFHL1jaAb8MRYvdVHQLZ",
    "OV+xWBsbnAehPNmDEUnjcVT",
    "bbuvyCYHdJwBOtJ8Cdeg",
    "9ROgxnyRfQInpATpkchBTZW",
    "vXA2EpRk8",
    "oEd",
    "QCBQwX/",
    "P5NlYzyVtGjJUI/dIzi+SOL+mf0Wl17",
    "7GRbxu7OmpasI841c66J",
    "PEVQN9w+A4wRbGoX",
    "CJ3yz0fu1kqhPDOyL438W",
    "tD75Q",
)

# 分享列表分页参数（迅雷单页上限 100）。
SHARE_PAGE_SIZE = 100
SHARE_MAX_PAGES_PER_FOLDER = 100
SHARE_MAX_FILES = 10000
SHARE_THUMBNAIL_SIZE = "SIZE_MEDIUM"
SHARE_SCENE = "NORMAL"

# 请求策略：保守超时 + 有限重试（分享接口偶发 5xx/网络抖动）。
_REQUEST_TIMEOUT = 20.0
_REQUEST_RETRIES = 2
_RETRY_BACKOFF = 0.4
_RETRYABLE_HTTP_STATUS = frozenset({408, 425, 429, 500, 502, 503, 504})

# 账号/登录态失效业务码（10/16/4121/4122 为 token 过期，401/403 为 HTTP 未授权）。
XUNLEI_AUTH_ERROR_CODES = frozenset({10, 16, 401, 403, 4121, 4122})
# captcha token 失效/缺失。
XUNLEI_CAPTCHA_ERROR_CODES = frozenset({9})

_XUNLEI_SHARE_HOSTS = frozenset({"pan.xunlei.com", "www.pan.xunlei.com"})
_SHARE_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,128}$")
_PASS_CODE_RE = re.compile(r"^[A-Za-z0-9]{1,16}$")
_DEVICE_ID_RE = re.compile(r"^[0-9a-f]{32}$")

_STAGE_RULES: Tuple[Tuple[str, str], ...] = (
    ("/shield/captcha/init", "captcha"),
    ("/share/file_info", "file_info"),
    ("/share/detail", "share_detail"),
    ("/share", "share"),
    ("/drive/v1/files", "files"),
)

_SSL_CONTEXT: Optional[ssl.SSLContext] = None
_last_request_at = 0.0
# 全局请求间隔（秒）；测试会 monkeypatch 为 0 保证离线用例毫秒级完成。
_MIN_REQUEST_INTERVAL = 0.15

# 允许空 Authorization 的映射：错误码 -> 补充说明（避免把凭据写进文案）。
_ERROR_HINTS: Dict[int, str] = {
    9: "验证码令牌失效，请重试",
    10: "登录凭证已过期，请重新填写 Authorization/Cookie",
    16: "登录凭证已过期，请重新填写 Authorization/Cookie",
    401: "未登录或登录已过期，请重新填写 Authorization/Cookie",
    403: "访问被拒绝，可能需要登录；请填写 Authorization/Cookie 后重试",
    4121: "登录凭证已过期，请重新填写 Authorization/Cookie",
    4122: "登录凭证已过期，请重新填写 Authorization/Cookie",
}


# ---------------------------------------------------------------------------
# 异常与通用小工具
# ---------------------------------------------------------------------------


class XunleiApiError(RuntimeError):
    """迅雷网盘接口异常（与 TianyiApiError / QuarkApiError 风格保持一致）。

    属性：
    - message：可读错误文案；
    - code：服务端业务码或 HTTP 状态码（可能为 None）；
    - status：HTTP 状态码（可能为 None）；
    - stage：出错阶段（parse_share_url/captcha/share/share_detail/file_info/auth/...）；
    - diagnostics：排障用上下文（绝不包含 Authorization/Cookie）。
    """

    def __init__(
        self,
        message: str,
        *,
        code: Optional[Any] = None,
        status: Optional[int] = None,
        stage: str = "",
        diagnostics: Optional[Dict[str, Any]] = None,
    ):
        text = str(message or "迅雷网盘请求失败")
        super().__init__(text)
        self.message = text
        self.code = code
        self.status = int(status) if status is not None else None
        self.diagnostics: Dict[str, Any] = dict(diagnostics or {})
        self.stage = str(stage or self.diagnostics.get("stage") or "").strip()
        if self.stage:
            self.diagnostics.setdefault("stage", self.stage)
        if self.code is not None:
            self.diagnostics.setdefault("code", self.code)
        if self.status is not None:
            self.diagnostics.setdefault("status", self.status)

    def to_dict(self) -> Dict[str, Any]:
        """转字典，方便日志/前端展示（diagnostics 已脱敏）。"""
        return {
            "message": self.message,
            "code": self.code,
            "status": self.status,
            "stage": self.stage,
            "diagnostics": self.diagnostics,
        }


def _coerce_code(value: Any) -> Optional[int]:
    """把业务码/状态码尽量转成 int。"""
    if value is None or isinstance(value, bool):
        return None
    try:
        return int(str(value).strip())
    except Exception:
        return None


def is_xunlei_auth_error(exc: BaseException) -> bool:
    """判断异常是否为登录态失效（供安装链路决定是否提示重新填写凭据）。"""
    if not isinstance(exc, XunleiApiError):
        return False
    if exc.stage in {"auth", "login"}:
        return True
    if exc.status in {401, 403}:
        return True
    code = _coerce_code(exc.code)
    return code in XUNLEI_AUTH_ERROR_CODES


def _is_captcha_error(exc: BaseException) -> bool:
    """判断是否 captcha token 失效（可换 token 重试一次）。"""
    if not isinstance(exc, XunleiApiError):
        return False
    if _coerce_code(exc.code) in XUNLEI_CAPTCHA_ERROR_CODES:
        return True
    detail = f"{exc.stage} {exc.message}".lower()
    return "captcha" in detail or "验证码" in detail


def _url_path(url: str) -> str:
    """只取 URL path，诊断里不要带 query（query 可能含 pass_code 等）。"""
    try:
        return urlparse(str(url or "")).path or ""
    except Exception:
        return ""


def _stage_from_url(url: str) -> str:
    """按接口 path 推断失败阶段。"""
    path = _url_path(url)
    for keyword, stage in _STAGE_RULES:
        if path == keyword or path.endswith(keyword):
            return stage
    return "api"


def _short_text(value: Any, limit: int = 200) -> str:
    """裁剪文本并转单行，避免日志/诊断污染。"""
    raw = str(value or "").replace("\r", "\\r").replace("\n", "\\n")
    return raw if len(raw) <= limit else raw[:limit] + "..."


def _coerce_timeout(timeout: Optional[float]) -> float:
    """解析超时参数。"""
    try:
        value = float(timeout) if timeout is not None else float(_REQUEST_TIMEOUT)
    except Exception:
        value = float(_REQUEST_TIMEOUT)
    return value if value > 0 else float(_REQUEST_TIMEOUT)


async def _sleep(seconds: float) -> None:
    """可被测试 monkeypatch 的 sleep 包装。"""
    await asyncio.sleep(max(0.0, float(seconds)))


# ---------------------------------------------------------------------------
# URL / 凭据 / Header / device_id
# ---------------------------------------------------------------------------


def parse_xunlei_share_url(share_url: str) -> Tuple[str, str]:
    """解析迅雷分享链接，返回 (share_id, pass_code)。

    支持：
    - https://pan.xunlei.com/s/<share_id>
    - https://pan.xunlei.com/s/<share_id>?pwd=xxxx
    - https://www.pan.xunlei.com/s/<share_id>?pass_code=xxxx
    - 省略 scheme 的 pan.xunlei.com/s/<share_id>
    - 片段携带提取码：#pwd=xxxx / #/list/share?pwd=xxxx

    非法链接抛 XunleiApiError（stage=parse_share_url）。
    """
    raw = str(share_url or "").strip()
    if not raw:
        raise XunleiApiError("分享链接为空", stage="parse_share_url")

    candidate = raw
    if "://" not in candidate:
        candidate = "https://" + candidate.lstrip("/")

    parsed = urlparse(candidate)
    host = (parsed.netloc or "").split("@")[-1].split(":")[0].strip().lower().rstrip(".")
    if host not in _XUNLEI_SHARE_HOSTS:
        raise XunleiApiError(
            f"链接格式无效，仅支持 pan.xunlei.com 分享链接（当前 host={host or '空'}）",
            stage="parse_share_url",
        )

    path_parts = [unquote(part) for part in (parsed.path or "").split("/") if part.strip()]
    fragment = (parsed.fragment or "").strip()
    query = parse_qs(parsed.query or "", keep_blank_values=True)

    frag_query: Dict[str, List[str]] = {}
    frag_path = fragment
    if "?" in fragment:
        frag_path, frag_query_text = fragment.split("?", 1)
        frag_query = parse_qs(frag_query_text, keep_blank_values=True)

    share_id = ""
    if len(path_parts) >= 2 and path_parts[0].lower() == "s":
        share_id = str(path_parts[1]).strip()
    if not share_id and fragment:
        # 兼容 #/s/<share_id> 这类前端路由片段。
        frag_parts = [unquote(part) for part in frag_path.split("/") if part.strip()]
        for index, part in enumerate(frag_parts):
            if part.lower() == "s" and index + 1 < len(frag_parts):
                share_id = str(frag_parts[index + 1]).strip()
                break

    if not share_id:
        raise XunleiApiError("链接格式无效，缺少分享 ID（应为 /s/<share_id>）", stage="parse_share_url")
    if not _SHARE_ID_RE.match(share_id):
        raise XunleiApiError(f"链接格式无效，分享 ID 非法: {_short_text(share_id, 64)}", stage="parse_share_url")

    pass_code = ""
    for source in (query, frag_query):
        for key in ("pwd", "pass_code", "passcode"):
            values = source.get(key) or []
            if values and str(values[0]).strip():
                pass_code = str(values[0]).strip()
                break
        if pass_code:
            break
    if not pass_code and fragment and "=" in fragment and not frag_path.startswith("/"):
        # 裸片段：#pwd=xxxx
        bare_query = parse_qs(fragment, keep_blank_values=True)
        for key in ("pwd", "pass_code", "passcode"):
            values = bare_query.get(key) or []
            if values and str(values[0]).strip():
                pass_code = str(values[0]).strip()
                break
    if pass_code and not _PASS_CODE_RE.match(pass_code):
        raise XunleiApiError(f"提取码格式无效: {_short_text(pass_code, 32)}", stage="parse_share_url")
    return share_id, pass_code


def canonical_share_url(share_id: str, pass_code: str = "") -> str:
    """由 share_id / pass_code 还原规范分享链接（用于 ctx 持久化）。"""
    sid = str(share_id or "").strip()
    if not sid:
        return ""
    base = f"https://pan.xunlei.com/s/{sid}"
    pwd = str(pass_code or "").strip()
    return f"{base}?pwd={pwd}" if pwd else base


def generate_device_id() -> str:
    """生成 32 位 hex device_id（迅雷接口风控要求的设备标识）。"""
    return os.urandom(16).hex()


def resolve_device_id(device_id: str = "") -> str:
    """归一化调用方传入的 device_id；非法/空值自动生成新的。

    本函数不落盘：需要跨会话复用时由调用方从 ctx["device_id"] 等位置取回再传回。
    """
    value = str(device_id or "").strip().lower()
    if _DEVICE_ID_RE.match(value):
        return value
    return generate_device_id()


def normalize_cookie(raw: str) -> str:
    """归一化手动粘贴的 Cookie：去掉 ``Cookie:`` 前缀，换行/分号统一为 ``; ``。"""
    value = str(raw or "").strip()
    if not value:
        return ""
    value = re.sub(r"^cookie\s*:\s*", "", value, flags=re.IGNORECASE)
    header_match = re.search(r"(?:^|\r?\n)\s*cookie\s*:\s*([^\r\n]+)", value, flags=re.IGNORECASE)
    if header_match:
        value = header_match.group(1).strip()
    parts = [part.strip() for part in re.split(r"[\r\n;]+", value) if part.strip()]
    return "; ".join(parts)


def normalize_authorization(raw: str) -> str:
    """归一化 Authorization：接受 ``Bearer xxx``、裸 token、完整请求头行或 JSON 包装。"""
    value = str(raw or "").strip()
    if not value:
        return ""

    header_match = re.search(r"(?:^|\r?\n)\s*authorization\s*:\s*([^\r\n]+)", value, flags=re.IGNORECASE)
    if header_match:
        value = header_match.group(1).strip()
    elif value.startswith("{"):
        try:
            parsed = json.loads(value)
        except Exception:
            parsed = None
        if isinstance(parsed, Mapping):
            value = str(parsed.get("Authorization", parsed.get("authorization", "")) or "").strip()

    value = value.strip().strip("'\"")
    value = re.sub(r"^authorization\s*:\s*", "", value, flags=re.IGNORECASE).strip()
    if not value:
        return ""
    if re.match(r"^(Bearer|Basic|Digest|Token)\s+\S", value, flags=re.IGNORECASE):
        return value
    return "Bearer " + value


def xunlei_headers(
    captcha_token: str = "",
    device_id: str = "",
    authorization: str = "",
    cookie: str = "",
    *,
    user_agent: str = XUNLEI_UA,
) -> Dict[str, str]:
    """构建迅雷接口请求头（可选 Authorization/Cookie，绝不记录日志）。"""
    headers: Dict[str, str] = {
        "Accept": "application/json, text/plain, */*",
        "User-Agent": str(user_agent or XUNLEI_UA),
        "X-Client-Id": XUNLEI_CLIENT_ID,
        "X-Client-Version": XUNLEI_CLIENT_VERSION,
        "X-Device-Id": str(device_id or "").strip(),
        "Referer": XUNLEI_REFERER,
    }
    token = str(captcha_token or "").strip()
    if token:
        headers["X-Captcha-Token"] = token
    auth = str(authorization or "").strip()
    if auth:
        headers["Authorization"] = auth
    cookie_text = str(cookie or "").strip()
    if cookie_text:
        headers["Cookie"] = cookie_text
    return headers


# 兼容不同调用方的命名（参考任务清单里的“headers”）。
headers = xunlei_headers


# ---------------------------------------------------------------------------
# captcha 生成（本地 MD5 盐链）
# ---------------------------------------------------------------------------


def md5_hex(text: str) -> str:
    """返回 MD5 十六进制小写（captcha_sign 只用于 ASCII 输入）。"""
    return hashlib.md5(str(text or "").encode("utf-8")).hexdigest()


def captcha_sign(timestamp: str, device_id: str) -> str:
    """计算 captcha_sign（与参考实现 captchaSign 完全一致）。

    ``str = ClientID + ClientVersion + PackageName + DeviceID + timestamp``
    依次拼接每个盐做 MD5，最后加 ``"1."`` 前缀。
    """
    current = (
        XUNLEI_CLIENT_ID
        + XUNLEI_CLIENT_VERSION
        + XUNLEI_PACKAGE_NAME
        + str(device_id or "")
        + str(timestamp or "")
    )
    for salt in XUNLEI_CAPTCHA_SALTS:
        current = md5_hex(current + salt)
    return "1." + current


def captcha_payload(timestamp: str, device_id: str, action: str = XUNLEI_SHARE_ACTION) -> Dict[str, Any]:
    """构造 captcha/init 请求体（独立函数便于离线核对固定向量）。"""
    ts = str(timestamp or "")
    return {
        "action": str(action or XUNLEI_SHARE_ACTION),
        "captcha_token": "",
        "client_id": XUNLEI_CLIENT_ID,
        "device_id": str(device_id or ""),
        "meta": {
            "username": "",
            "phone_number": "",
            "email": "",
            "package_name": XUNLEI_PACKAGE_NAME,
            "client_version": XUNLEI_CLIENT_VERSION,
            "captcha_sign": captcha_sign(ts, device_id),
            "timestamp": ts,
            "user_id": "0",
        },
    }


# ---------------------------------------------------------------------------
# 网络层：_http_json_once -> _request_json
# ---------------------------------------------------------------------------


def _ssl_context() -> Optional[ssl.SSLContext]:
    """复用 tianyi_client 的 CA 选择逻辑，兼容 SteamOS 证书链差异。"""
    global _SSL_CONTEXT
    if _SSL_CONTEXT is not None:
        return _SSL_CONTEXT
    try:
        from tianyi_client import build_tls_context

        _SSL_CONTEXT = build_tls_context()
    except Exception:
        try:
            _SSL_CONTEXT = ssl.create_default_context()
        except Exception:
            _SSL_CONTEXT = None
    return _SSL_CONTEXT


async def _http_json_once(
    method: str,
    url: str,
    *,
    headers: Mapping[str, str],
    params: Optional[Mapping[str, Any]],
    json_body: Optional[Mapping[str, Any]],
    timeout: Optional[float],
) -> Tuple[int, str]:
    """真正发起一次 aiohttp 请求，返回 (status, text)。

    单独抽出便于离线测试：测试可 monkeypatch 本函数而完全不联网。
    """
    timeout_cfg = aiohttp.ClientTimeout(total=_coerce_timeout(timeout))
    connector = aiohttp.TCPConnector(ssl=_ssl_context())
    async with aiohttp.ClientSession(timeout=timeout_cfg, connector=connector) as session:
        async with session.request(
            str(method or "GET").strip().upper() or "GET",
            str(url or "").strip(),
            headers=dict(headers or {}),
            params=dict(params or {}) or None,
            json=dict(json_body) if json_body is not None else None,
            allow_redirects=True,
        ) as response:
            text = await response.text()
            return int(response.status), text


def _parse_json_text(raw_text: str) -> Any:
    """解析 JSON 文本（独立函数，避免 _request_json 的 json_body 参数遮蔽标准库 json）。"""
    return json.loads(raw_text)


def _payload_error_code(payload: Mapping[str, Any]) -> Optional[Any]:
    """从响应体里取业务错误码：error_code / code / errno。"""
    if not isinstance(payload, Mapping):
        return None
    for key in ("error_code", "code", "errno"):
        value = payload.get(key)
        if value is None or isinstance(value, bool):
            continue
        text = str(value).strip()
        if text in {"", "0"}:
            continue
        numeric = _coerce_code(value)
        return numeric if numeric is not None else value
    return None


def _payload_has_error(payload: Mapping[str, Any]) -> bool:
    """判断响应是否为业务错误（对齐参考实现的 error/error_code/errno 规则）。"""
    if not isinstance(payload, Mapping):
        return True
    error_value = payload.get("error")
    if isinstance(error_value, str):
        if error_value.strip().lower() not in {"", "0", "success", "ok"}:
            return True
    elif error_value not in (None, False, 0):
        return True
    if _payload_error_code(payload) is not None:
        return True
    return False


def _extract_error_message(payload: Any) -> str:
    """按参考实现顺序提取服务端错误文案。"""
    if not isinstance(payload, Mapping):
        return ""
    for key in ("error_description", "errmsg", "error_message", "message", "msg"):
        value = payload.get(key)
        if value is not None and str(value).strip():
            return str(value).strip()
    nested = payload.get("data")
    if isinstance(nested, Mapping):
        for key in ("error_description", "errmsg", "error_message", "message", "msg"):
            value = nested.get(key)
            if value is not None and str(value).strip():
                return str(value).strip()
    error_value = payload.get("error")
    if isinstance(error_value, str) and error_value.strip().lower() not in {"", "0", "success", "ok"}:
        return error_value.strip()
    return ""


def _describe_xunlei_error(code: Any, message: str) -> str:
    """错误码 -> 可读错误文案（附带处理建议）。"""
    base = str(message or "").strip() or "迅雷网盘接口调用失败"
    numeric = _coerce_code(code)
    hint = _ERROR_HINTS.get(numeric) if numeric is not None else None
    if hint:
        return f"{base}（{hint}）"
    return base


async def _throttle() -> None:
    """保守的全局请求间隔（captcha/分享接口离得很近时降低风控概率）。"""
    global _last_request_at
    interval = float(_MIN_REQUEST_INTERVAL)
    if interval <= 0:
        _last_request_at = time.monotonic()
        return
    wait = interval - (time.monotonic() - _last_request_at)
    if wait > 0:
        await _sleep(wait)
    _last_request_at = time.monotonic()


async def _request_json(
    method: str,
    url: str,
    *,
    headers: Mapping[str, str],
    params: Optional[Mapping[str, Any]] = None,
    json_body: Optional[Mapping[str, Any]] = None,
    timeout: Optional[float] = None,
) -> Dict[str, Any]:
    """迅雷接口统一请求入口。

    处理 HTTP 401/403、>=400、空响应、非 JSON、业务 error/error_code/errno 错误，
    统一抛 XunleiApiError；网络错误与 5xx/429 做有限重试（保守退避）。
    """
    request_url = str(url or "").strip()
    if not request_url:
        raise XunleiApiError("请求 URL 为空", stage="request")

    stage = _stage_from_url(request_url)
    query_params = {str(key): str(value) for key, value in (params or {}).items() if value is not None}
    body: Optional[Dict[str, Any]] = dict(json_body) if isinstance(json_body, Mapping) else None
    attempts = max(1, int(_REQUEST_RETRIES) + 1)

    http_status = 0
    body_text = ""
    for attempt in range(attempts):
        await _throttle()
        try:
            http_status, body_text = await _http_json_once(
                method,
                request_url,
                headers=headers,
                params=query_params,
                json_body=body,
                timeout=timeout,
            )
        except (aiohttp.ClientError, asyncio.TimeoutError) as exc:
            if attempt + 1 < attempts:
                await _sleep(_RETRY_BACKOFF * (attempt + 1))
                continue
            raise XunleiApiError(
                f"迅雷网盘网络请求失败: {exc}",
                stage="network",
                diagnostics={
                    "stage": "network",
                    "url": _url_path(request_url),
                    "method": str(method or "GET").strip().upper() or "GET",
                    "attempts": attempts,
                    "error_type": type(exc).__name__,
                },
            ) from exc
        if int(http_status or 0) in _RETRYABLE_HTTP_STATUS and attempt + 1 < attempts:
            await _sleep(_RETRY_BACKOFF * (attempt + 1))
            continue
        break

    status_code = int(http_status or 0)
    payload: Any = {}
    raw_text = str(body_text or "").strip()
    if raw_text:
        try:
            payload = _parse_json_text(raw_text)
        except Exception:
            payload = None

    if status_code in (401, 403):
        raise XunleiApiError(
            f"迅雷网盘登录已失效或访问被拒绝 status={status_code}（请重新填写 Authorization/Cookie）",
            code=status_code,
            status=status_code,
            stage="auth",
            diagnostics={
                "stage": "auth",
                "status": status_code,
                "url": _url_path(request_url),
                "message_head": _short_text(_extract_error_message(payload)),
            },
        )
    if status_code >= 400:
        raise XunleiApiError(
            f"迅雷网盘请求失败 status={status_code}",
            code=status_code,
            status=status_code,
            stage="http",
            diagnostics={
                "stage": "http",
                "status": status_code,
                "url": _url_path(request_url),
                "body_head": _short_text(raw_text),
            },
        )

    if not raw_text:
        raise XunleiApiError(
            "迅雷网盘响应体为空",
            stage="empty_response",
            diagnostics={"stage": "empty_response", "status": status_code, "url": _url_path(request_url)},
        )
    if not isinstance(payload, dict):
        raise XunleiApiError(
            "迅雷网盘响应解析失败（非 JSON 对象）",
            stage="parse",
            diagnostics={
                "stage": "parse",
                "status": status_code,
                "url": _url_path(request_url),
                "body_head": _short_text(raw_text),
            },
        )

    if _payload_has_error(payload):
        error_code = _payload_error_code(payload)
        error_message = _extract_error_message(payload)
        raise XunleiApiError(
            _describe_xunlei_error(error_code, error_message),
            code=error_code,
            status=status_code,
            stage=stage,
            diagnostics={
                "stage": stage,
                "status": status_code,
                "url": _url_path(request_url),
                "code": error_code,
                "message": _short_text(error_message),
                "payload_keys": sorted(str(key) for key in payload.keys())[:12],
            },
        )
    return payload


async def _create_captcha_token(
    device_id: str,
    *,
    user_agent: str = XUNLEI_UA,
    authorization: str = "",
    cookie: str = "",
    action: str = XUNLEI_SHARE_ACTION,
    timestamp: Optional[str] = None,
    timeout: Optional[float] = None,
) -> str:
    """调用 captcha/init 获取短时 token；失败抛 XunleiApiError。

    captcha/init 是匿名接口：参考实现只带 Cookie（不带 Authorization），
    这里保持同样的请求头，避免把登录 token 送到不必要的端点。
    """
    ts = str(timestamp if timestamp is not None else int(time.time() * 1000))
    request_headers = {
        "Accept": "application/json",
        "Content-Type": "application/json",
        "User-Agent": str(user_agent or XUNLEI_UA),
        "X-Client-Id": XUNLEI_CLIENT_ID,
        "X-Client-Version": XUNLEI_CLIENT_VERSION,
        "X-Device-Id": device_id,
    }
    cookie_text = str(cookie or "").strip()
    if cookie_text:
        request_headers["Cookie"] = cookie_text
    payload = await _request_json(
        "POST",
        XUNLEI_CAPTCHA_API,
        headers=request_headers,
        json_body=captcha_payload(ts, device_id, action=action),
        timeout=timeout,
    )
    token = str(payload.get("captcha_token") or "").strip()
    if not token:
        raise XunleiApiError(
            "获取迅雷网盘验证码令牌失败（captcha_token 为空）",
            code=_payload_error_code(payload),
            stage="captcha",
            diagnostics={
                "stage": "captcha",
                "captcha_url": str(payload.get("url") or "")[:120],
                "expires_in": payload.get("expires_in"),
            },
        )
    return token


# ---------------------------------------------------------------------------
# 响应结构解析
# ---------------------------------------------------------------------------


def _unwrap(data: Any) -> Dict[str, Any]:
    """去掉一层 data 包装（对齐参考实现 unwrap）。"""
    if not isinstance(data, Mapping):
        return {}
    nested = data.get("data")
    if (
        isinstance(nested, Mapping)
        and "share_status" not in data
        and "files" not in data
        and "file_list" not in data
    ):
        return dict(nested)
    return dict(data)


def _as_list(value: Any) -> List[Any]:
    """把接口字段规整成列表（兼容 list/files 包装）。"""
    if isinstance(value, list):
        return value
    if isinstance(value, Mapping):
        for key in ("list", "files"):
            nested = value.get(key)
            if isinstance(nested, list):
                return nested
    return []


def _get_share_files(data: Any) -> List[Dict[str, Any]]:
    """取分享列表条目（只认 files，避免误把推荐资源当分享文件）。"""
    payload = _unwrap(data)
    return [dict(item) for item in _as_list(payload.get("files")) if isinstance(item, Mapping)]


def _get_next_page_token(data: Any) -> str:
    payload = _unwrap(data)
    return str(payload.get("next_page_token") or payload.get("page_token_next") or "").strip()


def _get_pass_code_token(data: Any) -> str:
    payload = _unwrap(data)
    share_info = payload.get("share_info")
    if isinstance(share_info, Mapping) and share_info.get("pass_code_token"):
        return str(share_info.get("pass_code_token") or "").strip()
    return str(payload.get("pass_code_token") or "").strip()


def _get_share_title(data: Any, fallback: str = "") -> str:
    payload = _unwrap(data)
    for container in (payload.get("share_info"), payload.get("info"), payload):
        if not isinstance(container, Mapping):
            continue
        for key in ("name", "title"):
            value = str(container.get(key) or "").strip()
            if value:
                return value
    return fallback


def _get_item_id(item: Mapping[str, Any]) -> str:
    for key in ("id", "file_id", "fileId"):
        value = str(item.get(key) or "").strip()
        if value:
            return value
    return ""


def _get_item_name(item: Mapping[str, Any]) -> str:
    for key in ("name", "file_name", "fileName"):
        value = str(item.get(key) or "").strip()
        if value:
            return value
    return "未命名文件"


def _get_item_size(item: Mapping[str, Any]) -> int:
    for key in ("size", "file_size", "fileSize"):
        value = item.get(key)
        if value is None or value == "":
            continue
        try:
            return max(0, int(str(value).strip()))
        except Exception:
            continue
    return 0


def _is_folder_item(item: Mapping[str, Any]) -> bool:
    """判断条目是否为文件夹（对齐参考实现 isFolder 规则）。"""
    kind = str(item.get("kind") or "").strip().lower()
    if kind in {"drive#folder", "folder"}:
        return True
    if str(item.get("type") or "").strip().lower() == "folder":
        return True
    if str(item.get("file_category") or "").strip().upper() == "FOLDER":
        return True
    for key in ("is_dir", "isDir", "is_folder"):
        value = item.get(key)
        if isinstance(value, bool):
            return value
        if value is not None and str(value).strip().lower() in {"1", "true", "yes"}:
            return True
    return False


def _is_http_url(value: Any) -> bool:
    return bool(re.match(r"^https?://\S+$", str(value or "").strip(), flags=re.IGNORECASE))


def _inline_download_url(item: Any) -> str:
    """从列表项/文件详情里提取内联直链（web_content_link / links.*）。"""
    if not isinstance(item, Mapping):
        return ""
    for key in ("web_content_link", "download_url", "downloadUrl", "play_url", "playUrl"):
        value = item.get(key)
        if _is_http_url(value):
            return str(value).strip()
    links = item.get("links")
    if isinstance(links, Mapping):
        preferred = (
            "download",
            "download_url",
            "downloadUrl",
            "web_content_link",
            "url",
            "play_url",
            "playUrl",
        )
        for name in preferred:
            value = links.get(name)
            if _is_http_url(value):
                return str(value).strip()
            if isinstance(value, Mapping):
                direct = value.get("url")
                if _is_http_url(direct):
                    return str(direct).strip()
                nested = _inline_download_url(value)
                if nested:
                    return nested
    return ""


# ---------------------------------------------------------------------------
# 分享列表 / 目录递归
# ---------------------------------------------------------------------------


async def _fetch_share_page(
    *,
    share_id: str,
    pass_code: str,
    pass_code_token: str,
    parent_id: str,
    page_token: str,
    page_size: int,
    device_id: str,
    captcha_token: str,
    user_agent: str,
    authorization: str,
    cookie: str,
) -> Dict[str, Any]:
    """拉取一页分享列表；parent_id 为空时走 /share，否则走 /share/detail。"""
    params: Dict[str, Any] = {
        "share_id": share_id,
        "limit": max(1, int(page_size)),
        "space": "",
        "thumbnail_size": SHARE_THUMBNAIL_SIZE,
        "scene": SHARE_SCENE,
    }
    if parent_id:
        params["parent_id"] = parent_id
        # 与参考实现一致：子目录请求总是带 pass_code_token（可能为空串）。
        params["pass_code_token"] = pass_code_token
        if page_token:
            params["page_token"] = page_token
        url = f"{XUNLEI_API_BASE}/share/detail"
    else:
        # 与参考实现一致：根目录请求总是带 pass_code（可能为空串）。
        params["pass_code"] = pass_code
        if pass_code_token:
            params["pass_code_token"] = pass_code_token
        if page_token:
            params["page_token"] = page_token
        url = f"{XUNLEI_API_BASE}/share"
    return await _request_json(
        "GET",
        url,
        headers=xunlei_headers(
            captcha_token=captcha_token,
            device_id=device_id,
            authorization=authorization,
            cookie=cookie,
            user_agent=user_agent,
        ),
        params=params,
    )


async def _collect_share_entries(
    *,
    share_id: str,
    pass_code: str,
    captcha_token: str,
    device_id: str,
    user_agent: str,
    authorization: str,
    cookie: str,
    max_pages: int,
    page_size: int,
) -> Dict[str, Any]:
    """递归遍历分享（根目录 + 子目录 + 分页）。

    返回 {"entries": [...], "pass_code_token": str, "title": str, "pages": int}；
    entries 同时包含文件与目录（is_folder 区分），目录用于继续 BFS 遍历。
    """
    entries: List[Dict[str, Any]] = []
    pass_code_token = ""
    title = "迅雷网盘分享"
    pages_total = 0
    file_count = 0
    seen_folders: set = set()
    # BFS：保持与网页端一致的层级顺序，同时避免深目录递归爆栈。
    queue: List[Tuple[str, str]] = [("", "")]
    while queue:
        parent_id, folder_path = queue.pop(0)
        page_token = ""
        folder_pages = 0
        while folder_pages < max(1, int(max_pages)):
            response = await _fetch_share_page(
                share_id=share_id,
                pass_code=pass_code,
                pass_code_token=pass_code_token,
                parent_id=parent_id,
                page_token=page_token,
                page_size=page_size,
                device_id=device_id,
                captcha_token=captcha_token,
                user_agent=user_agent,
                authorization=authorization,
                cookie=cookie,
            )
            folder_pages += 1
            pages_total += 1
            pass_code_token = _get_pass_code_token(response) or pass_code_token
            title = _get_share_title(response, title)
            items = _get_share_files(response)
            for item in items:
                item_id = _get_item_id(item)
                if not item_id:
                    continue
                name = _get_item_name(item)
                folder = _is_folder_item(item)
                entry: Dict[str, Any] = {
                    "file_id": item_id,
                    "name": name,
                    "size": _get_item_size(item),
                    "is_folder": folder,
                    "folder_id": parent_id,
                    "folder_path": folder_path,
                    "path": f"{folder_path}{name}",
                }
                inline_url = _inline_download_url(item)
                if inline_url:
                    entry["download_url"] = inline_url
                entries.append(entry)
                if folder:
                    if item_id in seen_folders:
                        continue
                    seen_folders.add(item_id)
                    queue.append((item_id, f"{folder_path}{name}/"))
                else:
                    file_count += 1
                    if file_count > SHARE_MAX_FILES:
                        raise XunleiApiError(
                            f"分享文件数量超过 {SHARE_MAX_FILES} 个，已停止解析",
                            stage="share",
                            diagnostics={
                                "stage": "share",
                                "share_id": share_id,
                                "max_files": SHARE_MAX_FILES,
                            },
                        )
            next_token = _get_next_page_token(response)
            if not next_token or next_token == page_token:
                break
            page_token = next_token
    return {
        "entries": entries,
        "pass_code_token": pass_code_token,
        "title": title,
        "pages": pages_total,
    }


# ---------------------------------------------------------------------------
# 分享解析入口
# ---------------------------------------------------------------------------


async def resolve_xunlei_share(
    share_url: str,
    authorization: str = "",
    cookie: str = "",
    *,
    device_id: str = "",
    user_agent: str = XUNLEI_UA,
    max_pages: int = SHARE_MAX_PAGES_PER_FOLDER,
    page_size: int = SHARE_PAGE_SIZE,
) -> Tuple[ResolvedShare, Dict[str, Any]]:
    """解析迅雷分享链接，返回 (ResolvedShare, share_ctx)。

    - 公开分享无需 Authorization/Cookie；填入凭据后会一起带在请求头里；
    - 递归遍历分享根目录与子目录，按 next_page_token 翻页；
    - share_ctx 供 fetch_xunlei_download_url 复用：包含 provider/share_id/pass_code/
      pass_code_token/device_id/files；`_authorization`/`_cookie` 是私有键，
      任务持久化时由调用方压缩丢弃。
    """
    share_id, pass_code = parse_xunlei_share_url(share_url)
    normalized_auth = normalize_authorization(authorization)
    normalized_cookie = normalize_cookie(cookie)
    effective_device_id = resolve_device_id(device_id)
    effective_ua = str(user_agent or XUNLEI_UA)
    effective_page_size = max(1, min(int(page_size or SHARE_PAGE_SIZE), 200))
    effective_max_pages = max(1, min(int(max_pages or SHARE_MAX_PAGES_PER_FOLDER), SHARE_MAX_PAGES_PER_FOLDER))
    has_credentials = bool(normalized_auth or normalized_cookie)

    async def _run_once(*, use_credentials: bool = True) -> Dict[str, Any]:
        auth = normalized_auth if use_credentials else ""
        cookie_text = normalized_cookie if use_credentials else ""
        captcha_token = await _create_captcha_token(
            effective_device_id,
            user_agent=effective_ua,
            cookie=cookie_text,
            action=XUNLEI_SHARE_ACTION,
        )
        return await _collect_share_entries(
            share_id=share_id,
            pass_code=pass_code,
            captcha_token=captcha_token,
            device_id=effective_device_id,
            user_agent=effective_ua,
            authorization=auth,
            cookie=cookie_text,
            max_pages=effective_max_pages,
            page_size=effective_page_size,
        )

    anonymous_fallback = False
    try:
        collected = await _run_once()
    except XunleiApiError as exc:
        if _is_captcha_error(exc):
            # captcha token 过期/失效时换一个 token 重试一次（参考实现同策略）。
            collected = await _run_once()
        elif is_xunlei_auth_error(exc) and has_credentials:
            # 配置的凭据可能已过期：公开分享允许匿名解析，先降级重试一次；
            # 匿名仍失败时抛原始鉴权错误，方便上层提示重新填写凭据。
            try:
                collected = await _run_once(use_credentials=False)
                anonymous_fallback = True
            except XunleiApiError:
                raise exc
        else:
            raise

    entries: List[Dict[str, Any]] = list(collected.get("entries") or [])
    files = [
        ResolvedFile(
            file_id=str(entry["file_id"]),
            name=str(entry["name"]),
            size=max(0, int(entry.get("size") or 0)),
            is_folder=bool(entry.get("is_folder")),
            path=str(entry.get("path") or ""),
            folder_path=str(entry.get("folder_path") or ""),
        )
        for entry in entries
        if str(entry.get("file_id") or "").strip()
    ]
    downloadable = [entry for entry in entries if not entry.get("is_folder")]
    if not downloadable:
        raise XunleiApiError(
            "没有找到可下载文件。若分享需要提取码，请使用 ?pwd=xxxx 的完整链接。",
            stage="share",
            diagnostics={
                "stage": "share",
                "share_id": share_id,
                "entries": len(entries),
                "folders": len(entries) - len(downloadable),
            },
        )

    title = str(collected.get("title") or "迅雷网盘分享").strip() or "迅雷网盘分享"
    diagnostics: Dict[str, Any] = {
        "provider": "xunlei",
        "share_id": share_id,
        "title": title,
        "pages": int(collected.get("pages") or 0),
        "entries": len(entries),
        "files": len(downloadable),
        "folders": len(entries) - len(downloadable),
        "pass_code_required": bool(pass_code),
        "has_authorization": bool(normalized_auth),
        "has_cookie": bool(normalized_cookie),
        "auth_fallback_anonymous": anonymous_fallback,
    }
    resolved = ResolvedShare(
        share_code=share_id,
        share_id=share_id,
        pwd=pass_code,
        files=files,
        diagnostics=diagnostics,
    )
    share_ctx: Dict[str, Any] = {
        "provider": "xunlei",
        "client_rev": XUNLEI_CLIENT_REV,
        "share_id": share_id,
        "pass_code": pass_code,
        "pass_code_token": str(collected.get("pass_code_token") or ""),
        "share_url": canonical_share_url(share_id, pass_code),
        "title": title,
        "device_id": effective_device_id,
        "pages": int(collected.get("pages") or 0),
        "files": entries,
        # 私有键：只用于本次进程内继续取直链；任务持久化时 `_compact_share_ctx` 会丢弃 `_` 前缀键。
        # 已降级为匿名解析时不再保留可能失效的凭据，避免后续 file_info 再次 401。
        "_authorization": "" if anonymous_fallback else normalized_auth,
        "_cookie": "" if anonymous_fallback else normalized_cookie,
    }
    _LOGGER.info(
        "迅雷分享解析完成: share_id=%s files=%s folders=%s pages=%s auth=%s",
        share_id,
        diagnostics["files"],
        diagnostics["folders"],
        diagnostics["pages"],
        diagnostics["has_authorization"],
    )
    return resolved, share_ctx


# ---------------------------------------------------------------------------
# 直链获取
# ---------------------------------------------------------------------------


async def fetch_xunlei_download_url(
    share_ctx: Dict[str, Any],
    file_id: str,
    *,
    file_name: str = "",
    device_id: str = "",
    user_agent: str = XUNLEI_UA,
) -> str:
    """获取分享内单文件的可下载直链。

    - 分享列表里已经带 web_content_link/links 时直接复用（不额外请求）；
    - 否则调用 GET /share/file_info 取直链；
    - 失败抛 XunleiApiError（401/403 -> is_xunlei_auth_error 为 True，上层提示填写凭据）。
    """
    if not isinstance(share_ctx, dict):
        raise XunleiApiError("迅雷网盘下载上下文无效", stage="download")

    provider = str(share_ctx.get("provider") or "xunlei").strip().lower()
    if provider and provider != "xunlei":
        raise XunleiApiError(
            f"下载上下文 provider 不匹配: {provider}",
            stage="download",
            diagnostics={"stage": "download", "provider": provider},
        )

    share_id = str(share_ctx.get("share_id") or "").strip()
    if not share_id:
        raise XunleiApiError(
            "迅雷网盘下载上下文不完整（缺少 share_id）",
            stage="download",
            diagnostics={"stage": "download"},
        )
    target = str(file_id or "").strip()
    if not target:
        raise XunleiApiError("file_id 无效", stage="download")

    raw_files = share_ctx.get("files")
    files = [item for item in raw_files if isinstance(item, dict)] if isinstance(raw_files, list) else []
    entry = next((item for item in files if str(item.get("file_id") or "").strip() == target), None)
    if entry is None:
        raise XunleiApiError(
            f"分享中未找到文件 file_id={target}",
            stage="download",
            diagnostics={"stage": "download", "file_id": target, "file_count": len(files)},
        )
    display_name = str(file_name or entry.get("name") or "").strip() or target
    if bool(entry.get("is_folder")):
        raise XunleiApiError(
            f"不支持直接下载文件夹: {display_name}",
            stage="download",
            diagnostics={"stage": "download", "file_id": target, "file_name": display_name},
        )

    cached_url = str(entry.get("download_url") or "").strip()
    if _is_http_url(cached_url):
        return cached_url

    effective_auth = normalize_authorization(share_ctx.get("_authorization") or "")
    effective_cookie = normalize_cookie(share_ctx.get("_cookie") or "")
    effective_device = resolve_device_id(device_id or str(share_ctx.get("device_id") or ""))
    effective_ua = str(user_agent or XUNLEI_UA)
    params: Dict[str, Any] = {
        "share_id": share_id,
        "file_id": target,
        "pass_code": str(share_ctx.get("pass_code") or ""),
        "pass_code_token": str(share_ctx.get("pass_code_token") or ""),
        "folder_id": str(entry.get("folder_id") or ""),
        "space": "",
        "scene": SHARE_SCENE,
    }

    async def _file_info_once(*, use_credentials: bool = True) -> Any:
        auth = effective_auth if use_credentials else ""
        cookie_text = effective_cookie if use_credentials else ""
        captcha_token = await _create_captcha_token(
            effective_device,
            user_agent=effective_ua,
            cookie=cookie_text,
            action=XUNLEI_SHARE_ACTION,
        )
        return await _request_json(
            "GET",
            f"{XUNLEI_API_BASE}/share/file_info",
            headers=xunlei_headers(
                captcha_token=captcha_token,
                device_id=effective_device,
                authorization=auth,
                cookie=cookie_text,
                user_agent=effective_ua,
            ),
            params=params,
        )

    try:
        payload = await _file_info_once()
    except XunleiApiError as exc:
        # 凭据可能已过期：公开分享的直链允许匿名获取，先降级重试一次。
        if not is_xunlei_auth_error(exc) or not (effective_auth or effective_cookie):
            raise
        try:
            payload = await _file_info_once(use_credentials=False)
        except XunleiApiError:
            raise exc
    payload_unwrapped = _unwrap(payload)
    info: Any = payload_unwrapped
    for key in ("file_info", "info", "file"):
        nested = payload_unwrapped.get(key)
        if isinstance(nested, Mapping):
            info = nested
            break
    download_url = _inline_download_url(info)
    if not download_url:
        raise XunleiApiError(
            f"文件「{display_name}」没有返回可下载地址：该分享可能需要登录/转存后才能获取直链。"
            "请在设置 → 迅雷网盘 填写 Authorization/Cookie 后重试，或改用其他网盘源。",
            stage="download",
            diagnostics={
                "stage": "download",
                "file_id": target,
                "file_name": display_name,
                "payload_keys": sorted(str(key) for key in payload_unwrapped.keys())[:12],
            },
        )
    entry["download_url"] = download_url
    info_size = _get_item_size(info)
    if info_size > 0:
        entry["size"] = info_size
    return download_url


# ---------------------------------------------------------------------------
# 健康检查
# ---------------------------------------------------------------------------


def _health_failure(stage: str, message: str, error: str) -> Dict[str, Any]:
    """稳定的健康检查失败返回结构。"""
    return {
        "ok": False,
        "stage": stage or "error",
        "message": message,
        "error": error,
        "user": "",
        "has_authorization": False,
        "has_cookie": False,
    }


async def check_xunlei_health(
    authorization: str = "",
    cookie: str = "",
    *,
    device_id: str = "",
    user_agent: str = XUNLEI_UA,
) -> Dict[str, Any]:
    """校验迅雷网盘凭据可用性；任何失败都返回 {"ok": False, ...}，不向调用方抛异常。

    公开分享无需登录，因此凭据为空时返回 ok=False/stage=login 仅作提示。
    有凭据时用 GET /drive/v1/files 探测：401/403/10/16 等映射为 login_invalid。
    """
    normalized_auth = normalize_authorization(authorization)
    normalized_cookie = normalize_cookie(cookie)
    if not normalized_auth and not normalized_cookie:
        result = _health_failure(
            "login",
            "未配置迅雷 Authorization/Cookie（公开分享无需登录即可解析）",
            "未配置迅雷 Authorization/Cookie",
        )
        return result

    effective_device = resolve_device_id(device_id)
    try:
        captcha_token = await _create_captcha_token(
            effective_device,
            user_agent=user_agent,
            cookie=normalized_cookie,
            action=XUNLEI_FILES_ACTION,
        )
        await _request_json(
            "GET",
            f"{XUNLEI_API_BASE}/files",
            headers=xunlei_headers(
                captcha_token=captcha_token,
                device_id=effective_device,
                authorization=normalized_auth,
                cookie=normalized_cookie,
                user_agent=user_agent,
            ),
            params={"parent_id": "0", "limit": 1, "space": ""},
        )
    except XunleiApiError as exc:
        if is_xunlei_auth_error(exc):
            result = _health_failure(
                "login_invalid",
                "迅雷 Authorization/Cookie 无效或已过期，请重新填写",
                str(exc),
            )
        else:
            result = _health_failure(
                exc.stage or "error",
                f"迅雷网盘登录校验失败：{exc}",
                str(exc),
            )
        result["has_authorization"] = bool(normalized_auth)
        result["has_cookie"] = bool(normalized_cookie)
        return result
    except Exception as exc:  # noqa: BLE001 - 健康检查对调用方永不抛异常
        result = _health_failure("error", f"迅雷网盘登录校验失败：{exc}", str(exc))
        result["has_authorization"] = bool(normalized_auth)
        result["has_cookie"] = bool(normalized_cookie)
        return result

    return {
        "ok": True,
        "stage": "ok",
        "message": "迅雷网盘登录正常",
        "error": "",
        "user": "",
        "has_authorization": bool(normalized_auth),
        "has_cookie": bool(normalized_cookie),
    }


__all__ = [
    "XUNLEI_API_BASE",
    "XUNLEI_CAPTCHA_API",
    "XUNLEI_CLIENT_ID",
    "XUNLEI_CLIENT_VERSION",
    "XUNLEI_PACKAGE_NAME",
    "XUNLEI_REFERER",
    "XUNLEI_UA",
    "XUNLEI_DOWNLOAD_UA",
    "XUNLEI_DOWNLOAD_REFERER",
    "XUNLEI_SHARE_ACTION",
    "XUNLEI_CAPTCHA_SALTS",
    "SHARE_PAGE_SIZE",
    "SHARE_MAX_PAGES_PER_FOLDER",
    "SHARE_MAX_FILES",
    "XunleiApiError",
    "is_xunlei_auth_error",
    "parse_xunlei_share_url",
    "canonical_share_url",
    "generate_device_id",
    "resolve_device_id",
    "normalize_cookie",
    "normalize_authorization",
    "xunlei_headers",
    "headers",
    "md5_hex",
    "captcha_sign",
    "captcha_payload",
    "resolve_xunlei_share",
    "fetch_xunlei_download_url",
    "check_xunlei_health",
]
