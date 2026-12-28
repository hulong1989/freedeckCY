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
1. ``POST xluser-ssl.xunlei.com/v1/auth/device/code``（账号中心 client
   ``XW5SkOhLDjnOZP7J``）拿到 ``device_code`` / ``verification_uri_complete``；
2. 若上游返回 ``verification_url_qrcode`` 则直接作为二维码内容；否则使用官方
   SDK 的 v3 包装 ``.../xluser.core.login/v3/qrlogin?redirect_uri=<urlencode(vc)>``。
   真机扫码验证表明迅雷 App 识别 v3 包装；裸 ``verification_uri_complete`` 会
   打开到 ``/__/auth/device/`` 的 404 死页（NAS client 的验证页现网未部署）。
3. 轮询 ``POST /v1/auth/token``：``authorization_pending`` / ``slow_down`` 等待，
   ``access_token`` 成功，``expired_token`` 过期，``access_denied`` 拒绝；
4. 保存 ``Authorization: Bearer <access_token>`` 与 refresh_token；刷新必须使用
   与发码相同的 client（``XUNLEI_AUTH_CLIENT_ID``）。

安全约束
--------
- 二维码用 vendored 纯 Python ``qrcode`` 同时生成 SVG + PNG data URI（``qr_svg`` /
  ``qr_data_url``，PNG 作为 WebView 不显示 SVG 时的兜底），不依赖 Pillow；
- ``start()`` / ``poll()`` / ``cancel()`` 的返回值（会进 QAM RPC）**只含**
  ``provider/stage/message/qr_svg/qr_data_url/account/expires_at`` 等公开字段，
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
import os
import re
import struct
import time
import uuid
import zlib
from typing import Any, Callable, Dict, Iterable, Mapping, Optional, Tuple
from urllib.parse import quote

import aiohttp
from yarl import URL

from xunlei_client import (
    XUNLEI_AUTH_CLIENT_ID,
    XUNLEI_NAS_CLIENT_ID,
    XUNLEI_UA,
    xunlei_authorization_user_id,
)
from tianyi_client import build_tls_context

_LOGGER = logging.getLogger("freedeckcy")

QR_SVG_PREFIX = "data:image/svg+xml;base64,"
QR_PNG_PREFIX = "data:image/png;base64,"
# PNG 兜底与 SVG 使用同一二维码矩阵参数（内容/纠错级别/留白一致）。
QR_PNG_BOX_SIZE = 10
QR_PNG_BORDER = 2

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
# 换票后补齐业务 Cookie 的固定步骤（对齐 openlist-quark-scan / xiaoya-alist 实测流程）。
# 关键点：`__puus` 往往由 drive-pc 的 auth/pc/flush（或 config）下发，只取
# pan.quark.cn 的 account/info Cookie 会缺字段，表现为「登录成功但下载 401」。
QUARK_UOP_HOME_URL = "https://uop.quark.cn/"
QUARK_HOME_URL = "https://pan.quark.cn/"
QUARK_LOGIN_METHOD_URL = "https://pan.quark.cn/account/user_login_method_info"
QUARK_DRIVE_HOST = "https://drive-pc.quark.cn"
QUARK_DRIVE_FLUSH_URL = f"{QUARK_DRIVE_HOST}/1/clouddrive/auth/pc/flush"
QUARK_DRIVE_CONFIG_URL = f"{QUARK_DRIVE_HOST}/1/clouddrive/config"
QUARK_DRIVE_FILE_SORT_URL = f"{QUARK_DRIVE_HOST}/1/clouddrive/file/sort"
# 扫码换票整体预算（含多次请求）；QAM 前端 poll 超时为 30s。
QUARK_QR_EXCHANGE_BUDGET_SECONDS = 18.0
# 能力校验默认关闭：openlist-quark-scan 口径是 account/info + flush 后拿到
# 非空 __puus 即成功。只有显式设该 env 才做 config/file_sort 诊断，失败仅 warning。
QUARK_QR_CAPABILITY_CHECK_ENV = "FREEDECK_QUARK_QR_CAPABILITY_CHECK"
_QUARK_QR_CAPABILITY_DIAGNOSTIC_TIMEOUT_SECONDS = 2.0
# 拼最终 Cookie 时的域顺序：宽域在前，drive-pc 最后（同名 cookie 以 drive-pc 为准）。
QUARK_COOKIE_URLS: Tuple[str, ...] = (
    "https://quark.cn/",
    "https://pan.quark.cn/",
    "https://uop.quark.cn/",
    "https://drive-pc.quark.cn/",
)
QUARK_QR_TTL_SECONDS = 180.0
QUARK_STATUS_SUCCESS = 2000000
QUARK_STATUS_WAITING = 50004001
QUARK_STATUS_EXPIRED = 50004002
# 50004003 = 已扫码、等待手机端确认（不是失败）；UI 只在 stage=waiting 时继续轮询，
# 因此这里仍按 waiting 返回，只更新提示文案。50004004 = 手机端取消。
QUARK_STATUS_SCANNED = 50004003
QUARK_STATUS_CANCELLED = 50004004
QUARK_STATUS_FAILED = frozenset({QUARK_STATUS_EXPIRED, QUARK_STATUS_CANCELLED})

