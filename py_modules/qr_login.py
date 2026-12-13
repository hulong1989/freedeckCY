"""夸克网盘 / 迅雷网盘扫码登录（QAM 原生扫码，不逆向网页私有接口）。

协议
----
夸克（CAS 网页扫码）：
1. ``GET uop.quark.cn/cas/ajax/getTokenForQrcodeLogin?client_id=532&v=1.2``
   → ``status=2000000``，``data.members.token``；
2. 二维码内容 ``https://su.quark.cn/4_eMHBJ?token=<token>&client_id=532&...``；
3. ``GET .../getServiceTicketByQrcodeToken``：``50004001`` 等待扫码，
   ``2000000`` + ``data.members.service_ticket`` 成功，``50004002/3/4`` 失败；
4. 用同一个 aiohttp session ``GET pan.quark.cn/account/info?st=<ticket>&lw=scan``，
   收集 Set-Cookie 拼成 Cookie header，并尽力读取昵称。

迅雷（OAuth 2.0 Device Authorization Grant，官方 xluser 接口）：
1. ``POST xluser-ssl.xunlei.com/v1/auth/device/code``（``client_id`` 固定）拿到
   ``device_code`` / ``verification_uri_complete``；
2. 二维码内容 ``.../xluser.core.login/v3/qrlogin?redirect_uri=<urlencode(vc)>``；
3. 轮询 ``POST /v1/auth/token``：``authorization_pending`` / ``slow_down`` 等待，
   ``access_token`` 成功，``expired_token`` 过期，``access_denied`` 拒绝；
4. 保存 ``Authorization: Bearer <access_token>`` 与 refresh_token。

安全约束
--------
- 二维码用 vendored 纯 Python ``qrcode`` 生成 SVG data URI，不依赖 Pillow；
- ``start()`` / ``poll()`` / ``cancel()`` 的返回值（会进 QAM RPC）**只含**
  ``provider/stage/message/qr_svg/account/expires_at`` 等公开字段，
  绝不包含 token/cookie/authorization 明文；
- 凭证只通过 ``take_credentials()`` 一次性交给 ``login_flow`` 写 store；
- 上游错误正文/异常统一经 :func:`_safe_detail` 脱敏，日志只记长度与状态码。
"""

from __future__ import annotations

import asyncio
import base64
import io
import json
import logging
import re
import time
import uuid
from typing import Any, Callable, Dict, Mapping, Optional, Tuple
from urllib.parse import quote

import aiohttp
from yarl import URL

from xunlei_client import XUNLEI_UA
from tianyi_client import build_tls_context

_LOGGER = logging.getLogger("freedeckcy")

QR_SVG_PREFIX = "data:image/svg+xml;base64,"

# ---------------------------------------------------------------------------
# 夸克协议常量
# ---------------------------------------------------------------------------

PROVIDER_QUARK = "quark"
PROVIDER_XUNLEI = "xunlei"

QUARK_TOKEN_URL = "https://uop.quark.cn/cas/ajax/getTokenForQrcodeLogin"
QUARK_TICKET_URL = "https://uop.quark.cn/cas/ajax/getServiceTicketByQrcodeToken"
QUARK_ACCOUNT_URL = "https://pan.quark.cn/account/info"
QUARK_QR_BASE = "https://su.quark.cn/4_eMHBJ"
QUARK_CLIENT_ID = "532"
QUARK_API_VERSION = "1.2"
QUARK_REFERER = "https://pan.quark.cn/"
QUARK_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)
# 与夸克网页端二维码参数保持一致（| @ : 是官方原文，不要二次编码）。
QUARK_QR_BIZ_PARAMS = (
    "uc_param_str=&uc_biz_str="
    "S:custom|OPT:SAREA@0|OPT:IMMERSIVE@1|OPT:BACK_BTN_STYLE@0"
)
QUARK_QR_TTL_SECONDS = 180.0
QUARK_STATUS_SUCCESS = 2000000
QUARK_STATUS_WAITING = 50004001
QUARK_STATUS_FAILED = frozenset({50004002, 50004003, 50004004})

# ---------------------------------------------------------------------------
# 迅雷协议常量
# ---------------------------------------------------------------------------

