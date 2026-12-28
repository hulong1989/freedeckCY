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
import base64
import hashlib
import json
import logging
import os
import re
import ssl
import time
from typing import Any, Callable, Dict, List, Mapping, Optional, Tuple
from urllib.parse import parse_qs, quote, unquote, urlparse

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
XUNLEI_TOKEN_URL = "https://xluser-ssl.xunlei.com/v1/auth/token"
# 账号中心扫码专用 client（无 secret）：设备码发码、刷新 token 必须用同一个 client。
# qr_login.XUNLEI_QR_CLIENT_ID 引用本常量，避免两处漂移。
XUNLEI_AUTH_CLIENT_ID = "XW5SkOhLDjnOZP7J"
# 官方 NAS 客户端（pan-xunlei-com）公开 client_id（空 secret）。device/code 与
# token 轮询现网可用，scope 也更全（pan/*/file、pan/*/task 等）；但它的
# verification_uri_complete 指向 https://xluser-ssl.xunlei.com/__/auth/device/
# （现网 404，审批页未部署），裸链无法作为扫码入口。因此只保留常量供后续
# 真机验证，默认扫码/刷新仍使用账号中心 client XW5…；换 client 时 refresh
# 必须与发码 client 保持一致。
XUNLEI_NAS_CLIENT_ID = "X9ibISwpIp8jQ4Ya"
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
XUNLEI_RESTORE_ACTION = "post:/drive/v1/share/restore"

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
# 健康检查：这些接口层失败说明“暂时查不了”，不等于登录凭据失效。
_HEALTH_UNAVAILABLE_HTTP = frozenset({405, 408, 425, 429})
_HEALTH_405_COOLDOWN_SECONDS = 30.0
_HEALTH_405_COOLDOWN_UNTIL = 0.0

# 账号/登录态失效业务码（10/16/4121/4122 为 token 过期，401/403 为 HTTP 未授权）。
# 4126 = refresh_token 无效/已过期（/v1/auth/token 实测）。
XUNLEI_AUTH_ERROR_CODES = frozenset({10, 16, 401, 403, 4121, 4122, 4126})
# captcha token 失效/缺失。
XUNLEI_CAPTCHA_ERROR_CODES = frozenset({9})

# 转存任务轮询（/share/restore 流）。
_RESTORE_MAX_POLLS = 30
_RESTORE_POLL_INTERVAL = 1.0
_RESTORE_COMPLETE_STATUS = frozenset({"RESTORE_COMPLETE", "PHASE_TYPE_COMPLETE", "COMPLETE", "SUCCESS"})
_RESTORE_ERROR_STATUS = frozenset({"RESTORE_ERROR", "PHASE_TYPE_ERROR", "ERROR", "FAILED"})
_CREDENTIALS_UPDATED_KEY = "_credentials_updated"

_XUNLEI_SHARE_HOSTS = frozenset({"pan.xunlei.com", "www.pan.xunlei.com"})
_SHARE_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,128}$")
_PASS_CODE_RE = re.compile(r"^[A-Za-z0-9]{1,16}$")
_DEVICE_ID_RE = re.compile(r"^[0-9a-f]{32}$")