# ---------------------------------------------------------------------------
# 迅雷协议常量
# ---------------------------------------------------------------------------

XUNLEI_DEVICE_CODE_URL = "https://xluser-ssl.xunlei.com/v1/auth/device/code"
XUNLEI_TOKEN_URL = "https://xluser-ssl.xunlei.com/v1/auth/token"
XUNLEI_QR_URL = "https://xluser-ssl.xunlei.com/xluser.core.login/v3/qrlogin"
# 默认仍用账号中心 client（XW5…）：它的 i.xunlei.com 活页 + v3 包装二维码经真机
# 扫码验证可用；NAS client（X9ib…）的 verification URL 是 404 死页，仅保留常量。
XUNLEI_QR_CLIENT_ID = XUNLEI_AUTH_CLIENT_ID
XUNLEI_QR_NAS_CLIENT_ID = XUNLEI_NAS_CLIENT_ID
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
# 扫码轮询遇到网络抖动/5xx 时保留二维码；连续失败超过该次数才终止会话。
QR_MAX_TRANSIENT_POLL_FAILURES = 5
# 网络抖动类 HTTP 状态（连同 >=500）应保留二维码继续轮询。
_TRANSIENT_POLL_HTTP_STATUSES = frozenset({408, 425, 429})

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


def _png_chunk(tag: bytes, data: bytes) -> bytes:
    """拼一个 PNG chunk：长度 + type + data + CRC32(type+data)。"""
    return (
        struct.pack(">I", len(data))
        + tag
        + data
        + struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF)
    )


def build_qr_png_data_uri(content: str) -> str:
    """把任意字符串编码成 ``data:image/png;base64,...`` 二维码（纯 Python）。

    只依赖 vendored qrcode 的矩阵 + 标准库 zlib/struct，不依赖 Pillow；用于
    data:image/svg+xml 在某些 WebView/QAM 环境不显示时的兜底。像素为 8-bit 灰度
    PNG（0=黑、255=白），box_size/border 与 SVG 一致，二维码内容完全相同。
    """
    text = str(content or "").strip()
    if not text:
        raise QrLoginError("二维码内容为空")
    try:
        import qrcode
    except Exception as exc:  # pragma: no cover - vendored 包缺失时给出明确提示
        raise QrLoginError(f"二维码组件不可用：{_failure_detail(exc, 120)}") from exc
    try:
        qr = qrcode.QRCode(
            version=None,
            error_correction=qrcode.constants.ERROR_CORRECT_M,
            box_size=QR_PNG_BOX_SIZE,
            border=QR_PNG_BORDER,
        )
        qr.add_data(text)
        qr.make(fit=True)
        matrix = qr.get_matrix()
        if not matrix or not matrix[0]:
            raise QrLoginError("二维码生成失败（矩阵为空）")
        dark = b"\x00" * QR_PNG_BOX_SIZE
        light = b"\xff" * QR_PNG_BOX_SIZE
        scanlines: list[bytes] = []
        for module_row in matrix:
            row = b"".join(dark if module else light for module in module_row)
            # 每行像素前加 filter type 0；再按 box_size 垂直重复。
            scanline = b"\x00" + row
            scanlines.extend([scanline] * QR_PNG_BOX_SIZE)
        width = len(matrix[0]) * QR_PNG_BOX_SIZE
        height = len(matrix) * QR_PNG_BOX_SIZE
        ihdr = struct.pack(">IIBBBBB", width, height, 8, 0, 0, 0, 0)
        raw_png = (
            b"\x89PNG\r\n\x1a\n"
            + _png_chunk(b"IHDR", ihdr)
            + _png_chunk(b"IDAT", zlib.compress(b"".join(scanlines), 9))
            + _png_chunk(b"IEND", b"")
        )
    except QrLoginError:
        raise
    except Exception as exc:
        raise QrLoginError(f"二维码 PNG 生成失败：{_failure_detail(exc, 120)}") from exc
    return QR_PNG_PREFIX + base64.b64encode(raw_png).decode("ascii")


def _build_qr_images(content: str) -> Tuple[str, str]:
    """生成 PNG（主）与 SVG（可选）；PNG 不依赖 xml.etree，不能因 SVG 失败而阻断。

    SteamOS/Decky 的精简 Python 可能没有 ``xml.etree``；``qrcode.image.svg`` 一导入
    就会 ModuleNotFoundError。PNG 只依赖 qrcode 矩阵 + zlib/struct，必须优先保证；
    SVG 仅作为兼容旧前端/旧 helper 的附加字段，失败时静默忽略。
    """
    svg = ""
    png = ""
    png_error = ""
    try:
        png = build_qr_png_data_uri(content)
    except Exception as exc:  # noqa: BLE001 - 只有 PNG 也失败时才尝试 SVG
        png_error = _failure_detail(exc, 100)
    try:
        svg = build_qr_svg_data_uri(content)
    except Exception:  # noqa: BLE001 - XML 缺失/旧环境：PNG 可用就不影响登录
        svg = ""
    if not svg and not png:
        raise QrLoginError(f"二维码生成失败：{png_error or '二维码组件不可用'}")
    if png_error and svg:
        _LOGGER.warning("QR PNG generation failed, using SVG: %s", png_error)
    return svg, png