XUNLEI_DEVICE_CODE_URL = "https://xluser-ssl.xunlei.com/v1/auth/device/code"
XUNLEI_TOKEN_URL = "https://xluser-ssl.xunlei.com/v1/auth/token"
XUNLEI_QR_URL = "https://xluser-ssl.xunlei.com/xluser.core.login/v3/qrlogin"
XUNLEI_QR_CLIENT_ID = "XW5SkOhLDjnOZP7J"
XUNLEI_DEVICE_GRANT_TYPE = "urn:ietf:params:oauth:grant-type:device_code"
XUNLEI_REFERER = "https://pan.xunlei.com/"
XUNLEI_QR_TTL_SECONDS = 180.0
XUNLEI_QR_MIN_TTL_SECONDS = 30.0
XUNLEI_QR_MAX_TTL_SECONDS = 900.0
XUNLEI_PROFILE_URLS = (
    "https://api-pan.xunlei.com/drive/v1/user/me",
    "https://api-pan.xunlei.com/drive/v1/member",
)
# QAM 前端固定 1.5~2s 轮询一次，后端把该建议值一并返回。
QR_POLL_INTERVAL_SECONDS = 1.8

_HTTP_TIMEOUT_SECONDS = 12.0

# 上游错误正文/异常里可能回显凭证，进入日志/返回值前统一脱敏。
_SENSITIVE_TEXT_RE = re.compile(
    r"(?i)\b(bduss|stoken|ptoken|cookie|set[-_]?cookie|token|access[_\-]?token|"
    r"refresh[_\-]?token|service[_\-]?ticket|device[_\-]?code|authorization|"
    r"__pus|__puus|secret|sign|st)\b(\s*[=:]\s*)([^\s&;,\"']+)"
)
_CONTROL_CHARS_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")


class QrLoginError(RuntimeError):
    """扫码登录失败（消息必须已脱敏，不能带凭证）。"""


# ---------------------------------------------------------------------------
# 通用 helpers
# ---------------------------------------------------------------------------


def _safe_detail(value: Any, limit: int = 200) -> str:
    """把上游异常/响应压成单行并遮蔽凭证类键值，避免错误信息泄露。"""
    text = _CONTROL_CHARS_RE.sub(" ", str(value or ""))
    text = re.sub(r"\s+", " ", text).strip()
    text = _SENSITIVE_TEXT_RE.sub(
        lambda match: f"{match.group(1)}{match.group(2)}<redacted>", text
    )
    return text[: max(1, int(limit))]


def _failure_detail(exc: BaseException, limit: int = 240) -> str:
    """异常 → 可安全放进 QAM status.message 的字符串。"""
    if isinstance(exc, QrLoginError):
        return _safe_detail(str(exc), limit)
    return _safe_detail(f"{type(exc).__name__}: {exc}", limit)


def _as_int(value: Any, default: int = 0) -> int:
    try:
        return int(str(value).strip())
    except (TypeError, ValueError):
        return int(default)


def _as_dict(value: Any) -> Dict[str, Any]:
    return dict(value) if isinstance(value, Mapping) else {}


def _member_dict(payload: Mapping[str, Any], key: str = "members") -> Dict[str, Any]:
    data = payload.get("data")
    if not isinstance(data, Mapping):
        return {}
    members = data.get(key)
    return dict(members) if isinstance(members, Mapping) else {}


def _parse_json_text(raw_text: str) -> Dict[str, Any]:
    """解析 JSON / JSONP 风格响应；失败返回空 dict（由调用方报状态错误）。"""
    raw = str(raw_text or "").strip()
    if not raw:
        return {}
    try:
        data = json.loads(raw)
    except Exception:
        match = re.search(r"\{.*\}", raw, re.S)
        if not match:
            return {}
        try:
            data = json.loads(match.group(0))
        except Exception:
            return {}
    return dict(data) if isinstance(data, Mapping) else {}


def _header_text(status: int, detail: str = "") -> str:
    suffix = f"：{_safe_detail(detail, 200)}" if str(detail or "").strip() else ""
    return f"HTTP {int(status)}{suffix}"


# ---------------------------------------------------------------------------
# 二维码生成（纯 Python qrcode，SVG data URI；不依赖 Pillow）
# ---------------------------------------------------------------------------


def build_qr_svg_data_uri(content: str) -> str:
    """把任意字符串编码成 ``data:image/svg+xml;base64,...`` 二维码。"""
    text = str(content or "").strip()
    if not text:
        raise QrLoginError("二维码内容为空")
    try:
        import qrcode
        from qrcode.image.svg import SvgPathImage
    except Exception as exc:  # pragma: no cover - vendored 包缺失时给出明确提示
        raise QrLoginError(f"二维码组件不可用：{_failure_detail(exc, 120)}") from exc
    try:
        qr = qrcode.QRCode(
            version=None,
            error_correction=qrcode.constants.ERROR_CORRECT_M,
            box_size=10,
            border=2,
            image_factory=SvgPathImage,
        )
        qr.add_data(text)
        qr.make(fit=True)
        image = qr.make_image()
        buffer = io.BytesIO()
        image.save(buffer)
        raw_svg = buffer.getvalue()
    except Exception as exc:
        raise QrLoginError(f"二维码生成失败：{_failure_detail(exc, 120)}") from exc
    if not raw_svg:
        raise QrLoginError("二维码生成失败（SVG 为空）")
    return QR_SVG_PREFIX + base64.b64encode(raw_svg).decode("ascii")