_STAGE_RULES: Tuple[Tuple[str, str], ...] = (
    ("/shield/captcha/init", "captcha"),
    ("/share/file_info", "file_info"),
    ("/share/detail", "share_detail"),
    ("/share/restore", "restore"),
    ("/tasks/", "restore"),
    ("/settings", "restore"),
    ("/share", "share"),
    ("/drive/v1/files/", "download"),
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
    4126: "refresh_token 已失效，请重新扫码登录",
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
    # refresh 阶段只有明确的鉴权失败才算登录失效；502/超时/网络抖动等瞬时错误
    # 不能提示用户重新扫码（现网 /v1/auth/token 偶发 502 HTML）。
    if exc.stage == "refresh" and exc.diagnostics.get("transient") is True:
        return False
    if exc.status in {401, 403}:
        return True
    code = _coerce_code(exc.code)
    if code in XUNLEI_AUTH_ERROR_CODES:
        return True
    return exc.stage == "refresh"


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
        if keyword.endswith("/") and keyword in path:
            # 带路径参数的接口（/tasks/{id}、/files/{id}）用包含匹配。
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


def xunlei_authorization_user_id(authorization: str) -> str:
    """从迅雷 Bearer access_token 的 JWT payload 里读 user_id（仅作同号判断提示）。

    只做 base64url 解码，不校验签名；解不出返回空串。
    """
    raw = normalize_authorization(authorization)
    token = raw[7:].strip() if raw.lower().startswith("bearer ") else raw
    parts = token.split(".")
    if len(parts) < 2:
        return ""
    segment = parts[1].strip()
    if not segment:
        return ""
    try:
        padded = segment + "=" * (-len(segment) % 4)
        data = json.loads(base64.urlsafe_b64decode(padded.encode("ascii")).decode("utf-8"))
    except Exception:  # noqa: BLE001 - 仅用于优化同号直查，失败无副作用
        return ""
    if not isinstance(data, Mapping):
        return ""
    for key in ("user_id", "sub", "uid", "userId"):
        value = str(data.get(key) or "").strip()
        if value:
            return value
    return ""


def xunlei_login_state_snapshot(state: Any) -> Dict[str, Any]:
    """XunleiLoginState 的凭据快照（刷新回写前的并发修改检测）。

    手动保存/清除/重新扫码会改 authorization / refresh_token / cookie / updated_at；
    异步刷新结果只有在快照仍一致时才能写回，否则丢弃旧账号的刷新结果。
    """

    def _read(name: str, default: Any) -> Any:
        if isinstance(state, Mapping):
            return state.get(name, default)
        return getattr(state, name, default)

    try:
        expires_at = int(_read("expires_at", 0) or 0)
    except (TypeError, ValueError):
        expires_at = 0
    try:
        updated_at = int(_read("updated_at", 0) or 0)
    except (TypeError, ValueError):
        updated_at = 0
    return {
        "authorization": str(_read("authorization", "") or ""),
        "cookie": str(_read("cookie", "") or ""),
        "refresh_token": str(_read("refresh_token", "") or ""),
        "expires_at": expires_at,
        "updated_at": updated_at,
    }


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
    if status_code >= 400 and isinstance(payload, Mapping) and _payload_has_error(payload):
        # 迅雷业务错误常以 HTTP 400 + JSON error/error_code 返回（例如 refresh
        # 无效是 400 + error=invalid_grant, error_code=4126）。保留业务码/文案，
        # 不要退化成只有 status=400 的泛化错误。
        error_code = _payload_error_code(payload)
        error_message = _extract_error_message(payload)
        raise XunleiApiError(
            _describe_xunlei_error(error_code, error_message),
            code=error_code if error_code is not None else status_code,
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


def _is_transient_refresh_error(exc: XunleiApiError) -> bool:
    """refresh 失败是否为瞬时网络/网关错误（而非 refresh_token 失效）。"""
    if exc.status is not None:
        try:
            status = int(exc.status)
        except (TypeError, ValueError):
            status = 0
        if status >= 500 or status in {405, 408, 425, 429}:
            return True
    return exc.stage in {"network", "parse", "empty_response", "http"}


async def refresh_xunlei_access_token(
    refresh_token: str,
    *,
    device_id: str = "",
    user_agent: str = XUNLEI_UA,
    timeout: Optional[float] = None,
) -> Dict[str, Any]:
    """用扫码得到的 refresh_token 换新 access_token（并在服务端轮换后回传新 refresh）。

    现网协议（与扫码同一账号中心 client，无 secret）::

        POST https://xluser-ssl.xunlei.com/v1/auth/token
        {"client_id": "XW5SkOhLDjnOZP7J", "grant_type": "refresh_token",
         "refresh_token": "..."}

    响应为 ``{"data": {"access_token": ..., "refresh_token": ..., "expires_in": ...}}``
    （也兼容顶层字段）。refresh_token 会轮换：调用方必须把返回的
    ``refresh_token`` 写回 store；失败抛 :class:`XunleiApiError`（stage=refresh，
    ``is_xunlei_auth_error`` 为 True，应提示重新扫码）。

    返回键：``authorization``（Bearer ...）、``refresh_token``、``expires_in``、
    ``expires_at``（Unix 秒，未知为 0）、``refreshed_at``、``user_id``、``rotated``。
    """
    token = str(refresh_token or "").strip()
    if not token:
        raise XunleiApiError("迅雷 refresh_token 为空，请重新扫码登录", stage="refresh")
    headers: Dict[str, str] = {
        "Accept": "application/json, text/plain, */*",
        "Content-Type": "application/json",
        "User-Agent": str(user_agent or XUNLEI_UA),
        "Origin": "https://pan.xunlei.com",
        "Referer": "https://pan.xunlei.com/",
    }
    did = str(device_id or "").strip()
    if did:
        headers["X-Device-Id"] = did
    body = {
        "client_id": XUNLEI_AUTH_CLIENT_ID,
        "grant_type": "refresh_token",
        "refresh_token": token,
    }
    try:
        payload = await _request_json(
            "POST", XUNLEI_TOKEN_URL, headers=headers, json_body=body, timeout=timeout
        )
    except XunleiApiError as exc:
        transient = _is_transient_refresh_error(exc)
        hint = (
            "服务或网络暂时不可用，请稍后重试"
            if transient
            else "refresh_token 可能已过期，请重新扫码登录"
        )
        raise XunleiApiError(
            f"迅雷 access_token 刷新失败（{hint}）：{exc}",
            code=exc.code,
            status=exc.status,
            stage="refresh",
            diagnostics={
                "stage": "refresh",
                "status": exc.status,
                "code": exc.code,
                "upstream_stage": exc.stage,
                "transient": transient,
            },
        ) from exc

    source: Mapping[str, Any] = payload
    nested = payload.get("data") if isinstance(payload, Mapping) else None
    if isinstance(nested, Mapping):
        source = nested
    access_token = str(source.get("access_token") or payload.get("access_token") or "").strip()
    if access_token.lower().startswith("bearer "):
        access_token = access_token[7:].strip()
    if not access_token:
        raise XunleiApiError(
            "迅雷刷新响应缺少 access_token，请重新扫码登录",
            stage="refresh",
            diagnostics={
                "stage": "refresh",
                "payload_keys": sorted(str(key) for key in payload.keys())[:12]
                if isinstance(payload, Mapping)
                else [],
            },
        )
    new_refresh = str(
        source.get("refresh_token") or payload.get("refresh_token") or ""
    ).strip() or token
    expires_in = _coerce_code(source.get("expires_in") or payload.get("expires_in")) or 0
    expires_in = max(0, int(expires_in))
    now = int(time.time())
    user_id = str(
        source.get("user_id") or source.get("sub") or payload.get("user_id") or ""
    ).strip()
    if not user_id:
        user_id = xunlei_authorization_user_id(f"Bearer {access_token}")
    return {
        "authorization": f"Bearer {access_token}",
        "refresh_token": new_refresh,
        "expires_in": expires_in,
        "expires_at": (now + expires_in) if expires_in else 0,
        "refreshed_at": now,
        "user_id": user_id,
        "rotated": new_refresh != token,
    }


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


def _get_share_user_id(data: Any) -> str:
    """取分享者 user_id（根列表响应 data.user_info.user_id）。"""
    payload = _unwrap(data)
    info = payload.get("user_info")
    if isinstance(info, Mapping):
        value = str(info.get("user_id") or info.get("id") or "").strip()
        if value:
            return value
    nested = payload.get("share_info")
    if isinstance(nested, Mapping):
        value = str(nested.get("user_id") or "").strip()
        if value:
            return value
    return ""


_JSON_CONTAINER_KEYS = frozenset(
    {
        "data",
        "params",
        "task_params",
        "taskParams",
        "task",
        "result",
        "file_info",
        "info",
        "file",
        "payload",
        "response",
        "metadata",
    }
)


def _parse_json_container(value: Any) -> Any:
    """把 JSON 字符串形式的嵌套容器解析回 dict/list；非 JSON 子串返回 None。"""
    if not isinstance(value, str):
        return None
    text = value.strip()
    if not text or text[0] not in "{[":
        return None
    try:
        return json.loads(text)
    except Exception:  # noqa: BLE001 - 非 JSON 字符串不是容器
        return None


def _iter_mapping_nodes(payload: Any) -> List[Mapping[str, Any]]:
    """把 payload 里可能承载字段的 dict 层级（data/params/task/result...）摊平。

    现网 /share/restore 或 /tasks/{id} 的 ``params`` / ``task_params`` / ``result``
    可能是 JSON 字符串（如 ``"{\\"trace_file_ids\\": ...}"``），必须解析后继续展开，
    否则 trace_file_ids 永远取不到、转存任务会一直等超时。
    """
    if isinstance(payload, str):
        parsed_root = _parse_json_container(payload)
        if parsed_root is not None:
            payload = parsed_root
    root = _unwrap(payload)
    queue: List[Any] = [root]
    seen: set = set()
    result: List[Mapping[str, Any]] = []
    while queue and len(result) < 48:
        node = queue.pop(0)
        if isinstance(node, (list, tuple)):
            for item in node[:24]:
                if isinstance(item, Mapping):
                    queue.append(item)
            continue
        if not isinstance(node, Mapping):
            continue
        marker = id(node)
        if marker in seen:
            continue
        seen.add(marker)
        result.append(node)
        for key, nested in node.items():
            if isinstance(nested, Mapping):
                queue.append(nested)
                continue
            if str(key) not in _JSON_CONTAINER_KEYS:
                continue
            if isinstance(nested, (list, tuple)):
                for item in nested[:24]:
                    if isinstance(item, Mapping):
                        queue.append(item)
            elif isinstance(nested, str):
                parsed = _parse_json_container(nested)
                if isinstance(parsed, Mapping):
                    queue.append(parsed)
                elif isinstance(parsed, (list, tuple)):
                    for item in parsed[:24]:
                        if isinstance(item, Mapping):
                            queue.append(item)
    return result


def _restore_field(payload: Any, names: Tuple[str, ...]) -> Any:
    for node in _iter_mapping_nodes(payload):
        for name in names:
            value = node.get(name)
            if value not in (None, "", [], {}):
                return value
    return None


def _first_restore_file_id(value: Any) -> str:
    """解析 trace_file_ids 里的单个值（string / list / dict / JSON 字符串）。"""
    if value is None:
        return ""
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return ""
        if text[0] in "{[":
            try:
                return _first_restore_file_id(json.loads(text))
            except Exception:  # noqa: BLE001
                return ""
        return text
    if isinstance(value, (list, tuple)):
        return _first_restore_file_id(value[0]) if value else ""
    if isinstance(value, Mapping):
        for key in ("file_id", "restore_file_id", "id", "fid"):
            if value.get(key) not in (None, ""):
                return _first_restore_file_id(value.get(key))
        if value:
            return _first_restore_file_id(next(iter(value.values())))
    return str(value).strip()


def _parse_restore_file_map(value: Any) -> Dict[str, str]:
    """把 ``trace_file_ids``（JSON 字符串或 dict）解析成 {源 fid: 自己盘 fid}。"""
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return {}
        try:
            value = json.loads(text)
        except Exception:  # noqa: BLE001
            return {}
    if not isinstance(value, Mapping):
        return {}
    result: Dict[str, str] = {}
    for source_id, raw_restored in value.items():
        restored = _first_restore_file_id(raw_restored)
        if restored:
            result[str(source_id)] = restored
    return result


def _extract_restore_file_map(payload: Any) -> Dict[str, str]:
    raw = _restore_field(payload, ("trace_file_ids", "restore_file_ids"))
    return _parse_restore_file_map(raw)


def _extract_restore_direct_id(payload: Any) -> str:
    raw = _restore_field(payload, ("restore_file_id", "file_id"))
    return _first_restore_file_id(raw)


def _extract_restore_task_id(payload: Any) -> str:
    raw = _restore_field(payload, ("restore_task_id", "task_id", "id"))
    return str(raw or "").strip()


def _extract_restore_status(payload: Any) -> str:
    raw = _restore_field(payload, ("restore_status", "phase_type", "task_status", "status", "phase"))
    if isinstance(raw, Mapping):
        return ""
    return str(raw or "").strip().upper()


def _own_file_info_from_payload(payload: Any) -> Dict[str, Any]:
    """从 /files/{id} 响应里取文件详情（在 data / file_info / info / file 层级里）。"""
    for node in _iter_mapping_nodes(payload):
        for key in ("file_info", "file", "info"):
            nested = node.get(key)
            if isinstance(nested, Mapping) and _get_item_id(nested):
                return dict(nested)
    node = _unwrap(payload)
    return dict(node) if isinstance(node, Mapping) else {}


async def _fetch_xunlei_own_file_url(
    file_id: str,
    *,
    device_id: str,
    user_agent: str,
    authorization: str,
    cookie: str,
) -> Tuple[str, Dict[str, Any]]:
    """取自己网盘内文件的直链：GET /drive/v1/files/{id}?space=&usage=CONSUME。"""
    target = str(file_id or "").strip()
    if not target:
        return "", {}
    action = f"get:/drive/v1/files/{target}"
    endpoint = f"{XUNLEI_API_BASE}/files/{quote(target, safe='')}"

    async def _get(params: Optional[Mapping[str, Any]]) -> Dict[str, Any]:
        captcha_token = await _create_captcha_token(
            device_id, user_agent=user_agent, cookie=cookie, action=action
        )
        payload = await _request_json(
            "GET",
            endpoint,
            headers=xunlei_headers(
                captcha_token=captcha_token,
                device_id=device_id,
                authorization=authorization,
                cookie=cookie,
                user_agent=user_agent,
            ),
            params=params,
        )
        return _own_file_info_from_payload(payload)

    info = await _get({"space": "", "usage": "CONSUME"})
    download_url = _inline_download_url(info)
    if not download_url:
        # 少数文件需要再去掉 usage 参数查一次原始详情才带 web_content_link。
        raw_info = await _get(None)
        raw_url = _inline_download_url(raw_info)
        if raw_url:
            info = raw_info or info
            download_url = raw_url
    return download_url, info


async def _rename_xunlei_own_file(
    file_id: str,
    new_name: str,
    *,
    device_id: str,
    user_agent: str,
    authorization: str,
    cookie: str,
) -> None:
    """重命名自己网盘内文件（压缩包被云解压挡链时，改名可重新拿到直链）。"""
    action = f"patch:/drive/v1/files/{file_id}"
    captcha_token = await _create_captcha_token(
        device_id, user_agent=user_agent, cookie=cookie, action=action
    )
    await _request_json(
        "PATCH",
        f"{XUNLEI_API_BASE}/files/{quote(str(file_id), safe='')}",
        headers=xunlei_headers(
            captcha_token=captcha_token,
            device_id=device_id,
            authorization=authorization,
            cookie=cookie,
            user_agent=user_agent,
        ),
        json_body={"name": str(new_name), "space": ""},
    )


async def _restore_xunlei_file(
    *,
    share_id: str,
    pass_code_token: str,
    file_id: str,
    ancestor_ids: List[str],
    device_id: str,
    user_agent: str,
    authorization: str,
    cookie: str,
) -> str:
    """把分享内单文件转存到自己网盘根目录，返回自己盘里的新 fid。"""
    # 1) 把转存目标固定为网盘根目录（参考实现在 restore 前先写该设置；失败不阻断）。
    try:
        settings_captcha = await _create_captcha_token(
            device_id, user_agent=user_agent, cookie=cookie, action=XUNLEI_RESTORE_ACTION
        )
        await _request_json(
            "POST",
            f"{XUNLEI_API_BASE}/settings",
            headers=xunlei_headers(
                captcha_token=settings_captcha,
                device_id=device_id,
                authorization=authorization,
                cookie=cookie,
                user_agent=user_agent,
            ),
            json_body={"item": "restore_path", "value": ""},
        )
        await _sleep(0.2)
    except XunleiApiError as exc:
        _LOGGER.info("迅雷 restore_path 设置失败（忽略）: stage=%s code=%s", exc.stage, exc.code)

    # 2) 提交转存。
    restore_captcha = await _create_captcha_token(
        device_id, user_agent=user_agent, cookie=cookie, action=XUNLEI_RESTORE_ACTION
    )
    payload = await _request_json(
        "POST",
        f"{XUNLEI_API_BASE}/share/restore",
        headers=xunlei_headers(
            captcha_token=restore_captcha,
            device_id=device_id,
            authorization=authorization,
            cookie=cookie,
            user_agent=user_agent,
        ),
        json_body={
            "parent_id": "",
            "share_id": share_id,
            "pass_code_token": pass_code_token,
            "ancestor_ids": list(ancestor_ids or []),
            "file_ids": [file_id],
            "specify_parent_id": True,
        },
    )
    unwrapped_restore = _unwrap(payload)
    if isinstance(unwrapped_restore, Mapping) and str(unwrapped_restore.get("error") or "").strip():
        raise XunleiApiError(
            f"迅雷转存失败：{_short_text(_extract_error_message(unwrapped_restore), 160)}",
            stage="restore",
            diagnostics={"stage": "restore", "share_id": share_id, "file_id": file_id},
        )
    file_map = _extract_restore_file_map(payload)
    own_id = file_map.get(file_id) or _extract_restore_direct_id(payload)
    status = _extract_restore_status(payload)
    task_id = _extract_restore_task_id(payload)
    if status in _RESTORE_ERROR_STATUS:
        raise XunleiApiError(
            f"迅雷转存失败：{_extract_error_message(payload) or '上游任务失败'}",
            stage="restore",
            diagnostics={"stage": "restore", "share_id": share_id, "file_id": file_id},
        )

    # 3) 上游返回任务时轮询到完成/拿到映射（有的实现立即给 trace_file_ids）。
    if task_id and (not own_id or status not in _RESTORE_COMPLETE_STATUS):
        task_headers = xunlei_headers(
            device_id=device_id,
            authorization=authorization,
            cookie=cookie,
            user_agent=user_agent,
        )
        task_url = f"{XUNLEI_API_BASE}/tasks/{quote(str(task_id), safe='')}"
        last_status = status
        for index in range(max(1, int(_RESTORE_MAX_POLLS))):
            await _sleep(_RESTORE_POLL_INTERVAL)
            task_payload = await _request_json("GET", task_url, headers=task_headers)
            file_map.update(_extract_restore_file_map(task_payload))
            own_id = own_id or file_map.get(file_id) or _extract_restore_direct_id(task_payload)
            task_status = _extract_restore_status(task_payload)
            if task_status:
                last_status = task_status
            if last_status in _RESTORE_ERROR_STATUS:
                raise XunleiApiError(
                    f"迅雷转存任务失败：{_extract_error_message(task_payload) or '上游任务失败'}",
                    stage="restore",
                    diagnostics={
                        "stage": "restore",
                        "share_id": share_id,
                        "file_id": file_id,
                        "task_id": str(task_id),
                    },
                )
            if own_id and last_status in _RESTORE_COMPLETE_STATUS:
                break
            if own_id and not task_status:
                break
        else:
            if not own_id:
                raise XunleiApiError(
                    "迅雷转存任务超时：未取得转存后的文件 ID，请稍后重试",
                    stage="restore",
                    diagnostics={
                        "stage": "restore",
                        "share_id": share_id,
                        "file_id": file_id,
                        "task_id": str(task_id),
                        "status": last_status,
                    },
                )

    if not own_id:
        raise XunleiApiError(
            "迅雷转存没有返回新文件 ID（可能分享者就是当前账号，或上游改版）；请稍后重试",
            stage="restore",
            diagnostics={
                "stage": "restore",
                "share_id": share_id,
                "file_id": file_id,
                "task_id": str(task_id),
                "status": status,
            },
        )
    _LOGGER.info("迅雷转存完成: share_id=%s file_id=%s restored_id=%s", share_id, file_id, own_id)
    return own_id


async def _transfer_xunlei_file_and_get_url(
    *,
    share_id: str,
    pass_code_token: str,
    entry: Mapping[str, Any],
    file_id: str,
    display_name: str,
    device_id: str,
    user_agent: str,
    authorization: str,
    cookie: str,
    share_ctx: Dict[str, Any],
) -> Tuple[str, Dict[str, Any]]:
    """登录态下取分享文件直链：同号直查 / 异号转存 → 取自己盘文件详情直链。"""
    own_user = xunlei_authorization_user_id(authorization)
    sharer = str(share_ctx.get("sharer_id") or entry.get("user_id") or "").strip()
    restored_id = str(entry.get("restored_fid") or "").strip()
    if not restored_id:
        if own_user and sharer and own_user == sharer:
            restored_id = file_id
        else:
            ancestor_ids = entry.get("ancestor_ids")
            if not isinstance(ancestor_ids, list):
                folder_id = str(entry.get("folder_id") or "").strip()
                ancestor_ids = [folder_id] if folder_id else []
            restored_id = await _restore_xunlei_file(
                share_id=share_id,
                pass_code_token=pass_code_token,
                file_id=file_id,
                ancestor_ids=[str(item) for item in ancestor_ids if str(item or "").strip()],
                device_id=device_id,
                user_agent=user_agent,
                authorization=authorization,
                cookie=cookie,
            )
            if isinstance(entry, dict):
                entry["restored_fid"] = restored_id
            restored = share_ctx.get("restored_fids")
            if not isinstance(restored, dict):
                restored = {}
                share_ctx["restored_fids"] = restored
            restored[file_id] = restored_id

    download_url, info = await _fetch_xunlei_own_file_url(
        restored_id,
        device_id=device_id,
        user_agent=user_agent,
        authorization=authorization,
        cookie=cookie,
    )
    if not download_url and re.search(r"\.(?:zip|7z|rar)$", display_name, flags=re.IGNORECASE):
        # 压缩包详情可能被云解压功能挡链：改名一次后再查（参考实测实现）。
        suffix = f"{int.from_bytes(os.urandom(2), 'big') % 1000:03d}"
        renamed = f"{display_name}.{suffix}"
        try:
            await _rename_xunlei_own_file(
                restored_id,
                renamed,
                device_id=device_id,
                user_agent=user_agent,
                authorization=authorization,
                cookie=cookie,
            )
            await _sleep(1.0)
            download_url, info = await _fetch_xunlei_own_file_url(
                restored_id,
                device_id=device_id,
                user_agent=user_agent,
                authorization=authorization,
                cookie=cookie,
            )
            if download_url and isinstance(entry, dict):
                entry["name"] = renamed
        except XunleiApiError as exc:
            _LOGGER.info("迅雷压缩包改名取链失败: stage=%s code=%s", exc.stage, exc.code)

    if not download_url:
        raise XunleiApiError(
            f"迅雷已把「{display_name}」转存到你的网盘，但文件详情仍未返回下载直链"
            "（可能需要在迅雷 App 中打开确认，或稍后重试）。",
            stage="download",
            diagnostics={
                "stage": "download",
                "file_id": file_id,
                "restored_fid": restored_id,
                "file_name": display_name,
            },
        )
    return download_url, info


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
    sharer_id = ""
    pages_total = 0
    file_count = 0
    seen_folders: set = set()
    # BFS：保持与网页端一致的层级顺序，同时避免深目录递归爆栈。
    queue: List[Tuple[str, str, List[str]]] = [("", "", [])]
    while queue:
        parent_id, folder_path, ancestors = queue.pop(0)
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
            sharer_id = sharer_id or _get_share_user_id(response)
            items = _get_share_files(response)
            for item in items:
                item_id = _get_item_id(item)
                if not item_id:
                    continue
                name = _get_item_name(item)
                folder = _is_folder_item(item)
                item_user_id = str(item.get("user_id") or "").strip()
                if item_user_id and not sharer_id:
                    sharer_id = item_user_id
                entry: Dict[str, Any] = {
                    "file_id": item_id,
                    "name": name,
                    "size": _get_item_size(item),
                    "is_folder": folder,
                    "folder_id": parent_id,
                    "folder_path": folder_path,
                    "path": f"{folder_path}{name}",
                    "ancestor_ids": list(ancestors),
                }
                if item_user_id:
                    entry["user_id"] = item_user_id
                inline_url = _inline_download_url(item)
                if inline_url:
                    entry["download_url"] = inline_url
                entries.append(entry)
                if folder:
                    if item_id in seen_folders:
                        continue
                    seen_folders.add(item_id)
                    queue.append((item_id, f"{folder_path}{name}/", [*ancestors, item_id]))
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
        "sharer_id": sharer_id,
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
    refresh_token: str = "",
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
    effective_refresh = str(refresh_token or "").strip()
    credentials_updated: Dict[str, Any] = {}
    refresh_failed = False
    if effective_refresh:
        # 扫码得到的 refresh_token 优先换新 access_token（与解析同 client，无需 secret）。
        # 刷新失败不阻断：继续用现有 Authorization 尝试；真 401 时再走匿名兜底。
        try:
            refreshed = await refresh_xunlei_access_token(
                effective_refresh, device_id=effective_device_id, user_agent=effective_ua
            )
        except XunleiApiError as exc:
            refresh_failed = True
            _LOGGER.info("迅雷 refresh_token 刷新失败（继续用现有 Authorization）: %s", exc)
        else:
            normalized_auth = str(refreshed.get("authorization") or "").strip() or normalized_auth
            effective_refresh = str(refreshed.get("refresh_token") or effective_refresh).strip()
            credentials_updated = {
                "authorization": refreshed["authorization"],
                "refresh_token": refreshed["refresh_token"],
                "expires_at": refreshed["expires_at"],
                "user_id": refreshed["user_id"],
            }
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
        "token_refreshed": bool(credentials_updated),
        "refresh_failed": refresh_failed,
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
        "sharer_id": str(collected.get("sharer_id") or ""),
        "pages": int(collected.get("pages") or 0),
        "files": entries,
        # 私有键：只用于本次进程内继续取直链；任务持久化时 `_compact_share_ctx` 会丢弃 `_` 前缀键。
        # 已降级为匿名解析时不再保留可能失效的凭据，避免后续 file_info 再次 401。
        "_authorization": "" if anonymous_fallback else normalized_auth,
        "_cookie": "" if anonymous_fallback else normalized_cookie,
        "_refresh_token": effective_refresh,
    }
    # 可持久化元数据只留 expires_at（access_token 到期时间）；refresh_token 是能换
    # access_token 的长期凭据，只留在 store，不写进任务 share_ctx（避免旧任务复活
    # 已登出/已更换的账号）。`_authorization`/`_cookie` 等私有键也在 compact 时丢弃。
    if credentials_updated.get("expires_at"):
        share_ctx["expires_at"] = int(credentials_updated["expires_at"])
    if credentials_updated:
        share_ctx[_CREDENTIALS_UPDATED_KEY] = credentials_updated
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
    refresh_token: str = "",
    on_credentials_refreshed: Optional[Callable[[Dict[str, Any]], Any]] = None,
) -> str:
    """获取分享内单文件的可下载直链。

    - 分享列表里已经带 web_content_link/links 时直接复用（不额外请求）；
    - 否则调用 GET /share/file_info 取直链（公开分享可匿名）；
    - 登录态下 file_info 没给直链时走转存：同号直查 / 异号 ``share/restore`` →
      自己的 ``/files/{id}?usage=CONSUME`` 取链（压缩包无链时改名后再查）；
    - 传入 ``refresh_token``（或 ``share_ctx["_refresh_token"]``）时先刷新 access_token，
      轮换后的新凭据放在 ``share_ctx["_credentials_updated"]`` 并可通过
      ``on_credentials_refreshed`` 回调交给调用方写 store；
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
    effective_refresh = str(refresh_token or share_ctx.get("_refresh_token") or "").strip()

    async def _publish_credentials(updated: Mapping[str, Any]) -> None:
        updates = {
            "authorization": str(updated.get("authorization") or ""),
            "refresh_token": str(updated.get("refresh_token") or ""),
            "expires_at": int(updated.get("expires_at") or 0),
            "user_id": str(updated.get("user_id") or ""),
        }
        share_ctx[_CREDENTIALS_UPDATED_KEY] = dict(updates)
        # 只留 expires_at 元数据；refresh_token 仅经回调写回 store，不再进任务
        # share_ctx（旧任务的旧 refresh 不应覆盖当前登录账号）。
        if updates["expires_at"]:
            share_ctx["expires_at"] = updates["expires_at"]
        if on_credentials_refreshed is None:
            return
        try:
            result = on_credentials_refreshed(dict(updates))
            if asyncio.iscoroutine(result):
                await result
        except Exception as exc:  # noqa: BLE001 - 回调失败不影响取链
            _LOGGER.warning("迅雷凭据刷新回调失败: %s", _short_text(exc, 120))

    if effective_refresh:
        # 扫码得到的 refresh_token 会轮换：先刷新再请求，避免 access_token 过期后 401。
        # 刷新失败（网络抖动）时继续尝试现有 Authorization，真 401 再走匿名兜底。
        try:
            refreshed = await refresh_xunlei_access_token(
                effective_refresh, device_id=effective_device, user_agent=effective_ua
            )
        except XunleiApiError as exc:
            _LOGGER.info("迅雷 refresh_token 刷新失败（继续用现有 Authorization）: %s", exc)
            share_ctx["_refresh_failed"] = True
        else:
            effective_auth = str(refreshed.get("authorization") or "").strip() or effective_auth
            effective_refresh = str(refreshed.get("refresh_token") or effective_refresh).strip()
            share_ctx["_authorization"] = effective_auth
            share_ctx["_refresh_token"] = effective_refresh
            share_ctx.pop("_refresh_failed", None)
            await _publish_credentials(refreshed)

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

    anonymous_file_info = False
    try:
        payload = await _file_info_once()
    except XunleiApiError as exc:
        # 凭据可能已过期：公开分享的直链允许匿名获取，先降级重试一次。
        if not is_xunlei_auth_error(exc) or not (effective_auth or effective_cookie):
            raise
        try:
            payload = await _file_info_once(use_credentials=False)
            anonymous_file_info = True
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
    used_transfer = False
    if not download_url and effective_auth and not anonymous_file_info:
        # 普通分享的 file_info 只给元数据；需要把文件转存到自己网盘后取链
        # （同号分享可直接按 file_id 查自己盘文件详情）。
        download_url, info = await _transfer_xunlei_file_and_get_url(
            share_id=share_id,
            pass_code_token=str(share_ctx.get("pass_code_token") or ""),
            entry=entry,
            file_id=target,
            display_name=display_name,
            device_id=effective_device,
            user_agent=effective_ua,
            authorization=effective_auth,
            cookie=effective_cookie,
            share_ctx=share_ctx,
        )
        used_transfer = True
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
    if used_transfer:
        entry["transferred"] = True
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


def _xunlei_error_statuses(exc: XunleiApiError) -> set[int]:
    """异常里可能来自 HTTP 状态码的数值（status/code/diagnostics.status）。"""
    statuses: set[int] = set()
    for value in (exc.status, exc.code, exc.diagnostics.get("status")):
        numeric = _coerce_code(value)
        if numeric is not None:
            statuses.add(numeric)
    return statuses


def _is_xunlei_unavailable_error(exc: XunleiApiError) -> bool:
    """405/5xx/429/HTML/网络/captcha 等接口层错误：不能判成登录失效。"""
    statuses = _xunlei_error_statuses(exc)
    # HTTP 5xx/405/408/425/429 优先判 unavailable，即使响应体碰巧带 auth 错误码。
    if any(status >= 500 or status in _HEALTH_UNAVAILABLE_HTTP for status in statuses):
        return True
    if is_xunlei_auth_error(exc):
        return False
    if exc.stage in {"network", "parse", "empty_response", "http", "captcha"}:
        return True
    return _is_captcha_error(exc)


def _mark_xunlei_health_405_cooldown() -> None:
    global _HEALTH_405_COOLDOWN_UNTIL
    _HEALTH_405_COOLDOWN_UNTIL = time.monotonic() + _HEALTH_405_COOLDOWN_SECONDS


def _health_unavailable(error: str = "") -> Dict[str, Any]:
    """健康检查接口层不可用：保持登录态，不误报 login_invalid。"""
    return {
        "ok": False,
        "stage": "unavailable",
        "message": "迅雷网盘接口暂时不可用，登录态已保留，请稍后重试",
        "error": str(error or "迅雷网盘接口暂时不可用，登录态已保留"),
        "user": "",
        "has_authorization": False,
        "has_cookie": False,
    }


def xunlei_health_with_refresh(
    health: Mapping[str, Any], refresh_error: Any = ""
) -> Tuple[str, str, str, bool]:
    """合并 refresh 失败与 pan health 结果，返回 (stage, message, error, needs_relogin)。

    refresh 端点 405/5xx/429/超时（``diagnostics["transient"]``）时，旧 access_token
    即使探测失败也不能提示重新扫码：归为 ``unavailable`` 并保留登录态。
    ``refresh_error`` 可以是异常对象（读 diagnostics）或字符串。
    非瞬态 refresh 失败说明 refresh_token 已失效：即使 pan health 是 unavailable，
    也要置为 ``login_invalid`` 并带 ``needs_relogin=True``，不能被泛型“暂不可用”UI 隐藏。
    """
    data = health if isinstance(health, Mapping) else {}
    ok = bool(data.get("ok"))
    message = str(data.get("message") or "")
    error = str(data.get("error") or "")
    stage = str(data.get("stage") or ("ok" if ok else "error"))
    refresh_text = str(refresh_error or "")
    diagnostics = getattr(refresh_error, "diagnostics", None)
    transient = bool(isinstance(diagnostics, Mapping) and diagnostics.get("transient"))
    if not ok and transient:
        stage = "unavailable"
        if "暂时不可用" not in message:
            message = "迅雷网盘接口暂时不可用，登录态已保留，请稍后重试"
    if not ok and refresh_text:
        relay = f"access_token 刷新失败：{refresh_text}"
        if transient:
            message = f"{message or '迅雷网盘登录校验失败'}；{relay}"
        elif stage == "login_invalid":
            message = f"{message or '迅雷网盘登录校验失败'}；{relay}"
        else:
            unavailable_note = "；网盘接口暂时不可用，无法用旧 access_token 复核，请重新扫码登录" if "暂时不可用" in message else "；请重新扫码登录"
            stage = "login_invalid"
            message = f"{relay}{unavailable_note}"
        error = error or refresh_text
    needs_relogin = bool(
        not ok and (stage == "login_invalid" or (refresh_text and not transient))
    )
    return stage, message, error, needs_relogin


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

    if time.monotonic() < _HEALTH_405_COOLDOWN_UNTIL:
        result = _health_unavailable("迅雷网盘接口暂时不可用（405 冷却中）")
        result["has_authorization"] = bool(normalized_auth)
        result["has_cookie"] = bool(normalized_cookie)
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
        if _is_xunlei_unavailable_error(exc):
            if 405 in _xunlei_error_statuses(exc):
                _mark_xunlei_health_405_cooldown()
            result = _health_unavailable(str(exc))
        elif is_xunlei_auth_error(exc):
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
    "XUNLEI_TOKEN_URL",
    "XUNLEI_AUTH_CLIENT_ID",
    "XUNLEI_NAS_CLIENT_ID",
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
    "xunlei_health_with_refresh",
    "parse_xunlei_share_url",
    "canonical_share_url",
    "generate_device_id",
    "resolve_device_id",
    "normalize_cookie",
    "normalize_authorization",
    "xunlei_authorization_user_id",
    "xunlei_headers",
    "headers",
    "md5_hex",
    "captcha_sign",
    "captcha_payload",
    "refresh_xunlei_access_token",
    "resolve_xunlei_share",
    "fetch_xunlei_download_url",
    "check_xunlei_health",
]