def _quark_qr_capability_diagnostic_enabled() -> bool:
    """是否启用可选的能力诊断（默认关闭，仅 env 显式开启）。"""
    return str(os.environ.get(QUARK_QR_CAPABILITY_CHECK_ENV, "")).strip().lower() in {
        "1",
        "true",
        "yes",
        "on",
    }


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
                    # aiohttp 的 CookieJar 迭代产出 http.cookies.Morsel：域在
                    # ``cookie["domain"]`` 里，``getattr(cookie, "domain")`` 永远是空串。
                    # 之前这里因此会把无关域的 Cookie 也拼进来。
                    domain = _morsel_domain(cookie)
                    key = str(getattr(cookie, "key", "") or "")
                    value = str(getattr(cookie, "value", "") or "")
                    if key and value and _cookie_domain_matches(url, domain):
                        pairs.append((key, value))
            except Exception:  # noqa: BLE001
                pairs = []
        return "; ".join(f"{key}={value}" for key, value in pairs if key and value)

    def cookie_header_for_hosts(self, urls: Iterable[str]) -> str:
        """按给定 URL 顺序合并所有 cookie（后出现的同名 cookie 覆盖先出现的）。

        夸克扫码换票后的登录态分散在 ``.quark.cn`` / ``pan.quark.cn`` /
        ``drive-pc.quark.cn`` / ``uop.quark.cn`` 多个域；只按单个 URL 过滤会丢掉
        ``__puus`` 等关键字段。这里把各域 cookie 合并成可写入 store 的单个字符串。
        """
        session = self._session
        jar = getattr(session, "cookie_jar", None)
        if jar is None:
            return ""
        url_list = [str(url or "").strip() for url in urls if str(url or "").strip()]
        if not url_list:
            return ""
        merged: Dict[str, str] = {}
        try:
            for url in url_list:
                filtered = jar.filter_cookies(URL(url))
                for key, value in filtered.items():
                    name = str(key or "").strip()
                    text = str(getattr(value, "value", "") or "").strip()
                    if name and text:
                        merged[name] = text
        except Exception:  # noqa: BLE001 - CookieJar 结构变化时退化为逐条扫描
            merged = {}
        if not merged:
            try:
                hosts = [str(URL(url).host or "") for url in url_list]
                for cookie in jar:
                    key = str(getattr(cookie, "key", "") or "").strip()
                    value = str(getattr(cookie, "value", "") or "").strip()
                    if not key or not value:
                        continue
                    domain = _morsel_domain(cookie)
                    if any(_domain_allows_host(domain, host) for host in hosts):
                        merged[key] = value
            except Exception:  # noqa: BLE001
                merged = {}
        return "; ".join(f"{key}={value}" for key, value in merged.items() if key and value)

    def quark_cookie_header(self) -> str:
        """合并夸克全链路（pan / uop / drive-pc / .quark.cn）Cookie。"""
        return self.cookie_header_for_hosts(QUARK_COOKIE_URLS)


def _morsel_domain(cookie: Any) -> str:
    """读取 aiohttp CookieJar 里 Morsel 的 domain。"""
    try:
        getter = getattr(cookie, "get", None)
        if callable(getter):
            return str(getter("domain", "") or "").strip().lstrip(".").lower()
    except Exception:  # noqa: BLE001
        pass
    return str(getattr(cookie, "domain", "") or "").strip().lstrip(".").lower()


def _domain_allows_host(domain: str, host: str) -> bool:
    """cookie 域是否匹配请求 host（含子域）。"""
    d = str(domain or "").strip().lstrip(".").lower()
    h = str(host or "").strip().lower()
    if not h:
        return False
    if not d:
        return True
    return h == d or h.endswith("." + d)


def _cookie_domain_matches(url: str, domain: str) -> bool:
    try:
        host = str(URL(str(url)).host or "")
    except Exception:  # noqa: BLE001
        host = ""
    return _domain_allows_host(domain, host)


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
    50004001 = 未扫码；50004003 = 已扫码待确认（仍按 waiting 返回，UI 只有
    stage=waiting 才会继续轮询）；50004002 = 过期；50004004 = 手机端取消。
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
    if status == QUARK_STATUS_SCANNED:
        remote = _safe_detail(data.get("message") or data.get("msg") or "", 160)
        lowered = remote.lower()
        # 状态码语义在公开实现里有分歧（已扫码待确认 vs 登录失败）；若上游文案
        # 明确写了失败/取消，就按失败处理，避免白等到二维码过期。
        if any(token in lowered for token in ("fail", "error", "denied", "canceled", "cancelled")):
            detail = f"：{remote}" if remote else ""
            return {
                "status": "failed",
                "message": f"夸克扫码登录失败（status={status}{detail}）",
            }
        if any(token in remote for token in ("失败", "取消", "拒绝")):
            return {
                "status": "failed",
                "message": f"夸克扫码登录失败（status={status}：{remote}）",
            }
        return {
            "status": "waiting",
            "message": "已扫码，请在手机夸克 App 中确认登录",
            "scanned": True,
        }
    if status in QUARK_STATUS_FAILED:
        return {"status": "failed", "message": _quark_ticket_failure_message(status)}
    message = _safe_detail(data.get("message") or data.get("msg") or "", 160)
    detail = f"：{message}" if message else ""
    return {"status": "failed", "message": f"夸克扫码状态异常（status={status}{detail}）"}