# ---------------------------------------------------------------------------
# HTTP 会话薄封装（同一 session + unsafe CookieJar，便于夸克扫码同会话换 Cookie）
# ---------------------------------------------------------------------------


class QrHttp:
    """aiohttp 会话薄封装；测试可注入实现相同接口的假对象。"""

    def __init__(self, session: aiohttp.ClientSession):
        self._session = session
        self._closed = False

    @classmethod
    def create(cls, *, timeout: float = _HTTP_TIMEOUT_SECONDS) -> "QrHttp":
        client_timeout = aiohttp.ClientTimeout(
            total=float(timeout), connect=8.0, sock_connect=8.0, sock_read=float(timeout)
        )
        session = aiohttp.ClientSession(
            timeout=client_timeout,
            cookie_jar=aiohttp.CookieJar(unsafe=True),
            connector=aiohttp.TCPConnector(ssl=build_tls_context()),
        )
        return cls(session)

    @property
    def closed(self) -> bool:
        return self._closed

    async def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        try:
            await self._session.close()
        except Exception:  # noqa: BLE001 - 关闭失败不应影响登录流程
            pass

    async def request_json(
        self,
        method: str,
        url: str,
        *,
        params: Optional[Mapping[str, Any]] = None,
        payload: Optional[Mapping[str, Any]] = None,
        headers: Optional[Mapping[str, str]] = None,
    ) -> Tuple[int, Dict[str, Any], str]:
        """发起请求并返回 (HTTP 状态码, 解析后的 dict, 响应文本)。

        响应文本只在调用方内部用于脱敏诊断，不会直接回传前端。
        """
        request_headers = {str(k): str(v) for k, v in (headers or {}).items()}
        if payload is not None:
            request_headers.setdefault("Content-Type", "application/json")
        async with self._session.request(
            str(method or "GET").upper(),
            str(url),
            params=dict(params or {}) or None,
            json=dict(payload) if payload is not None else None,
            headers=request_headers or None,
        ) as response:
            status = int(response.status)
            text = await response.text()
        return status, _parse_json_text(text), str(text or "")

    def cookie_header(self, url: str) -> str:
        """从与扫码同源的 CookieJar 拼出 ``a=b; c=d``；不包含其它域。"""
        session = self._session
        jar = getattr(session, "cookie_jar", None)
        if jar is None:
            return ""
        pairs: list[tuple[str, str]] = []
        try:
            filtered = jar.filter_cookies(URL(str(url)))
            pairs = [(str(key), str(getattr(value, "value", "") or "")) for key, value in filtered.items()]
        except Exception:  # noqa: BLE001 - CookieJar 结构变化时降级为全量过滤
            pairs = []
        if not pairs:
            try:
                for cookie in jar:
                    domain = str(getattr(cookie, "domain", "") or "").lstrip(".")
                    key = str(getattr(cookie, "key", "") or "")
                    value = str(getattr(cookie, "value", "") or "")
                    if key and value and (not domain or "quark.cn" in domain or "xunlei" in domain):
                        pairs.append((key, value))
            except Exception:  # noqa: BLE001
                pairs = []
        return "; ".join(f"{key}={value}" for key, value in pairs if key and value)


# ---------------------------------------------------------------------------
# 夸克：内容 / 解析 / 会话
# ---------------------------------------------------------------------------


def build_quark_qr_content(token: str) -> str:
    """构造夸克扫码二维码内容（token 做 URL 编码，其余参数保持官方原文）。"""
    value = str(token or "").strip()
    if not value:
        raise QrLoginError("夸克二维码 token 为空")
    return (
        f"{QUARK_QR_BASE}?token={quote(value, safe='')}&client_id={QUARK_CLIENT_ID}"
        f"&ssb=weblogin&{QUARK_QR_BIZ_PARAMS}"
    )


def parse_quark_token_payload(payload: Mapping[str, Any]) -> str:
    """解析 getTokenForQrcodeLogin：返回二维码 token，失败抛 QrLoginError。"""
    data = _as_dict(payload)
    status = _as_int(data.get("status"), -1)
    if status != QUARK_STATUS_SUCCESS:
        message = _safe_detail(data.get("message") or data.get("msg") or "", 160)
        detail = f"：{message}" if message else ""
        raise QrLoginError(f"获取夸克二维码失败（status={status}{detail}）")
    token = str(_member_dict(data).get("token") or "").strip()
    if not token:
        raise QrLoginError("夸克二维码响应缺少 token")
    return token


def parse_quark_ticket_payload(payload: Mapping[str, Any]) -> Dict[str, Any]:
    """解析 getServiceTicketByQrcodeToken 的单次轮询结果。

    返回 ``{"status": waiting|success|failed, "service_ticket": ..., "message": ...}``。
    50004002/3/4 按协议视为失败（分别提示失效 / 取消 / 拒绝）。
    """
    data = _as_dict(payload)
    status = _as_int(data.get("status"), -1)
    if status == QUARK_STATUS_SUCCESS:
        ticket = str(_member_dict(data).get("service_ticket") or "").strip()
        if not ticket:
            return {"status": "failed", "message": "夸克扫码已确认，但未返回 service_ticket"}
        return {"status": "success", "service_ticket": ticket}
    if status == QUARK_STATUS_WAITING:
        return {"status": "waiting", "message": "等待手机夸克 App 扫码"}
    if status in QUARK_STATUS_FAILED:
        return {"status": "failed", "message": _quark_ticket_failure_message(status)}
    message = _safe_detail(data.get("message") or data.get("msg") or "", 160)
    detail = f"：{message}" if message else ""
    return {"status": "failed", "message": f"夸克扫码状态异常（status={status}{detail}）"}


def _quark_ticket_failure_message(status: int) -> str:
    if status == 50004002:
        return "二维码已失效，请重新获取"
    if status == 50004003:
        return "手机端已取消登录，请重新扫码"
    return "手机端未确认登录，请重新扫码"


def _extract_quark_account(payload: Mapping[str, Any]) -> str:
    """从 /account/info 响应里尽力提取昵称（兼容常见字段名/层级）。"""
    data = _as_dict(payload)
    candidates: list[Any] = []
    for source in (data.get("data"), data.get("result"), data):
        source_dict = _as_dict(source)
        for key in ("nickname", "nick_name", "user_name", "userName", "name", "account"):
            candidates.append(source_dict.get(key))
        for nested in ("user", "member", "profile", "base"):
            nested_dict = _as_dict(source_dict.get(nested))
            for key in ("nickname", "nick_name", "user_name", "userName", "name"):
                candidates.append(nested_dict.get(key))
    for candidate in candidates:
        text = str(candidate or "").strip()
        if text:
            return text[:80]
    return ""