def _quark_ticket_failure_message(status: int) -> str:
    if status == QUARK_STATUS_EXPIRED:
        return "二维码已失效，请重新获取"
    if status == QUARK_STATUS_CANCELLED:
        return "手机端已取消登录，请重新扫码"
    return "夸克扫码登录失败，请重新扫码"


_QUARK_AUTH_FAILURE_CODE_RE = re.compile(r"(?i)^auth[_-]?error\b|invalid.*ticket")


def _quark_success_flag(value: Any) -> Optional[bool]:
    """解析 ``success`` 字段：True/1/"true" 为真，False/0/"false" 为假。"""
    if value is None:
        return None
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return value != 0
    text = str(value).strip().lower()
    if text in {"true", "1", "ok", "success"}:
        return True
    if text in {"false", "0", "fail", "failed", "failure", "error"}:
        return False
    return None


def _quark_status_flag(value: Any) -> Optional[bool]:
    """解析等价成功标记 ``status``：0/200/2000000/ok/success 为真。"""
    if value is None:
        return None
    if isinstance(value, bool):
        return value
    numeric = _as_int(value, -1)
    if numeric != -1:
        return numeric in (0, 200, 2000000)
    return str(value).strip().lower() in {"ok", "success"}


def _quark_code_flag(value: Any) -> Optional[bool]:
    """解析等价成功标记 ``code``：0/200/2000000/OK/success 为真，其余为假。"""
    if value is None:
        return None
    text = str(value).strip().lower()
    if not text:
        return None
    if text in {"ok", "success", "0", "200", "2000000"}:
        return True
    numeric = _as_int(value, -1)
    if numeric != -1:
        return numeric in (0, 200, 2000000)
    return False


def _quark_account_failure(payload: Mapping[str, Any], raw_text: str = "") -> str:
    """判断 account/info 是否明确失败（返回空串仅表示“明确成功”）。

    现网无效 service_ticket 返回 HTTP 200：``{"success": false, "data": null,
    "code": "AUTH_ERROR:50051", "msg": "Invalid service ticket"}`` 且会下发一个
    无关的 ``ctoken``；空 body / ``{}`` / HTML（解析成 ``{}``）/缺成功标记同样不能
    算成功。成功证据必须来自非空 JSON 的 ``success is True`` 或等价
    ``status``/``code`` ok；仅靠 ``__puus`` 存在会导致 fail-open。
    """
    raw = str(raw_text or "").strip().lstrip("\ufeff")
    if raw and not raw.startswith("{"):
        return "夸克登录信息响应为空或不是 JSON（无法确认登录成功），请重试"
    data = _as_dict(payload)
    if not data:
        return "夸克登录信息响应为空或不是 JSON（无法确认登录成功），请重试"
    success_flag = _quark_success_flag(data.get("success"))
    code_raw = data.get("code")
    if code_raw is None or str(code_raw).strip() == "":
        code_raw = data.get("error_code")
    code_text = str(code_raw or "").strip()
    status_flag = _quark_status_flag(data.get("status"))
    code_flag = _quark_code_flag(code_raw)
    message = _safe_detail(
        data.get("msg") or data.get("message") or data.get("error_description") or "", 160
    )
    failed = success_flag is False or status_flag is False or code_flag is False
    if code_text and _QUARK_AUTH_FAILURE_CODE_RE.search(code_text):
        failed = True
    if failed:
        detail = f"：{message}" if message else ""
        code_part = f"code={_safe_detail(code_text, 80)}" if code_text else "account/info"
        return f"夸克登录票据无效或已过期（{code_part}{detail}）"
    if success_flag is True or status_flag is True or code_flag is True:
        return ""
    return "夸克登录信息响应缺少成功标记（success/status/code 均未明确成功），请重试"


def _has_quark_puus(cookie: str) -> bool:
    return bool(re.search(r"(?i)(?:^|;\s*)__puus\s*=\s*[^;\s]+", str(cookie or "")))


def _has_quark_auth_cookie(cookie: str) -> bool:
    return bool(re.search(r"(?i)(?:^|;\s*)__pu(?:u)?s\s*=\s*[^;\s]+", str(cookie or "")))


def _quark_drive_envelope_ok(payload: Mapping[str, Any]) -> bool:
    """drive-pc 业务接口响应是否成功（兼容 status/code/success 三种信封）。"""
    data = _as_dict(payload)
    if not data:
        return False
    if data.get("success") is False:
        return False
    status = data.get("status")
    if status is not None:
        status_text = str(status).strip().lower()
        if status_text not in {"ok", "success"} and _as_int(status, -1) not in (0, 200):
            return False
    code = data.get("code")
    if code is not None and str(code).strip().lower() not in {"", "0", "200", "ok"}:
        return False
    return bool(_as_dict(data.get("data"))) or data.get("success") is True or status is not None