class QuarkQrSession:
    """夸克扫码会话：start → poll* → take_credentials/cancel。"""

    provider = PROVIDER_QUARK

    def __init__(
        self,
        *,
        http: Any = None,
        ttl_seconds: float = QUARK_QR_TTL_SECONDS,
        clock: Callable[[], float] = time.time,
    ):
        self._http = http
        self._ttl = max(30.0, float(ttl_seconds))
        self._clock = clock
        self._request_id = uuid.uuid4().hex
        self._token = ""
        self._qr_svg = ""
        self._expires_at = 0
        self._stage = "idle"
        self._message = "未开始"
        self._account = ""
        self._credentials: Dict[str, str] = {}
        self._started = False

    @property
    def started(self) -> bool:
        return bool(self._started)

    def _now(self) -> float:
        try:
            return float(self._clock())
        except Exception:  # noqa: BLE001
            return float(time.time())

    def snapshot(self) -> Dict[str, Any]:
        """对外公开状态：不含 token/cookie 等凭证。"""
        return {
            "provider": self.provider,
            "stage": str(self._stage or "idle"),
            "message": str(self._message or ""),
            "qr_svg": str(self._qr_svg or ""),
            "account": str(self._account or ""),
            "expires_at": int(self._expires_at or 0),
            "poll_interval": QR_POLL_INTERVAL_SECONDS,
        }

    def take_credentials(self) -> Dict[str, str]:
        """一次性取走写 store 所需凭证（取走后清空，避免重复保存）。"""
        credentials = dict(self._credentials or {})
        self._credentials = {}
        return credentials

    def _ensure_http(self) -> Any:
        if self._http is None or getattr(self._http, "closed", False):
            self._http = QrHttp.create()
        return self._http

    async def _close_http(self) -> None:
        http, self._http = self._http, None
        if http is None:
            return
        try:
            await http.close()
        except Exception:  # noqa: BLE001
            pass

    def _reset_terminal(self) -> None:
        self._started = False
        self._token = ""
        self._qr_svg = ""
        self._expires_at = 0
        self._request_id = uuid.uuid4().hex

    def _fail(self, message: str) -> Dict[str, Any]:
        self._stage = "failed"
        self._message = _safe_detail(message, 240)
        self._reset_terminal()
        return self.snapshot()

    async def start(self) -> Dict[str, Any]:
        if self._started:
            return self.snapshot()
        self._stage = "starting"
        self._message = "正在获取夸克二维码"
        try:
            http = self._ensure_http()
            params = {
                "client_id": QUARK_CLIENT_ID,
                "v": QUARK_API_VERSION,
                "request_id": self._request_id,
            }
            status, payload, text = await http.request_json(
                "GET", QUARK_TOKEN_URL, params=params, headers=_quark_headers()
            )
            if status >= 400:
                raise QrLoginError(f"夸克二维码接口失败（{_header_text(status, text)}）")
            token = parse_quark_token_payload(payload)
            qr_svg = await asyncio.to_thread(build_qr_svg_data_uri, build_quark_qr_content(token))
            self._token = token
            self._qr_svg = qr_svg
            self._expires_at = self._now() + self._ttl
            self._stage = "waiting"
            self._message = "请使用手机夸克 App 扫码登录"
            self._started = True
            _LOGGER.info("Quark QR ready token_len=%s", len(token))
            return self.snapshot()
        except Exception as exc:  # noqa: BLE001 - 统一转 failed 状态，不向前端抛栈
            _LOGGER.warning("Quark QR start failed: %s", _failure_detail(exc))
            await self._close_http()
            return self._fail(f"获取夸克二维码失败：{_failure_detail(exc)}")

    async def poll(self) -> Dict[str, Any]:
        if not self._started:
            return {
                "provider": self.provider,
                "stage": "idle",
                "message": "未开始夸克扫码登录",
                "qr_svg": "",
                "account": "",
                "expires_at": 0,
                "poll_interval": QR_POLL_INTERVAL_SECONDS,
            }
        if self._now() >= self._expires_at:
            await self._close_http()
            self._stage = "expired"
            self._message = "二维码已过期，请重新获取"
            self._reset_terminal()
            return self.snapshot()
        try:
            http = self._ensure_http()
            params = {
                "client_id": QUARK_CLIENT_ID,
                "v": QUARK_API_VERSION,
                "token": self._token,
                "request_id": self._request_id,
            }
            status, payload, text = await http.request_json(
                "GET", QUARK_TICKET_URL, params=params, headers=_quark_headers()
            )
            if status >= 400:
                raise QrLoginError(f"夸克扫码状态接口失败（{_header_text(status, text)}）")
            result = parse_quark_ticket_payload(payload)
        except Exception as exc:  # noqa: BLE001
            _LOGGER.warning("Quark QR poll failed: %s", _failure_detail(exc))
            await self._close_http()
            return self._fail(f"夸克扫码轮询失败：{_failure_detail(exc)}")
        if result.get("status") == "waiting":
            self._stage = "waiting"
            self._message = str(result.get("message") or "等待手机夸克 App 扫码")
            return self.snapshot()
        if result.get("status") != "success":
            await self._close_http()
            return self._fail(str(result.get("message") or "夸克扫码登录失败"))
        try:
            credentials = await self._complete_login(str(result.get("service_ticket") or ""))
        except Exception as exc:  # noqa: BLE001
            _LOGGER.warning("Quark QR login exchange failed: %s", _failure_detail(exc))
            await self._close_http()
            return self._fail(f"夸克扫码已确认，但换取登录态失败：{_failure_detail(exc)}")
        self._credentials = credentials
        self._account = str(credentials.get("user_account") or "")
        self._stage = "success"
        self._message = "夸克网盘登录成功"
        self._reset_terminal()
        return self.snapshot()

    async def _complete_login(self, service_ticket: str) -> Dict[str, str]:
        ticket = str(service_ticket or "").strip()
        if not ticket:
            raise QrLoginError("service_ticket 为空")
        http = self._ensure_http()
        status, payload, text = await http.request_json(
            "GET",
            QUARK_ACCOUNT_URL,
            params={"st": ticket, "lw": "scan"},
            headers=_quark_headers(),
        )
        if status >= 400:
            raise QrLoginError(f"夸克登录信息接口失败（{_header_text(status, text)}）")
        cookie = str(http.cookie_header(QUARK_REFERER) or "").strip()
        if not cookie:
            raise QrLoginError("夸克登录接口未下发 Cookie")
        account = _extract_quark_account(payload)
        _LOGGER.info("Quark QR cookie captured bytes=%s account=%s", len(cookie), bool(account))
        return {"cookie": cookie, "user_account": account}

    async def cancel(self) -> Dict[str, Any]:
        await self._close_http()
        self._reset_terminal()
        self._stage = "idle"
        self._message = "已取消夸克扫码登录"
        return self.snapshot()

    async def close(self) -> None:
        await self._close_http()
        self._reset_terminal()


def _quark_headers() -> Dict[str, str]:
    return {
        "User-Agent": QUARK_UA,
        "Referer": QUARK_REFERER,
        "Accept": "application/json, text/plain, */*",
        "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
    }


# ---------------------------------------------------------------------------
# 迅雷：内容 / 解析 / 会话
# ---------------------------------------------------------------------------


def build_xunlei_qr_content(verification_uri_complete: str) -> str:
    """构造迅雷扫码二维码内容：redirect_uri=urlencode(verification_uri_complete)。"""
    value = str(verification_uri_complete or "").strip()
    if not value:
        raise QrLoginError("迅雷设备码缺少 verification_uri_complete")
    return f"{XUNLEI_QR_URL}?redirect_uri={quote(value, safe='')}"


def parse_xunlei_device_code_payload(payload: Mapping[str, Any]) -> Dict[str, Any]:
    """解析 device/code 响应，返回 device_code / 二维码地址 / TTL / 轮询间隔。"""
    data = _as_dict(payload)
    device_code = str(data.get("device_code") or "").strip()
    verification = str(
        data.get("verification_uri_complete") or data.get("verification_uri") or ""
    ).strip()
    if not device_code:
        message = _safe_detail(data.get("error") or data.get("message") or "", 160)
        detail = f"：{message}" if message else ""
        raise QrLoginError(f"迅雷设备码响应缺少 device_code{detail}")
    if not verification:
        raise QrLoginError("迅雷设备码响应缺少 verification_uri_complete")
    ttl = _as_int(data.get("expires_in"), int(XUNLEI_QR_TTL_SECONDS))
    ttl = max(XUNLEI_QR_MIN_TTL_SECONDS, min(XUNLEI_QR_MAX_TTL_SECONDS, float(ttl)))
    interval = max(1.0, min(10.0, float(_as_int(data.get("interval"), 2))))
    return {
        "device_code": device_code,
        "verification_uri_complete": verification,
        "expires_in": ttl,
        "interval": interval,
    }


def parse_xunlei_token_payload(payload: Mapping[str, Any]) -> Dict[str, Any]:
    """解析 /v1/auth/token 轮询结果。

    返回 ``{"status": success|waiting|slow_down|expired|denied|failed, ...}``；
    成功时附 ``access_token`` / ``refresh_token`` / ``user_account``（仅供内部写 store）。
    """
    data = _as_dict(payload)
    nested = _as_dict(data.get("data"))
    for source in (data, nested):
        access_token = str(source.get("access_token") or "").strip()
        if access_token:
            refresh_token = str(source.get("refresh_token") or "").strip()
            return {
                "status": "success",
                "access_token": access_token,
                "refresh_token": refresh_token,
                "user_account": _extract_xunlei_account(source),
            }
    error = str(
        data.get("error") or data.get("error_code") or data.get("code") or nested.get("error") or ""
    ).strip().lower()
    description = _safe_detail(
        data.get("error_description") or data.get("message") or data.get("msg") or "", 180
    )
    detail = f"：{description}" if description else ""
    if error in {"authorization_pending", "pending"}:
        return {"status": "waiting", "message": "等待手机迅雷 App 扫码"}
    if error in {"slow_down"}:
        return {"status": "slow_down", "message": "扫码请求过于频繁，正在等待"}
    if error in {"expired_token", "expired", "timeout"}:
        return {"status": "expired", "message": f"二维码已过期，请重新获取{detail}"}
    if error in {"access_denied", "denied", "user_denied"}:
        return {"status": "denied", "message": f"手机端拒绝了登录请求{detail}"}
    if not error:
        return {"status": "failed", "message": "迅雷扫码状态异常（响应缺少 access_token）"}
    return {"status": "failed", "message": f"迅雷扫码登录失败（{_safe_detail(error, 80)}{detail}）"}


def _extract_xunlei_account(payload: Mapping[str, Any]) -> str:
    """尽力提取迅雷账号昵称（token 响应或 user/me 响应都可能携带）。"""
    data = _as_dict(payload)
    candidates: list[Any] = []
    for source in (
        data.get("data"),
        data.get("result"),
        data.get("user"),
        data.get("member"),
        data,
    ):
        source_dict = _as_dict(source)
        for key in (
            "user_name",
            "userName",
            "nickname",
            "nick_name",
            "name",
            "username",
            "sub",
            "user_id",
        ):
            candidates.append(source_dict.get(key))
    for candidate in candidates:
        text = str(candidate or "").strip()
        if text:
            return text[:80]
    return ""