def _quark_config_ok(payload: Mapping[str, Any]) -> bool:
    """drive-pc /config 响应是否成功（保留旧名，供既有调用/测试）。"""
    return _quark_drive_envelope_ok(payload)


def _extract_quark_account(payload: Mapping[str, Any]) -> str:
    """从 /account/info 响应里尽力提取昵称（兼容常见字段名/层级）。"""
    data = _as_dict(payload)
    candidates: list[Any] = []
    for source in (data.get("data"), data.get("result"), data):
        source_dict = _as_dict(source)
        for key in (
            "nickname",
            "nick_name",
            "user_name",
            "userName",
            "name",
            "account",
            "user_id",
            "uid",
        ):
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
        self._qr_data_url = ""
        self._expires_at = 0
        self._stage = "idle"
        self._message = "未开始"
        self._account = ""
        self._credentials: Dict[str, str] = {}
        self._started = False
        self._transient_failures = 0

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
            "qr_data_url": str(self._qr_data_url or ""),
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
        self._qr_data_url = ""
        self._expires_at = 0
        self._request_id = uuid.uuid4().hex
        self._transient_failures = 0

    def _note_transient_failure(self, message: str) -> Optional[Dict[str, Any]]:
        """网络抖动/5xx 时保留二维码；连续失败达到上限才交给 _fail 终止。"""
        self._transient_failures += 1
        if self._transient_failures >= QR_MAX_TRANSIENT_POLL_FAILURES:
            return None
        self._stage = "waiting"
        self._message = _safe_detail(message, 200)
        return self.snapshot()

    def _fail(self, message: str) -> Dict[str, Any]:
        self._stage = "failed"
        self._message = _safe_detail(message, 240)
        self._reset_terminal()
        return self.snapshot()

    async def start(self) -> Dict[str, Any]:
        if self._started:
            return self.snapshot()
        self._credentials = {}
        self._account = ""
        self._transient_failures = 0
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
            qr_svg, qr_data_url = await asyncio.to_thread(
                _build_qr_images, build_quark_qr_content(token)
            )
            self._token = token
            self._qr_svg = qr_svg
            self._qr_data_url = qr_data_url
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
                "qr_data_url": "",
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
        transient = False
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
            if status >= 500 or status in _TRANSIENT_POLL_HTTP_STATUSES:
                transient = True
                raise QrLoginError(f"夸克扫码状态接口暂时不可用（{_header_text(status, text)}）")
            if not payload or payload.get("status") in (None, ""):
                # 网关/WAF 偶发 200 HTML、空 JSON 或缺少 status：不能判二维码失效，
                # 交给 _note_transient_failure 保留二维码重试（连续 5 次才终止）。
                transient = True
                raise QrLoginError("夸克扫码状态接口返回异常响应（非 JSON 或缺少 status）")
            if status >= 400:
                raise QrLoginError(f"夸克扫码状态接口失败（{_header_text(status, text)}）")
            result = parse_quark_ticket_payload(payload)
        except Exception as exc:  # noqa: BLE001
            _LOGGER.warning("Quark QR poll failed: %s", _failure_detail(exc))
            if transient or isinstance(exc, (aiohttp.ClientError, asyncio.TimeoutError, OSError)):
                snapshot = self._note_transient_failure("扫码状态暂时不可用，正在重试…")
                if snapshot is not None:
                    return snapshot
            await self._close_http()
            return self._fail(f"夸克扫码轮询失败：{_failure_detail(exc)}")
        if result.get("status") == "waiting":
            self._transient_failures = 0
            self._stage = "waiting"
            self._message = str(result.get("message") or "等待手机夸克 App 扫码")
            return self.snapshot()
        if result.get("status") != "success":
            await self._close_http()
            return self._fail(str(result.get("message") or "夸克扫码登录失败"))
        self._transient_failures = 0
        try:
            credentials = await self._complete_login(str(result.get("service_ticket") or ""))
        except Exception as exc:  # noqa: BLE001
            _LOGGER.warning("Quark QR login exchange failed: %s", _failure_detail(exc))
            await self._close_http()
            return self._fail(f"夸克扫码已确认，但换取登录态失败：{_failure_detail(exc)}")
        if not str(credentials.get("cookie") or "").strip():
            await self._close_http()
            return self._fail("夸克扫码已确认，但未取得有效登录 Cookie，请重新扫码")
        self._credentials = credentials
        self._account = str(credentials.get("user_account") or "")
        self._stage = "success"
        self._message = "夸克网盘登录成功"
        self._reset_terminal()
        return self.snapshot()

    async def _login_get(
        self,
        http: Any,
        url: str,
        *,
        params: Optional[Mapping[str, Any]] = None,
        label: str = "",
    ) -> Tuple[int, Dict[str, Any], str]:
        """换票流程里的非关键 GET：失败只记日志，不中断主流程。"""
        try:
            status, payload, text = await http.request_json(
                "GET", url, params=params, headers=_quark_headers()
            )
        except Exception as exc:  # noqa: BLE001
            _LOGGER.info("Quark QR step %s failed: %s", label or "get", _failure_detail(exc, 120))
            return 0, {}, ""
        if status >= 400:
            _LOGGER.info("Quark QR step %s HTTP %s", label or "get", status)
        return status, payload, text

    async def _verify_quark_capability(self, http: Any) -> None:
        """可选诊断：用 drive-pc 业务接口验证 Cookie 真能过鉴权（不阻塞登录）。

        先 ``/config``（xiaoya-alist 口径）；失败再退回最小 ``/file/sort`` 列表
        （dvplayer PR#31 口径，能列根目录就说明 Cookie 有效）。仅在
        ``FREEDECK_QUARK_QR_CAPABILITY_CHECK=1`` 时作为诊断运行；失败只 warning，
        不改变登录成功结论（用户实测 config 校验会误杀正常扫码）。
        """
        checks = (
            (
                "config",
                QUARK_DRIVE_CONFIG_URL,
                {"pr": "ucpro", "fr": "pc", "uc_param_str": ""},
            ),
            (
                "file_sort",
                QUARK_DRIVE_FILE_SORT_URL,
                {
                    "pr": "ucpro",
                    "fr": "pc",
                    "uc_param_str": "",
                    "pdir_fid": "0",
                    "_page": 1,
                    "_size": 1,
                    "_fetch_total": 1,
                },
            ),
        )
        failures: list[str] = []
        for label, url, params in checks:
            try:
                status, payload, text = await http.request_json(
                    "GET", url, params=params, headers=_quark_headers()
                )
            except Exception as exc:  # noqa: BLE001
                failures.append(f"{label}: {_failure_detail(exc, 120)}")
                continue
            if status >= 400:
                failures.append(f"{label}: {_header_text(status, text)}")
                continue
            if _quark_drive_envelope_ok(payload):
                return
            failures.append(f"{label}: 响应非成功信封")
        detail = "；".join(failures[-2:])
        raise QrLoginError(f"夸克登录 Cookie 校验未通过（drive-pc 能力校验：{detail}）")

    async def _complete_login(self, service_ticket: str) -> Dict[str, str]:
        ticket = str(service_ticket or "").strip()
        if not ticket:
            raise QrLoginError("service_ticket 为空")
        budget = max(0.01, float(QUARK_QR_EXCHANGE_BUDGET_SECONDS))
        try:
            credentials = await asyncio.wait_for(
                self._exchange_login(ticket), timeout=budget
            )
        except asyncio.TimeoutError as exc:
            _LOGGER.warning("Quark QR login exchange timed out after %.1fs", budget)
            raise QrLoginError(f"夸克换票超时（超过 {budget:g} 秒），请重试") from exc
        if _quark_qr_capability_diagnostic_enabled():
            # 诊断默认关闭；开启时也只在预算外用短超时跑，失败/超时仅 warning。
            try:
                await asyncio.wait_for(
                    self._verify_quark_capability(self._ensure_http()),
                    timeout=_QUARK_QR_CAPABILITY_DIAGNOSTIC_TIMEOUT_SECONDS,
                )
            except Exception as exc:  # noqa: BLE001 - 诊断不得阻塞登录
                _LOGGER.warning(
                    "Quark QR capability diagnostic failed (ignored): %s",
                    _failure_detail(exc, 200),
                )
            else:
                try:
                    updated = str(self._ensure_http().quark_cookie_header() or "").strip()
                except Exception as exc:  # noqa: BLE001
                    _LOGGER.warning(
                        "Quark QR capability diagnostic cookie merge failed (ignored): %s",
                        _failure_detail(exc, 160),
                    )
                    updated = ""
                if _has_quark_puus(updated):
                    credentials["cookie"] = updated
        return credentials

    async def _exchange_login(self, ticket: str) -> Dict[str, str]:
        http = self._ensure_http()

        # 1) 换票前先访问账号站首页，保持与扫码同一会话的 Cookie 连续
        #    （对齐 openlist-quark-scan 实测流程：uop/ → pan/ → account/info）。
        for url, params, label in (
            (QUARK_UOP_HOME_URL, None, "uop_home"),
            (QUARK_HOME_URL, None, "pan_home"),
        ):
            await self._login_get(http, url, params=params, label=label)

        # 2) 用一次性 service_ticket 换登录 Cookie；现网失败也是 HTTP 200 +
        #    success=false，必须显式判断，不能只看 Cookie 非空。
        status, payload, text = await http.request_json(
            "GET",
            QUARK_ACCOUNT_URL,
            params={"st": ticket, "lw": "scan"},
            headers=_quark_headers(),
        )
        if status >= 400:
            raise QrLoginError(f"夸克登录信息接口失败（{_header_text(status, text)}）")
        failure = _quark_account_failure(payload, text)
        if failure:
            raise QrLoginError(failure)
        account = _extract_quark_account(payload)
        if not account:
            _LOGGER.info("Quark QR account/info succeeded without a display name; continuing")

        # 3) 补齐业务 Cookie：只调 account/info 往往拿不到 __puus。对齐
        #    openlist-quark-scan：user_login_method_info + drive-pc /auth/pc/flush
        #    后拿到非空 __puus 即成功；config/file_sort 不再阻塞登录。
        await self._login_get(
            http,
            QUARK_LOGIN_METHOD_URL,
            params={"fr": "pc", "platform": "pc"},
            label="login_method",
        )
        flush_params = {"pr": "ucpro", "fr": "pc", "uc_param_str": ""}
        await self._login_get(
            http,
            QUARK_DRIVE_FLUSH_URL,
            params=flush_params,
            label="drive_flush",
        )
        cookie = str(http.quark_cookie_header() or "").strip()
        if not _has_quark_puus(cookie):
            # flush 偶尔来不及下发 __puus：只重试一次 flush，不反复请求。
            _LOGGER.info("Quark QR flush did not yield __puus; retrying flush once")
            await self._login_get(
                http,
                QUARK_DRIVE_FLUSH_URL,
                params=flush_params,
                label="drive_flush_retry",
            )
            cookie = str(http.quark_cookie_header() or "").strip()
        if not _has_quark_auth_cookie(cookie):
            raise QrLoginError("夸克登录未返回登录 Cookie（缺少 __pus/__puus），请重试")
        if not _has_quark_puus(cookie):
            raise QrLoginError("夸克登录未获取到 __puus（Cookie 不完整），请重新扫码")
        _LOGGER.info(
            "Quark QR cookie captured bytes=%s puus=%s account=%s",
            len(cookie),
            _has_quark_puus(cookie),
            bool(account),
        )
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
    """构造迅雷扫码二维码内容：官方 SDK 的 v3 包装。

    真机扫码验证：迅雷 App 识别 ``.../xluser.core.login/v3/qrlogin?redirect_uri=``
    包装；直接把 ``verification_uri_complete`` 编成二维码，App/浏览器会打开到
    ``/__/auth/device/`` 的 404 死页（NAS client 的审批页现网未部署）。
    """
    value = str(verification_uri_complete or "").strip()
    if not value:
        raise QrLoginError("迅雷设备码缺少 verification_uri_complete")
    if not (value.startswith("https://") or value.startswith("http://")):
        raise QrLoginError("迅雷设备码 verification URI 无效")
    return f"{XUNLEI_QR_URL}?redirect_uri={quote(value, safe='')}"