class XunleiQrSession:
    """迅雷扫码会话（OAuth device code）：start → poll* → take_credentials/cancel。"""

    provider = PROVIDER_XUNLEI

    def __init__(
        self,
        *,
        http: Any = None,
        ttl_seconds: float = XUNLEI_QR_TTL_SECONDS,
        clock: Callable[[], float] = time.time,
    ):
        self._http = http
        self._default_ttl = max(
            XUNLEI_QR_MIN_TTL_SECONDS,
            min(XUNLEI_QR_MAX_TTL_SECONDS, float(ttl_seconds)),
        )
        self._clock = clock
        self._device_code = ""
        self._qr_svg = ""
        self._expires_at = 0
        self._stage = "idle"
        self._message = "未开始"
        self._account = ""
        self._credentials: Dict[str, str] = {}
        self._started = False

    @property
    def started(self) -> bool:
        return bool(self._started)

    def _now(self) -> float:
        try:
            return float(self._clock())
        except Exception:  # noqa: BLE001
            return float(time.time())

    def snapshot(self) -> Dict[str, Any]:
        return {
            "provider": self.provider,
            "stage": str(self._stage or "idle"),
            "message": str(self._message or ""),
            "qr_svg": str(self._qr_svg or ""),
            "account": str(self._account or ""),
            "expires_at": int(self._expires_at or 0),
            "poll_interval": QR_POLL_INTERVAL_SECONDS,
        }

    def take_credentials(self) -> Dict[str, str]:
        credentials = dict(self._credentials or {})
        self._credentials = {}
        return credentials

    def _ensure_http(self) -> Any:
        if self._http is None or getattr(self._http, "closed", False):
            self._http = QrHttp.create()
        return self._http

    async def _close_http(self) -> None:
        http, self._http = self._http, None
        if http is None:
            return
        try:
            await http.close()
        except Exception:  # noqa: BLE001
            pass

    def _reset_terminal(self) -> None:
        self._started = False
        self._device_code = ""
        self._qr_svg = ""
        self._expires_at = 0

    def _fail(self, message: str) -> Dict[str, Any]:
        self._stage = "failed"
        self._message = _safe_detail(message, 240)
        self._reset_terminal()
        return self.snapshot()

    async def start(self) -> Dict[str, Any]:
        if self._started:
            return self.snapshot()
        self._stage = "starting"
        self._message = "正在获取迅雷二维码"
        try:
            http = self._ensure_http()
            status, payload, text = await http.request_json(
                "POST",
                XUNLEI_DEVICE_CODE_URL,
                payload={"client_id": XUNLEI_QR_CLIENT_ID},
                headers=_xunlei_headers(),
            )
            if status >= 400:
                raise QrLoginError(f"迅雷设备码接口失败（{_header_text(status, text)}）")
            info = parse_xunlei_device_code_payload(payload)
            qr_svg = await asyncio.to_thread(
                build_qr_svg_data_uri, build_xunlei_qr_content(info["verification_uri_complete"])
            )
            self._device_code = str(info["device_code"])
            self._qr_svg = qr_svg
            self._expires_at = self._now() + float(info["expires_in"] or self._default_ttl)
            self._stage = "waiting"
            self._message = "请使用手机迅雷 App 扫码登录"
            self._started = True
            _LOGGER.info("Xunlei QR ready device_code_len=%s", len(self._device_code))
            return self.snapshot()
        except Exception as exc:  # noqa: BLE001
            _LOGGER.warning("Xunlei QR start failed: %s", _failure_detail(exc))
            await self._close_http()
            return self._fail(f"获取迅雷二维码失败：{_failure_detail(exc)}")

    async def poll(self) -> Dict[str, Any]:
        if not self._started:
            return {
                "provider": self.provider,
                "stage": "idle",
                "message": "未开始迅雷扫码登录",
                "qr_svg": "",
                "account": "",
                "expires_at": 0,
                "poll_interval": QR_POLL_INTERVAL_SECONDS,
            }
        if self._now() >= self._expires_at:
            await self._close_http()
            self._stage = "expired"
            self._message = "二维码已过期，请重新获取"
            self._reset_terminal()
            return self.snapshot()
        try:
            http = self._ensure_http()
            status, payload, text = await http.request_json(
                "POST",
                XUNLEI_TOKEN_URL,
                payload={
                    "client_id": XUNLEI_QR_CLIENT_ID,
                    "grant_type": XUNLEI_DEVICE_GRANT_TYPE,
                    "device_code": self._device_code,
                },
                headers=_xunlei_headers(),
            )
            result = parse_xunlei_token_payload(payload)
            # HTTP 4xx 只有在协议未识别出已知 error 时才当网络/接口错误；
            # authorization_pending 等 RFC 错误通常也以 400 返回，必须继续等待。
            if status >= 400 and result.get("status") not in {"waiting", "slow_down"}:
                if result.get("status") == "failed":
                    result = {
                        "status": "failed",
                        "message": f"{result.get('message') or '迅雷扫码登录失败'}"
                        f"（{_header_text(status, text)}）",
                    }
        except Exception as exc:  # noqa: BLE001
            _LOGGER.warning("Xunlei QR poll failed: %s", _failure_detail(exc))
            await self._close_http()
            return self._fail(f"迅雷扫码轮询失败：{_failure_detail(exc)}")
        status_name = str(result.get("status") or "failed")
        if status_name in {"waiting", "slow_down"}:
            self._stage = "waiting"
            self._message = str(result.get("message") or "等待手机迅雷 App 扫码")
            return self.snapshot()
        if status_name == "success":
            try:
                self._credentials = await self._complete_login(
                    str(result.get("access_token") or ""),
                    str(result.get("refresh_token") or ""),
                    str(result.get("user_account") or ""),
                )
            except Exception as exc:  # noqa: BLE001
                _LOGGER.warning("Xunlei QR login exchange failed: %s", _failure_detail(exc))
                await self._close_http()
                return self._fail(f"迅雷扫码已确认，但保存登录态失败：{_failure_detail(exc)}")
            self._account = str(self._credentials.get("user_account") or "")
            self._stage = "success"
            self._message = "迅雷网盘登录成功"
            self._reset_terminal()
            return self.snapshot()
        await self._close_http()
        message = str(result.get("message") or "迅雷扫码登录失败")
        if status_name == "expired":
            self._stage = "expired"
            self._message = _safe_detail(message, 240)
            self._reset_terminal()
            return self.snapshot()
        if status_name == "denied":
            self._stage = "denied"
            self._message = _safe_detail(message, 240)
            self._reset_terminal()
            return self.snapshot()
        return self._fail(message)

    async def _complete_login(
        self, access_token: str, refresh_token: str, user_account: str = ""
    ) -> Dict[str, str]:
        token = str(access_token or "").strip()
        if not token:
            raise QrLoginError("access_token 为空")
        if token.lower().startswith("bearer "):
            token = token[7:].strip()
        if not token:
            raise QrLoginError("access_token 为空")
        account = str(user_account or "").strip()
        if not account:
            account = await self._fetch_profile_account(token)
        _LOGGER.info(
            "Xunlei QR token captured token_len=%s refresh=%s account=%s",
            len(token),
            bool(refresh_token),
            bool(account),
        )
        return {
            "authorization": f"Bearer {token}",
            "refresh_token": str(refresh_token or "").strip(),
            "user_account": account,
        }

    async def _fetch_profile_account(self, access_token: str) -> str:
        """尽力获取昵称；失败/超时返回空串（不影响扫码登录本身）。"""
        headers = {
            "Authorization": f"Bearer {access_token}",
            "User-Agent": XUNLEI_UA,
            "Accept": "application/json, text/plain, */*",
        }
        http = self._ensure_http()

        async def _run() -> str:
            for url in XUNLEI_PROFILE_URLS:
                try:
                    status, payload, _text = await http.request_json("GET", url, headers=headers)
                except Exception:  # noqa: BLE001 - 昵称只是附加信息
                    continue
                if status >= 400:
                    continue
                account = _extract_xunlei_account(payload)
                if account:
                    return account
            return ""

        try:
            # 扫码成功后最多等 5s 拿昵称，超时就只保存 token（UI 会回退显示“迅雷账号”）。
            return await asyncio.wait_for(_run(), timeout=5.0)
        except Exception:  # noqa: BLE001
            return ""

    async def cancel(self) -> Dict[str, Any]:
        await self._close_http()
        self._reset_terminal()
        self._stage = "idle"
        self._message = "已取消迅雷扫码登录"
        return self.snapshot()

    async def close(self) -> None:
        await self._close_http()
        self._reset_terminal()


def _xunlei_headers() -> Dict[str, str]:
    return {
        "User-Agent": XUNLEI_UA,
        "Origin": "https://pan.xunlei.com",
        "Referer": XUNLEI_REFERER,
        "Accept": "application/json, text/plain, */*",
        "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
    }


__all__ = [
    "PROVIDER_QUARK",
    "PROVIDER_XUNLEI",
    "QR_POLL_INTERVAL_SECONDS",
    "QR_SVG_PREFIX",
    "QrHttp",
    "QrLoginError",
    "QuarkQrSession",
    "XunleiQrSession",
    "build_qr_svg_data_uri",
    "build_quark_qr_content",
    "build_xunlei_qr_content",
    "parse_quark_token_payload",
    "parse_quark_ticket_payload",
    "parse_xunlei_device_code_payload",
    "parse_xunlei_token_payload",
]