def build_xunlei_qr_content_for(info: Mapping[str, Any]) -> str:
    """按设备码响应选择二维码内容：上游显式 ``verification_url_qrcode`` 优先。

    最新协议可能直接给出可扫码 URL（``verification_url_qrcode``），此时原样编码；
    否则仍用 ``verification_uri_complete`` 做 v3 包装（真机验证可用）。
    """
    data = _as_dict(info)
    qrcode_url = str(data.get("verification_url_qrcode") or "").strip()
    if qrcode_url:
        if not (qrcode_url.startswith("https://") or qrcode_url.startswith("http://")):
            raise QrLoginError("迅雷 verification_url_qrcode 无效")
        return qrcode_url
    complete = str(data.get("verification_uri_complete") or "").strip()
    if not complete:
        complete = str(data.get("verification_url") or "").strip()
    return build_xunlei_qr_content(complete)


def parse_xunlei_device_code_payload(payload: Mapping[str, Any]) -> Dict[str, Any]:
    """解析 device/code 响应，返回 device_code / 二维码地址 / TTL / 轮询间隔。

    兼容三种地址字段：``verification_url_qrcode``（最新协议，优先当二维码内容）、
    ``verification_uri_complete``（含 user_code 的完整审批地址）、``verification_url``。
    """
    data = _as_dict(payload)
    device_code = str(data.get("device_code") or "").strip()
    verification_url = str(data.get("verification_url") or "").strip()
    verification_url_qrcode = str(data.get("verification_url_qrcode") or "").strip()
    verification = str(
        data.get("verification_uri_complete")
        or data.get("verification_uri")
        or verification_url
        or verification_url_qrcode
        or ""
    ).strip()
    if not device_code:
        message = _safe_detail(data.get("error") or data.get("message") or "", 160)
        detail = f"：{message}" if message else ""
        raise QrLoginError(f"迅雷设备码响应缺少 device_code{detail}")
    if not verification and not verification_url_qrcode:
        raise QrLoginError("迅雷设备码响应缺少 verification_uri_complete / verification_url_qrcode")
    ttl = _as_int(data.get("expires_in"), int(XUNLEI_QR_TTL_SECONDS))
    ttl = max(XUNLEI_QR_MIN_TTL_SECONDS, min(XUNLEI_QR_MAX_TTL_SECONDS, float(ttl)))
    interval = max(1.0, min(10.0, float(_as_int(data.get("interval"), 2))))
    return {
        "device_code": device_code,
        "verification_uri_complete": verification,
        "verification_url": verification_url,
        "verification_url_qrcode": verification_url_qrcode,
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
            expires_raw = source.get("expires_in")
            if expires_raw is None:
                expires_raw = data.get("expires_in")
            return {
                "status": "success",
                "access_token": access_token,
                "refresh_token": refresh_token,
                "expires_in": max(0, _as_int(expires_raw, 0)),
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
        self._qr_data_url = ""
        self._expires_at = 0
        self._stage = "idle"
        self._message = "未开始"
        self._account = ""
        self._credentials: Dict[str, str] = {}
        self._started = False
        self._transient_failures = 0
        self._slow_until = 0.0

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
            "qr_data_url": str(self._qr_data_url or ""),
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
        self._qr_data_url = ""
        self._expires_at = 0
        self._transient_failures = 0
        self._slow_until = 0.0

    def _note_transient_failure(self, message: str) -> Optional[Dict[str, Any]]:
        self._transient_failures += 1
        if self._transient_failures >= QR_MAX_TRANSIENT_POLL_FAILURES:
            return None
        self._stage = "waiting"
        self._message = _safe_detail(message, 200)
        return self.snapshot()

    def _fail(self, message: str) -> Dict[str, Any]:
        self._stage = "failed"
        self._message = _safe_detail(message, 240)
        self._reset_terminal()
        return self.snapshot()

    async def start(self) -> Dict[str, Any]:
        if self._started:
            return self.snapshot()
        self._credentials = {}
        self._account = ""
        self._transient_failures = 0
        self._slow_until = 0.0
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
            qr_svg, qr_data_url = await asyncio.to_thread(
                _build_qr_images, build_xunlei_qr_content_for(info)
            )
            self._device_code = str(info["device_code"])
            self._qr_svg = qr_svg
            self._qr_data_url = qr_data_url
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
                "qr_data_url": "",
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
        # RFC 8628：收到 slow_down 后至少等 5 秒再轮询，避免继续打爆上游。
        if self._now() < self._slow_until:
            self._stage = "waiting"
            return self.snapshot()
        transient = False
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
            if status >= 500 or status in _TRANSIENT_POLL_HTTP_STATUSES:
                transient = True
                raise QrLoginError(f"迅雷扫码状态接口暂时不可用（{_header_text(status, text)}）")
            nested = _as_dict(payload.get("data"))
            recognized = any(
                key in payload or key in nested
                for key in ("access_token", "error", "error_code", "code")
            )
            if not payload or not recognized:
                # token 端点的协议错误必为 JSON；空/HTML/无协议字段的响应来自
                # 网关/WAF，不能据此判二维码失败，保留二维码继续重试（连续 5 次才终止）。
                transient = True
                raise QrLoginError("迅雷扫码状态接口返回异常响应（非 JSON 或缺少协议字段）")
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
            if transient or isinstance(exc, (aiohttp.ClientError, asyncio.TimeoutError, OSError)):
                snapshot = self._note_transient_failure("扫码状态暂时不可用，正在重试…")
                if snapshot is not None:
                    return snapshot
            await self._close_http()
            return self._fail(f"迅雷扫码轮询失败：{_failure_detail(exc)}")
        status_name = str(result.get("status") or "failed")
        if status_name in {"waiting", "slow_down"}:
            self._transient_failures = 0
            if status_name == "slow_down":
                self._slow_until = self._now() + 5.0
            self._stage = "waiting"
            self._message = str(result.get("message") or "等待手机迅雷 App 扫码")
            return self.snapshot()
        if status_name == "success":
            self._transient_failures = 0
            try:
                self._credentials = await self._complete_login(
                    str(result.get("access_token") or ""),
                    str(result.get("refresh_token") or ""),
                    str(result.get("user_account") or ""),
                    expires_in=max(0, _as_int(result.get("expires_in"), 0)),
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
        self, access_token: str, refresh_token: str, user_account: str = "", expires_in: int = 0
    ) -> Dict[str, Any]:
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
        if not account:
            # 账号中心 access_token 是 JWT，user_id/sub 可作昵称缺省值（不校验签名）。
            account = xunlei_authorization_user_id(f"Bearer {token}")
        _LOGGER.info(
            "Xunlei QR token captured token_len=%s refresh=%s account=%s",
            len(token),
            bool(refresh_token),
            bool(account),
        )
        credentials: Dict[str, Any] = {
            "authorization": f"Bearer {token}",
            "refresh_token": str(refresh_token or "").strip(),
            "user_account": account,
        }
        if int(expires_in or 0) > 0:
            # 供 login_flow 写 store.expires_at；上游没给 expires_in 时不伪造该字段。
            credentials["expires_at"] = int(time.time()) + int(expires_in)
        return credentials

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
    "QR_PNG_PREFIX",
    "QrHttp",
    "QrLoginError",
    "QuarkQrSession",
    "XunleiQrSession",
    "QUARK_DRIVE_FILE_SORT_URL",
    "QUARK_QR_EXCHANGE_BUDGET_SECONDS",
    "QUARK_QR_CAPABILITY_CHECK_ENV",
    "XUNLEI_QR_CLIENT_ID",
    "XUNLEI_QR_NAS_CLIENT_ID",
    "build_qr_svg_data_uri",
    "build_qr_png_data_uri",
    "build_quark_qr_content",
    "build_xunlei_qr_content",
    "build_xunlei_qr_content_for",
    "parse_quark_token_payload",
    "parse_quark_ticket_payload",
    "parse_xunlei_device_code_payload",
    "parse_xunlei_token_payload",
]
