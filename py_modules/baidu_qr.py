"""百度 Passport 网页扫码登录（BDUSS/Cookie）。"""

from __future__ import annotations

import asyncio
import base64
import html
import http.cookiejar
import json
import logging
import os
import random
import re
import ssl
import struct
import time
import urllib.error
import urllib.request
import uuid
import zlib
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple
from urllib.parse import parse_qs, quote, urlencode, urlparse

import aiohttp
from yarl import URL

QRCODE_URL = "https://passport.baidu.com/v2/api/getqrcode"
UNICAST_URL = "https://passport.baidu.com/channel/unicast"
QR_LOGIN_URL = "https://passport.baidu.com/v3/login/main/qrbdusslogin"
QR_AUTH_URL = "https://passport.baidu.com/v3/login/api/auth/"
PAN_UINFO_URL = "https://pan.baidu.com/rest/2.0/xpan/nas"
PAN_TEMPLATE_VARS_URL = "https://pan.baidu.com/api/gettemplatevariable"
PAN_LIST_URL = "https://pan.baidu.com/api/list"
PAN_HOME_URLS = ("https://pan.baidu.com/", "https://pan.baidu.com/disk/main")
UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0 Safari/537.36"
# 网盘接口与 baidu_client.check_baidu_web_health 一样用朴素 UA，避免部分 WAF 对 Chrome UA 返回 405。
PAN_UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64)"
HEADERS = {
    "User-Agent": UA,
    "Accept": "application/json, text/plain, */*",
    "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
    # tvbox-silicon / jaynoz 2026-12：getqrcode/poll/qrbdusslogin 统一 pan Referer，
    # 才会被当作网盘会话确认（之前 passport Referer 可能导致扫码确认后拿不到票据/会话）。
    "Referer": "https://pan.baidu.com/",
}
# 发往 pan/网盘业务接口的最小头：不继承 HEADERS 里的 Referer/Accept-Language（会触发 WAF 405）。
_PAN_WAF_HEADER_DENYLIST = frozenset({"referer", "origin", "accept-language"})

# 轮询遇到网关/WAF/网络抖动时保留二维码；连续失败达到上限才返回终态 error。
QR_MAX_TRANSIENT_POLL_FAILURES = 5
# getqrcode 下发的 gid 必须在 unicast 时带上，否则部分会话永远收不到确认票据。
# login_flow 的 session 只存 sign/cookies（不改 login_flow）；这里按 sign 短期记忆 gid，
# 过期/超过上限自动清理，不落盘。
QR_GID_TTL_SECONDS = 300
QR_GID_MAX_ENTRIES = 32
_QR_GID_REGISTRY: Dict[str, Tuple[str, float]] = {}
_QR_POLL_TRANSIENT: Dict[str, Dict[str, Any]] = {}
# 后端 poll 单次长轮询预算：与 UI 的 1s busy-guard 轮询配合，20s 覆盖百度约 15–30s
# 的长轮询挂起，避免把正常“暂无事件”误判为超时；前端总超时 70s。
QR_POLL_TIMEOUT_SECONDS = 20.0

# 登录后验活预算：配合 complete_login 的 16s + 15s(urllib 回退) + 8s(auth hop)
# 与前端 70s poll 超时对齐（留出 8s 轮询 + 余量）。单次短超时、候选间不重试。
PAN_VERIFY_TIMEOUT_SECONDS = 3.5
PAN_VERIFY_TOTAL_BUDGET_SECONDS = 20.0
PAN_VERIFY_OUTER_TIMEOUT_SECONDS = 22.0
PAN_VERIFY_UINFO_ATTEMPTS = 2
PAN_VERIFY_LIST_ATTEMPTS = 1

# 扫码确认后的在线验活默认关闭（WAF/405 风险）：只有显式设置该 env 才执行一次短验活；
# 失败只作 warning，绝不阻塞登录成功。也兼容 FREEDECK_BAIDU_LOGIN_VERIFY。
BAIDU_VERIFY_ENV = "FREEDECK_BAIDU_VERIFY"
_BAIDU_VERIFY_ENV_ALIASES = (BAIDU_VERIFY_ENV, "FREEDECK_BAIDU_LOGIN_VERIFY")

# pan 接口 405 冷却：一旦 uinfo/template/list 遇到 HTTP405/HTML405，冷却期内不再发请求。
PAN_BLOCKED_COOLDOWN_SECONDS = 90.0
_PAN_BLOCKED_UNTIL = 0.0
_PAN_BLOCKED_MESSAGE = "百度接口暂时限流（HTTP405），登录态已保留，请稍后重试"

# 扫码内容与本地二维码兜底：按 sign 短期记忆 qr_content，供 fetch_qr_image 失败时本地出码。
QR_CONTENT_TTL_SECONDS = 300
_QR_CONTENT_BY_SIGN: Dict[str, Tuple[str, float]] = {}
_QR_LAST_CONTENT: Tuple[str, float] = ("", 0.0)

_PAN_COOKIE_KEEP = {
    "STOKEN",
    "STOKEN_BFESS",
    "PTOKEN",
    "PTOKEN_BFESS",
    "BDUSS",
    "BDUSS_BFESS",
    "BAIDUID",
    "BAIDUID_BFESS",
    "BDCLND",
    "csrfToken",
}

# 网盘登录态/风控错误分类（errno 与 baidu_client 的下载链路保持一致）。
_PAN_LOGIN_ERRNO_STAGES = {
    -6: ("login_invalid", "百度登录已失效，请重新扫码登录"),
    -9: ("login_invalid", "百度登录已失效，请重新扫码登录"),
    -7: ("account_restricted", "百度账号被限制，请检查账号状态"),
    -20: ("risk_control", "百度网盘要求安全验证（风控），请稍后重试或重新扫码登录"),
    2: ("login_invalid", "百度登录 Cookie 不完整或参数错误，请重新扫码登录"),
}

# 上游错误正文可能回显 sign/cookie/token 等登录凭证，进入面板/日志前统一脱敏。
_SENSITIVE_KEY_PATTERN = (
    r"bduss(?:_bfess)?|stoken(?:_bfess)?|ptoken(?:_bfess)?|bdstoken|bdclnd|passid|"
    r"access_token|refresh_token|client_secret|secret_key|session_key|session_secret|"
    r"cookie|sign|pwd|randsk|sekey"
)
_SENSITIVE_TEXT_RE = re.compile(
    rf"(?i)\b({_SENSITIVE_KEY_PATTERN})\b(\s*[=:]\s*)([^\s&;，,]+)"
)
# JSON/JS 对象里的 `"bduss":"..."`：上面的 key=value 正则会漏掉引号，单独处理。
_SENSITIVE_QUOTED_RE = re.compile(
    rf"""(?i)(["'])({_SENSITIVE_KEY_PATTERN})\1\s*:\s*(["'])([^"']*)\3"""
)
_CONTROL_CHARS_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")
_LOGGER = logging.getLogger("freedeckcy")

# 默认不因证书错误自动降级；只有显式设置该环境变量才允许跳过校验（排障用）。
BAIDU_INSECURE_TLS_ENV = "FREEDECK_BAIDU_INSECURE_TLS"
_TRUTHY_VALUES = {"1", "true", "yes", "on"}


def baidu_insecure_tls_enabled() -> bool:
    """是否显式允许百度扫码链路在证书校验失败时降级为不校验。"""
    raw = str(os.environ.get(BAIDU_INSECURE_TLS_ENV, "") or "").strip().lower()
    return raw in _TRUTHY_VALUES


def _warn_baidu_insecure_tls(where: str) -> None:
    _LOGGER.warning(
        "%s=1 已启用：%s 将跳过 TLS 证书校验（仅限排障，存在中间人风险）",
        BAIDU_INSECURE_TLS_ENV,
        where,
    )


class BaiduQrError(RuntimeError):
    pass


def _safe_detail(value: Any, limit: int = 200) -> str:
    """把上游响应/异常压成单行并遮蔽凭证类键值，避免错误信息泄露。"""
    text = _CONTROL_CHARS_RE.sub(" ", str(value or ""))
    text = re.sub(r"\s+", " ", text).strip()
    text = _SENSITIVE_QUOTED_RE.sub(
        lambda match: (
            f"{match.group(1)}{match.group(2)}{match.group(1)}:"
            f"{match.group(3)}<redacted>{match.group(3)}"
        ),
        text,
    )
    text = _SENSITIVE_TEXT_RE.sub(lambda match: f"{match.group(1)}{match.group(2)}<redacted>", text)
    return text[: max(1, int(limit))]


def _timeout(total: float = 12.0) -> aiohttp.ClientTimeout:
    return aiohttp.ClientTimeout(total=total, connect=8, sock_connect=8, sock_read=total)


def _ssl_context():
    try:
        from tianyi_client import build_tls_context
        return build_tls_context()
    except Exception:
        try:
            return ssl.create_default_context()
        except Exception:
            # None 表示使用 aiohttp/urllib 默认上下文，而不是静默关闭校验。
            return None


def _parse_jsonish(text: str) -> Dict[str, Any]:
    raw = str(text or "").strip()
    if not raw:
        return {}
    try:
        data = json.loads(raw)
        return data if isinstance(data, dict) else {}
    except Exception:
        pass
    match = re.search(r"\{.*\}", raw, re.S)
    if match:
        try:
            data = json.loads(match.group(0))
            return data if isinstance(data, dict) else {}
        except Exception:
            pass
    return {}


_JS_IDENT_RE = re.compile(r"[A-Za-z_$][A-Za-z0-9_$]*")


def _js_literal_to_json(text: str) -> str:
    """把百度 Passport 实际返回的 JS 对象字面量转成严格 JSON（不执行代码）。

    现网 `qrbdusslogin` 响应的 `data` 键使用单引号（`'data': {...}`），
    直接 `json.loads` 会失败；旧实现整体替换单引号又会破坏 errInfo.msg 中的
    撇号。这里按字符扫描：只转换单引号字符串与无引号键，双引号字符串原样保留。
    """
    out: list[str] = []
    index = 0
    length = len(text)
    while index < length:
        char = text[index]
        if char == '"':
            end = index + 1
            while end < length:
                if text[end] == "\\":
                    end += 2
                    continue
                if text[end] == '"':
                    end += 1
                    break
                end += 1
            out.append(text[index:end])
            index = end
            continue
        if char == "'":
            end = index + 1
            chunk: list[str] = []
            while end < length:
                current = text[end]
                if current == "\\" and end + 1 < length:
                    escaped = text[end + 1]
                    if escaped == "'":
                        chunk.append("'")
                    elif escaped == '"':
                        chunk.append('"')
                    elif escaped == "/":
                        chunk.append("/")
                    elif escaped == "\\":
                        chunk.append("\\\\")
                    else:
                        chunk.append("\\" + escaped)
                    end += 2
                    continue
                if current == "'":
                    end += 1
                    break
                if current == '"':
                    chunk.append('\\"')
                elif current == "\n":
                    chunk.append("\\n")
                elif current == "\r":
                    chunk.append("\\r")
                elif current == "\t":
                    chunk.append("\\t")
                elif ord(current) < 0x20:
                    chunk.append(f"\\u{ord(current):04x}")
                else:
                    chunk.append(current)
                end += 1
            out.append('"' + "".join(chunk) + '"')
            index = end
            continue
        if char.isalpha() or char in "_$":
            match = _JS_IDENT_RE.match(text, index)
            word = match.group(0) if match else char
            end = match.end() if match else index + 1
            lookahead = end
            while lookahead < length and text[lookahead].isspace():
                lookahead += 1
            if word in {"true", "false", "null"}:
                out.append(word)
            elif word == "undefined":
                out.append("null")
            elif lookahead < length and text[lookahead] == ":":
                out.append(json.dumps(word))
            else:
                out.append(word)
            index = end
            continue
        if char in "}]":
            # 去掉 JS 对象/数组末尾的尾逗号（仅在字符串外处理）。
            back = len(out) - 1
            while back >= 0 and not out[back].strip():
                back -= 1
            if back >= 0 and out[back] == ",":
                out[back] = ""
            out.append(char)
            index += 1
            continue
        out.append(char)
        index += 1
    return "".join(out)


_LOGIN_OBJECT_FIELDS = ("errInfo", "data", "traceid", "code", "message")


def _find_js_object_end(text: str, start: int) -> int:
    """从 text[start] == '{' 起找平衡的 '}'（跳过字符串内的括号）。"""
    depth = 0
    quote = ""
    index = start
    while index < len(text):
        char = text[index]
        if quote:
            if char == "\\":
                index += 2
                continue
            if char == quote:
                quote = ""
        elif char in {'"', "'"}:
            quote = char
        elif char == "{":
            depth += 1
        elif char == "}":
            depth -= 1
            if depth == 0:
                return index
        index += 1
    return -1


def _parse_jsish_object(text: str) -> Dict[str, Any]:
    """从 JSONP/赋值前缀中提取最外层对象。

    不能取 `min(find("{"))` 与 `max(rfind("]"))`：前缀里的数组（如
    `var x=[]; cb({...})`）会让候选从 `[` 开始而解析失败。这里逐个尝试
    平衡的顶层 `{...}`，优先包含登录响应字段的对象，平手取靠后的那个。
    """
    raw = str(text or "").strip()
    if not raw:
        return {}
    parsed: list[tuple[int, Dict[str, Any]]] = []
    index = 0
    while index < len(raw):
        start = raw.find("{", index)
        if start < 0:
            break
        end = _find_js_object_end(raw, start)
        if end < start:
            index = start + 1
            continue
        try:
            data = json.loads(_js_literal_to_json(raw[start : end + 1]))
        except Exception:
            data = None
        if isinstance(data, dict):
            score = sum(1 for key in _LOGIN_OBJECT_FIELDS if key in data)
            parsed.append((score, data))
        index = end + 1
    if not parsed:
        return {}
    best_score = max(score for score, _ in parsed)
    for score, data in reversed(parsed):
        if score == best_score:
            return data
    return {}


def _build_urllib_opener(context: Optional[ssl.SSLContext], jar: http.cookiejar.CookieJar):
    handlers = [urllib.request.HTTPCookieProcessor(jar)]
    if context is not None:
        handlers.append(urllib.request.HTTPSHandler(context=context))
    return urllib.request.build_opener(*handlers)


def _parse_passport_json(text: str) -> Dict[str, Any]:
    """解析 passport 响应：兼容 JSON、JSONP、HTML 转义和 JS 单引号对象。"""
    raw = str(text or "").strip()
    if not raw:
        return {}
    candidates = [raw]
    unescaped = html.unescape(raw)
    if unescaped != raw:
        candidates.append(unescaped)
    for candidate in candidates:
        data = _parse_jsonish(candidate)
        if data:
            return data
    for candidate in candidates:
        data = _parse_jsish_object(candidate)
        if data:
            return data
    return {}


def _cookie_domain_rank(domain: str, preferred_host: str = "") -> int:
    """urllib CookieJar 按权威度挑同名 Cookie：pan 域永远优先（网盘只认它）。

    auth hop / qrbdusslogin 的最终 URL 可能仍是 passport 域；若此时 `.baidu.com`
    的 STOKEN 排在 `.pan.baidu.com` 之前，会恰好选到错误的 passport STOKEN。
    """
    host = str(domain or "").lstrip(".").lower()
    preferred = str(preferred_host or "").lstrip(".").lower()
    if host == "pan.baidu.com" or host.endswith(".pan.baidu.com"):
        return 4
    if preferred and (host == preferred or host.endswith("." + preferred)):
        return 3
    if host == "baidu.com" or host.endswith(".baidu.com"):
        return 1
    return 0


def _collect_urllib_cookies(
    jar: http.cookiejar.CookieJar, preferred_host: str = ""
) -> Dict[str, str]:
    """从 CookieJar 收集 Cookie；同名时按 pan > 通用 baidu.com > 其它 取权威值。

    urllib 的 CookieJar 保留 Domain 属性，但旧实现直接 `{cookie.name: cookie.value}`
    会把 passport/pan 两个同名 STOKEN 合并成任意一个。这里显式按域名排序。
    """
    best: Dict[str, Tuple[int, str]] = {}
    for cookie in jar:
        name = str(getattr(cookie, "name", "") or "").strip()
        value = str(getattr(cookie, "value", "") or "")
        if not name or not value:
            continue
        try:
            if cookie.is_expired():
                continue
        except Exception:
            pass
        rank = _cookie_domain_rank(str(getattr(cookie, "domain", "") or ""), preferred_host)
        if name not in best or rank > best[name][0]:
            best[name] = (rank, value)
    return {name: value for name, (_, value) in best.items()}


def _urllib_fetch(
    url: str,
    params: Optional[Dict[str, Any]] = None,
    *,
    timeout: float = 15.0,
    insecure: bool = False,
    cookies: Optional[Dict[str, str]] = None,
    headers: Optional[Dict[str, str]] = None,
) -> Tuple[str, Dict[str, str]]:
    """urllib 回退：返回 (响应文本, Set-Cookie 收集到的 cookie)。

    显式使用 CookieJar 是为了在 aiohttp TLS 不可用、只能走 urllib 的环境里
    仍能复用 getqrcode 下发的 BAIDUID，保证后续 unicast/qrbdusslogin 同会话。
    """
    request_url = str(url or "").strip()
    if params:
        query = urlencode({str(key): str(value) for key, value in params.items()})
        joiner = "&" if "?" in request_url else "?"
        request_url = f"{request_url}{joiner}{query}"
    jar = http.cookiejar.CookieJar()
    context = ssl._create_unverified_context() if insecure else _ssl_context()
    opener = _build_urllib_opener(context, jar)
    if headers:
        # 显式 headers 视为完整头集合（pan 接口的 UA/Accept 已在 helper 里给出）：
        # 不能先 dict(HEADERS) 再覆盖，否则默认的 Referer/Accept-Language 会残留并触发 405。
        request_headers = {
            str(name): str(value)
            for name, value in headers.items()
            if str(name or "").strip()
            and str(value or "").strip()
            and str(name).strip().lower() not in _PAN_WAF_HEADER_DENYLIST
        }
    else:
        request_headers = dict(HEADERS)
    cookie_header = "; ".join(
        f"{str(name or '').strip()}={str(value or '').strip()}"
        for name, value in (cookies or {}).items()
        if str(name or "").strip() and str(value or "").strip()
    )
    if cookie_header:
        request_headers["Cookie"] = cookie_header
    request = urllib.request.Request(request_url, headers=request_headers)
    with opener.open(request, timeout=timeout) as response:
        text = response.read().decode("utf-8", "replace")
        try:
            final_url = str(response.geturl() or request_url)
        except Exception:
            final_url = request_url
    preferred_host = ""
    try:
        preferred_host = str(urlparse(final_url).hostname or "")
    except Exception:
        preferred_host = ""
    cookies = _collect_urllib_cookies(jar, preferred_host=preferred_host)
    return text, cookies


def _urllib_get_text(
    url: str,
    params: Optional[Dict[str, Any]] = None,
    *,
    timeout: float = 15.0,
    cookies: Optional[Dict[str, str]] = None,
    headers: Optional[Dict[str, str]] = None,
) -> Tuple[str, Dict[str, str]]:
    """默认按内置 CA 校验；仅显式开关允许证书失败后不校验重试一次。"""
    fetch_kwargs: Dict[str, Any] = {"timeout": timeout, "cookies": cookies}
    if headers:
        fetch_kwargs["headers"] = headers
    try:
        return _urllib_fetch(url, params, **fetch_kwargs)
    except Exception as exc:
        if not _is_cert_failure(exc) or not baidu_insecure_tls_enabled():
            raise
        _warn_baidu_insecure_tls("百度扫码 urllib 回退")
        fetch_kwargs["insecure"] = True
        return _urllib_fetch(url, params, **fetch_kwargs)


def _is_cert_failure(exc: BaseException) -> bool:
    text = str(exc).lower()
    return (
        isinstance(exc, ssl.SSLCertVerificationError)
        or "certificate verify failed" in text
        or "certificate_verify_failed" in text
        or "unable to get local issuer" in text
    )


def baidu_login_verify_enabled() -> bool:
    """扫码确认后的在线验活是否开启（默认关闭，避免登录后连续打 pan 接口触发 405）。"""
    for name in _BAIDU_VERIFY_ENV_ALIASES:
        raw = str(os.environ.get(name, "") or "").strip().lower()
        if raw in _TRUTHY_VALUES:
            return True
    return False


def _retry_after_seconds(value: Any) -> float:
    text = str(value or "").strip()
    if not text:
        return 0.0
    try:
        return max(0.0, float(text))
    except Exception:
        pass
    try:
        from email.utils import parsedate_to_datetime

        parsed = parsedate_to_datetime(text)
        if parsed is not None:
            return max(0.0, parsed.timestamp() - time.time())
    except Exception:
        pass
    return 0.0


def _note_pan_blocked(retry_after: Any = None) -> float:
    """记录 pan 接口 405 冷却（默认 90s，可按 Retry-After，10–900s）。"""
    global _PAN_BLOCKED_UNTIL
    seconds = _retry_after_seconds(retry_after)
    if seconds <= 0:
        seconds = PAN_BLOCKED_COOLDOWN_SECONDS
    seconds = min(max(float(seconds), 10.0), 900.0)
    target = time.time() + seconds
    if target > _PAN_BLOCKED_UNTIL:
        _PAN_BLOCKED_UNTIL = target
    return seconds


def _pan_cooldown_remaining() -> float:
    return max(0.0, _PAN_BLOCKED_UNTIL - time.time())


def _is_pan_405_response(status: Any, payload: Any = None, text: Any = "") -> bool:
    """HTTP 405 或 WAF 返回的 HTML 405（有时被包成 200/其它状态）。"""
    try:
        code = int(status or 0)
    except Exception:
        code = 0
    if code == 405:
        return True
    if isinstance(payload, Mapping) and payload:
        return False
    lower = str(text or "").lower()
    return "<html" in lower and ("405" in lower or "not allowed" in lower)


def _pan_unavailable_payload(base: Optional[Mapping[str, Any]] = None) -> Dict[str, Any]:
    result = dict(base or {})
    result.update(
        {
            "ok": False,
            "stage": "unavailable",
            "transient": True,
            "message": PAN_BLOCKED_MESSAGE,
        }
    )
    return result


# baidu_client.check_baidu_web_health 共用的公开别名（避免跨模块 import 私有名）。
PAN_BLOCKED_MESSAGE = _PAN_BLOCKED_MESSAGE
pan_cooldown_remaining = _pan_cooldown_remaining
note_pan_blocked = _note_pan_blocked
is_pan_405_response = _is_pan_405_response
pan_unavailable_payload = _pan_unavailable_payload


# 扫码内容（wappass 登录确认页；真实 PNG 里的 QR 内容，不是 imgurl 本身）。
BAIDU_WAP_QR_BASE = "https://wappass.baidu.com/wp/?"


def build_qr_content(
    sign: str, *, timestamp: Optional[float] = None, log_page: str = ""
) -> str:
    """构建百度网盘扫码的二维码内容（参考 BANKA2017/get-bduss 的 wappass 流程）。

    真实二维码内容形如：
    `https://wappass.baidu.com/wp/?qrlogin&t=<秒>&error=0&sign=<sign>&cmd=login&lp=pc`
    `&adapter=3&tpl=netdisk&qrloginfrom=pc&logPage=<urlencoded>`
    """
    sign_text = str(sign or "").strip()
    if not sign_text:
        raise BaiduQrError("二维码 sign 为空")
    seconds = int(timestamp if timestamp is not None else time.time())
    parts = [
        "qrlogin",
        f"t={seconds}",
        "error=0",
        f"sign={quote(sign_text, safe='')}",
        "cmd=login",
        "lp=pc",
        "adapter=3",
        "tpl=netdisk",
        "qrloginfrom=pc",
    ]
    log_text = str(log_page or "").strip()
    if log_text:
        parts.append("logPage=" + quote(log_text, safe=""))
    return BAIDU_WAP_QR_BASE + "&".join(parts)


def _png_chunk(tag: bytes, data: bytes) -> bytes:
    return (
        struct.pack(">I", len(data))
        + tag
        + data
        + struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF)
    )


def _png_from_qr_matrix(matrix: Sequence[Sequence[Any]], box_size: int = 8) -> bytes:
    """把 qrcode.get_matrix()（已含 border）写成 RGB 8bit PNG；纯 zlib/struct。"""
    scale = max(1, min(32, int(box_size or 8)))
    rows = [list(row) for row in matrix]
    height_modules = len(rows)
    width_modules = max((len(row) for row in rows), default=0)
    if not height_modules or not width_modules:
        raise BaiduQrError("二维码矩阵为空")
    width = width_modules * scale
    height = height_modules * scale
    raw = bytearray()
    dark = b"\x00\x00\x00" * scale
    light = b"\xff\xff\xff" * scale
    for row in rows:
        padded = row + [0] * (width_modules - len(row))
        line = bytearray([0])
        for cell in padded:
            line.extend(dark if cell else light)
        raw.extend(bytes(line) * scale)
    ihdr = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    return (
        b"\x89PNG\r\n\x1a\n"
        + _png_chunk(b"IHDR", ihdr)
        + _png_chunk(b"IDAT", zlib.compress(bytes(raw), 9))
        + _png_chunk(b"IEND", b"")
    )


def build_qr_png(content: str, *, box_size: int = 8) -> bytes:
    """纯 Python（vendored qrcode 矩阵 + zlib/struct）生成二维码 PNG 字节。"""
    text = str(content or "").strip()
    if not text:
        raise BaiduQrError("二维码内容为空")
    try:
        import qrcode

        qr = qrcode.QRCode(
            version=None,
            error_correction=qrcode.constants.ERROR_CORRECT_M,
            box_size=8,
            border=4,
        )
        qr.add_data(text)
        qr.make(fit=True)
        matrix = qr.get_matrix()
    except Exception as exc:
        raise BaiduQrError(f"本地二维码生成失败：{_safe_detail(exc, 160)}") from exc
    return _png_from_qr_matrix(matrix, box_size=box_size)


def build_qr_png_data_uri(content: str, *, box_size: int = 8) -> str:
    """二维码内容 → `data:image/png;base64,...`（start 下载失败时本地兜底）。"""
    return "data:image/png;base64," + base64.b64encode(
        build_qr_png(content, box_size=box_size)
    ).decode("ascii")


def _remember_qr_content(sign: str, content: str) -> None:
    global _QR_LAST_CONTENT
    key = str(sign or "").strip()
    text = str(content or "").strip()
    if not key or not text:
        return
    now = time.monotonic()
    cutoff = now - QR_CONTENT_TTL_SECONDS
    for stale in [name for name, (_, ts) in _QR_CONTENT_BY_SIGN.items() if ts < cutoff]:
        _QR_CONTENT_BY_SIGN.pop(stale, None)
    while len(_QR_CONTENT_BY_SIGN) >= 32:
        oldest = min(_QR_CONTENT_BY_SIGN, key=lambda name: _QR_CONTENT_BY_SIGN[name][1])
        _QR_CONTENT_BY_SIGN.pop(oldest, None)
    _QR_CONTENT_BY_SIGN[key] = (text, now)
    _QR_LAST_CONTENT = (text, now)


def _lookup_qr_content(sign: str = "") -> str:
    now = time.monotonic()
    key = str(sign or "").strip()
    if key:
        entry = _QR_CONTENT_BY_SIGN.get(key)
        if entry and now - entry[1] <= QR_CONTENT_TTL_SECONDS:
            return entry[0]
        if entry:
            _QR_CONTENT_BY_SIGN.pop(key, None)
        return ""
    content, created = _QR_LAST_CONTENT
    if content and now - created <= QR_CONTENT_TTL_SECONDS:
        return content
    return ""


def _qr_content_for_image_url(url: str) -> str:
    """由图片 URL 的 sign 找回已构建的 qr_content；空 URL 时退回最近一次。"""
    url_text = str(url or "").strip()
    sign = ""
    try:
        sign = str((parse_qs(urlparse(url_text).query).get("sign") or [""])[0] or "").strip()
    except Exception:
        sign = ""
    if sign:
        remembered = _lookup_qr_content(sign)
        if remembered:
            return remembered
        # 只有 URL 也尝试按同规则构建（例如单独调 fetch_qr_image 的兜底）。
        try:
            return build_qr_content(sign)
        except Exception:
            pass
        return ""
    # P2：URL 缺 sign（或未知 sign）时回退最近一次 qr_content；都没有才返回空。
    return _lookup_qr_content("")


def _local_qr_png_for_url(url: str) -> bytes:
    content = _qr_content_for_image_url(url)
    if not content:
        return b""
    try:
        raw = build_qr_png(content)
    except Exception:
        return b""
    return raw if _is_image_bytes(raw) else b""


def _remember_qr_gid(sign: str, gid: str) -> None:
    """记住 getqrcode 的 gid，供同一 sign 的 unicast 复用（仅内存、短期）。"""
    key = str(sign or "").strip()
    value = str(gid or "").strip()
    if not key or not value:
        return
    now = time.monotonic()
    cutoff = now - QR_GID_TTL_SECONDS
    for stale in [name for name, (_, ts) in _QR_GID_REGISTRY.items() if ts < cutoff]:
        _QR_GID_REGISTRY.pop(stale, None)
    while len(_QR_GID_REGISTRY) >= QR_GID_MAX_ENTRIES:
        oldest = min(_QR_GID_REGISTRY, key=lambda name: _QR_GID_REGISTRY[name][1])
        _QR_GID_REGISTRY.pop(oldest, None)
    _QR_GID_REGISTRY[key] = (value, now)


def _lookup_qr_gid(sign: str) -> str:
    entry = _QR_GID_REGISTRY.get(str(sign or "").strip())
    if not entry:
        return ""
    gid, created = entry
    if time.monotonic() - created > QR_GID_TTL_SECONDS:
        _QR_GID_REGISTRY.pop(str(sign or "").strip(), None)
        return ""
    return gid


def _reset_qr_runtime_state() -> None:
    """清空进程内 QR 运行态（测试/诊断用，不会清 Cookie 或 store）。"""
    global _PAN_BLOCKED_UNTIL, _QR_LAST_CONTENT
    _QR_GID_REGISTRY.clear()
    _QR_POLL_TRANSIENT.clear()
    _QR_CONTENT_BY_SIGN.clear()
    _QR_LAST_CONTENT = ("", 0.0)
    _PAN_BLOCKED_UNTIL = 0.0


async def request_qr() -> Dict[str, Any]:
    timestamp = str(int(time.time() * 1000))
    log_page = f"traceId:pc_loginv5_{timestamp},logPage:loginv5"
    gid = str(uuid.uuid4()).upper()
    params = {
        "lp": "pc",
        "qrloginfrom": "pc",
        "gid": gid,
        "callback": f"tangram_guid_{timestamp}",
        "apiver": "v3",
        "tt": timestamp,
        "tpl": "netdisk",
        "logPage": log_page,
        "_": timestamp,
    }
    text = ""
    last_error = ""
    cookies: Dict[str, str] = {}
    attempts = [True]
    for verify in attempts:
        try:
            jar = aiohttp.CookieJar(unsafe=True)
            connector = aiohttp.TCPConnector(ssl=_ssl_context() if verify else False)
            async with aiohttp.ClientSession(timeout=_timeout(10), cookie_jar=jar, connector=connector) as session:
                async with session.get(QRCODE_URL, params=params, headers=HEADERS) as response:
                    text = await response.text()
                    if response.status == 200 and text.strip():
                        cookies = {cookie.key: cookie.value for cookie in jar}
                        break
                    last_error = f"HTTP {response.status}: {_safe_detail(text, 200)}"
                    # 清空正文以触发 urllib 回退（不同 TLS 栈/代理下可能可用）。
                    text = ""
                    break
        except Exception as exc:
            last_error = f"{type(exc).__name__}: {_safe_detail(exc, 200)}"
            # 仅在显式环境开关下允许证书链失败后降级；HTTP/连接错误绝不跳过校验。
            if verify and _is_cert_failure(exc):
                if baidu_insecure_tls_enabled():
                    _warn_baidu_insecure_tls("百度二维码请求")
                    attempts.append(False)
                    continue
            break
    if not text.strip():
        try:
            text, cookies = await asyncio.to_thread(_urllib_get_text, QRCODE_URL, params)
        except Exception as exc:
            detail = last_error or f"{type(exc).__name__}: {_safe_detail(exc, 200)}"
            raise BaiduQrError(f"获取百度二维码失败（{_safe_detail(detail, 260)}）") from exc
    data = _parse_passport_json(text)
    if not data:
        raise BaiduQrError(f"百度二维码响应异常: {_safe_detail(text, 300)}")
    if int(data.get("errno", 0) or 0) != 0:
        raise BaiduQrError(_safe_detail(data.get("prompt") or f"百度二维码 errno={data.get('errno')}", 300))
    sign = str(data.get("sign", "") or "").strip()
    imgurl = str(data.get("imgurl", "") or "").strip()
    if imgurl and not imgurl.startswith(("http://", "https://")):
        imgurl = "https://" + imgurl.lstrip("/")
    if not sign and imgurl:
        # 兜底：部分响应只有 imgurl（sign 在图片 URL 的 query 里）。
        try:
            sign = str((parse_qs(urlparse(imgurl).query).get("sign") or [""])[0] or "").strip()
        except Exception:
            sign = ""
    if not sign:
        raise BaiduQrError("百度二维码缺少 sign")
    qr_content = build_qr_content(sign, timestamp=time.time(), log_page=log_page)
    _remember_qr_content(sign, qr_content)
    _remember_qr_gid(sign, gid)
    return {
        "sign": sign,
        "imgurl": imgurl,
        "prompt": str(data.get("prompt", "") or ""),
        "cookies": cookies,
        "gid": gid,
        "qr_content": qr_content,
    }


async def fetch_qr_image(imgurl: str) -> bytes:
    url = str(imgurl or "").strip()
    if not url:
        # imgurl 缺失时仍可用 request_qr 刚记住的 qr_content 本地出码。
        return _local_qr_png_for_url(url)
    try:
        connector = aiohttp.TCPConnector(ssl=_ssl_context())
        async with aiohttp.ClientSession(timeout=_timeout(12), connector=connector) as session:
            async with session.get(url, headers=HEADERS) as response:
                if response.status != 200:
                    return _local_qr_png_for_url(url)
                raw = await response.read()
                if _is_image_bytes(raw):
                    return raw
                return _local_qr_png_for_url(url)
    except Exception as exc:
        if not _is_cert_failure(exc):
            return _local_qr_png_for_url(url)
        if not baidu_insecure_tls_enabled():
            return _local_qr_png_for_url(url)
        _warn_baidu_insecure_tls("百度二维码图片下载")
        try:
            request = urllib.request.Request(url, headers=HEADERS)
            with urllib.request.urlopen(request, timeout=12, context=ssl._create_unverified_context()) as response:
                raw = response.read()
                if _is_image_bytes(raw):
                    return raw
                return _local_qr_png_for_url(url)
        except Exception:
            return _local_qr_png_for_url(url)


def _is_image_bytes(raw: bytes) -> bool:
    """拒绝 WAF/302 登录页 HTML：data:image/png 里塞 HTML 只会显示破图。"""
    data = bytes(raw or b"")
    if not data:
        return False
    if data.startswith((b"\x89PNG\r\n\x1a\n", b"\xff\xd8\xff", b"GIF87a", b"GIF89a", b"BM")):
        return True
    return len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WEBP"


def parse_qr_poll_payload(text: str) -> Dict[str, Any]:
    """解析 unicast 轮询响应（独立出来便于单测）。

    百度约定：errno=1 未扫码；errno=0 + channel_v(status/v) 表示已扫/已确认；
    其余 errno 只有明确提示"失效/过期"才判 expired，其余按 error 处理，
    避免把风控/临时错误误判成二维码过期而丢掉会话。

    返回值里的 ``transient=True`` 表示网关/WAF/临时接口异常，调用方应保留
    二维码继续轮询（``poll_qr`` 连续 5 次才终止）。

    2026-12 扫码确认关键修正（jaynoz/tvbox 实测）：百度可能返回 ``status=1`` 且同时
    带 ``v``（已扫码/待确认状态与确认票据混在一起）。只要 ``v`` 非空就必须立即
    ``confirmed`` 去兑换，绝不能因 ``status==1`` 丢掉票据；仅明确过期 status
    （-1/-2/2 等）优先判 expired。status=1 且无 v 才是 scanned。
    """
    raw = str(text or "").strip()
    if not raw:
        return {"status": "error", "error": "轮询响应为空", "transient": True}
    data = _parse_passport_json(raw)
    if not data:
        return {"status": "error", "error": f"响应不是 JSON: {_safe_detail(raw, 120)}", "transient": True}
    try:
        errno = int(data.get("errno", 0) or 0)
    except Exception:
        errno = -1
    prompt = _safe_detail(data.get("prompt", ""), 200)
    if errno == 1:
        return {"status": "waiting"}
    if errno != 0:
        if errno == 50000:
            # 扫码通道风控拦截（DuMate 2026 逆向记录）：继续轮询也不会成功。
            return {
                "status": "error",
                "error": "百度扫码登录被风控拦截（errno=50000），请稍后重试或改用其它登录方式",
                "risk_control": True,
            }
        expired_markers = ("失效", "过期", "超时", "expired", "timeout")
        prompt_lower = prompt.lower()
        if errno == 2 or any(marker in prompt_lower for marker in expired_markers):
            return {"status": "expired", "error": prompt or f"errno={errno}"}
        return {"status": "error", "error": prompt or f"百度轮询 errno={errno}", "transient": True}
    channel_v = data.get("channel_v")
    payload: Any = {}
    try:
        if isinstance(channel_v, str):
            channel_text = html.unescape(channel_v).strip()
            if channel_text:
                payload = json.loads(channel_text)
        elif channel_v:
            payload = channel_v
    except Exception:
        payload = _parse_passport_json(html.unescape(str(channel_v or ""))) or {}
    if not isinstance(payload, dict):
        payload = {}
    raw_status = payload.get("status")
    try:
        status: Optional[int] = int(raw_status) if raw_status not in (None, "") else None
    except Exception:
        status = None
    value = str(payload.get("v", "") or "").strip()
    # 明确过期状态优先；随后只要 v 非空就 confirmed（status=1 带 v 也必须兑换）。
    if status in (-1, -2, 2):
        return {"status": "expired", "error": "二维码已失效，请重新获取"}
    if value:
        return {"status": "confirmed", "v": value}
    if status == 1:
        return {"status": "scanned"}
    if status is None or status == 0:
        return {"status": "waiting"}
    # 其他未知 status 且无 v：不能当登录成功，也不能判过期丢掉有效码，按临时异常重试。
    return {"status": "error", "error": f"未知扫码状态 status={status}", "transient": True}


def _reset_poll_transient(sign: str) -> None:
    _QR_POLL_TRANSIENT.pop(str(sign or "").strip(), None)


def _poll_transient_failure(sign: str, detail: Any) -> Dict[str, Any]:
    """记录一次临时轮询失败；前 4 次返回 waiting，第 5 次才返回 error。"""
    key = str(sign or "").strip()
    now = time.monotonic()
    # 防止异常 sign 无限堆积（正常只有当前二维码一个）。
    for stale in [
        name
        for name, state in _QR_POLL_TRANSIENT.items()
        if now - float(state.get("ts", 0.0) or 0.0) > QR_GID_TTL_SECONDS
    ]:
        _QR_POLL_TRANSIENT.pop(stale, None)
    count = int((_QR_POLL_TRANSIENT.get(key) or {}).get("count", 0) or 0) + 1
    message = _safe_detail(detail, 200) or "百度轮询接口暂时不可用"
    if count >= QR_MAX_TRANSIENT_POLL_FAILURES:
        _QR_POLL_TRANSIENT.pop(key, None)
        return {
            "status": "error",
            "error": f"{message}（连续 {count} 次轮询异常，请重新获取二维码）",
        }
    _QR_POLL_TRANSIENT[key] = {"count": count, "ts": now}
    return {"status": "waiting", "transient": True, "error": message}


def _update_cookie_dict_from_jar(cookies: Optional[Dict[str, str]], jar: Any) -> None:
    """把 aiohttp CookieJar 里的最新 Cookie 写回调用方的 mutable dict。

    百度 getqrcode → unicast → qrbdusslogin 必须共享同一 Cookie 会话；login_flow 的
    `_baidu_qr_session["cookies"]` 是同一个 dict 对象，poll 收到 Set-Cookie 后原地
    更新即可让后续 complete_login 用到（不把 Cookie 放进 RPC 返回值，也不打印）。
    """
    if not isinstance(cookies, dict):
        return
    updated: Dict[str, str] = {}
    try:
        for cookie in jar:
            key = str(getattr(cookie, "key", "") or "").strip()
            value = str(getattr(cookie, "value", "") or "")
            if key and value:
                updated[key] = value
    except Exception:
        return
    if updated:
        cookies.update(updated)


def _update_cookie_dict_from_response_cookies(
    cookies: Optional[Dict[str, str]], response_cookies: Any
) -> None:
    """urllib 回退：把响应 Set-Cookie（已按域名权威度收集）合并回传入 dict。"""
    if not isinstance(cookies, dict) or not isinstance(response_cookies, dict):
        return
    for name, value in response_cookies.items():
        key = str(name or "").strip()
        item = str(value or "").strip()
        if key and item:
            cookies[key] = item


async def poll_qr(
    sign: str,
    *,
    timeout: float = QR_POLL_TIMEOUT_SECONDS,
    cookies: Optional[Dict[str, str]] = None,
    gid: Optional[str] = None,
) -> Dict[str, Any]:
    """单次轮询；百度长轮询超时/空 body 视为仍在等待。

    - 读超时（长轮询没消息）→ waiting；
    - 网关/WAF/网络抖动/连接超时 → 前 4 次 waiting（保留二维码），连续 5 次才 error；
    - 证书校验失败默认仍直接 error（不静默降级）；
    - 复用 getqrcode 的 cookie 与 gid（gid 按 sign 短期记忆，见 request_qr）；
    - aiohttp 整体不可用时回退 urllib，并复用 getqrcode 的 cookie。
    """
    timestamp = str(int(time.time() * 1000))
    params = {
        "channel_id": str(sign or "").strip(),
        "tpl": "netdisk",
        "apiver": "v3",
        "tt": timestamp,
        "_": timestamp,
    }
    resolved_gid = str(gid or "").strip() or _lookup_qr_gid(str(sign or ""))
    if resolved_gid:
        # 与 getqrcode 保持同一 gid；callback/U 参数与当前网页端扫码一致。
        params.update(
            {
                "gid": resolved_gid,
                "callback": f"tangram_guid_{timestamp}",
                "_sdkFrom": "1",
            }
        )
    headers = {"User-Agent": UA, "Referer": "https://pan.baidu.com/"}
    text = ""
    last_error = ""
    attempts = [True]
    for verify in attempts:
        try:
            jar = aiohttp.CookieJar(unsafe=True)
            if cookies:
                jar.update_cookies(cookies)
            connector = aiohttp.TCPConnector(ssl=_ssl_context() if verify else False)
            async with aiohttp.ClientSession(
                timeout=_timeout(timeout), cookie_jar=jar, connector=connector
            ) as session:
                async with session.get(UNICAST_URL, params=params, headers=headers) as response:
                    text = await response.text()
                    # 共享会话：Set-Cookie 立即写回调用方 session["cookies"]（mutable）。
                    _update_cookie_dict_from_jar(cookies, jar)
                    if response.status >= 400:
                        last_error = f"百度轮询 HTTP {response.status}: {_safe_detail(text, 200)}"
                        text = ""
                        break
                    if not text.strip():
                        return _poll_transient_failure(sign, "百度轮询返回空响应")
                    break
        except aiohttp.ConnectionTimeoutError:
            return _poll_transient_failure(sign, "连接 passport.baidu.com 超时（网络可能不可达）")
        except asyncio.TimeoutError:
            # 长轮询读超时属于正常等待。
            _reset_poll_transient(sign)
            return {"status": "waiting"}
        except Exception as exc:
            last_error = f"{type(exc).__name__}: {_safe_detail(exc, 200)}"
            if "timeout" in str(exc).lower():
                _reset_poll_transient(sign)
                return {"status": "waiting"}
            if verify and _is_cert_failure(exc):
                if baidu_insecure_tls_enabled():
                    _warn_baidu_insecure_tls("百度二维码轮询")
                    attempts.append(False)
                    continue
            break
    if not text.strip():
        try:
            text, _cookies = await asyncio.to_thread(
                _urllib_get_text,
                UNICAST_URL,
                params,
                timeout=min(10.0, max(3.0, float(timeout))),
                cookies=cookies,
            )
            _update_cookie_dict_from_response_cookies(cookies, _cookies)
        except Exception as exc:
            detail = last_error or f"{type(exc).__name__}: {_safe_detail(exc, 200)}"
            if _is_cert_failure(exc):
                _reset_poll_transient(sign)
                return {"status": "error", "error": _safe_detail(detail, 300)}
            return _poll_transient_failure(sign, detail)
        if not text.strip():
            return _poll_transient_failure(sign, "百度轮询返回空响应")
    result = parse_qr_poll_payload(text)
    if result.get("status") == "error" and result.get("transient"):
        return _poll_transient_failure(sign, result.get("error") or "百度轮询返回异常")
    _reset_poll_transient(sign)
    return result


def _parse_login_payload(text: str) -> Dict[str, Any]:
    """解析 qrbdusslogin 响应：兼容纯 JSON、JSONP 包装与 HTML 转义。

    注意不能像旧实现那样把单引号整体替换成双引号：errInfo.msg 里出现
    apostrophe（如 "it's"）时会把合法 JSON 破坏成解析失败。
    另外现网响应的 `'data'` 键可能带单引号（非严格 JSON），需要按 JS 字面量
    做安全转换后再解析，否则成功分支取不到 session/user，失败分支也读不到
    真实的 errInfo.msg。
    """
    raw = str(text or "").strip()
    if not raw:
        return {}
    candidates = [raw]
    unescaped = html.unescape(raw)
    if unescaped != raw:
        candidates.append(unescaped)
    for candidate in candidates:
        data = _parse_jsonish(candidate)
        if data:
            return data
        data = _parse_jsish_object(candidate)
        if data:
            return data
    return {}


_PAN_STOKEN_FAMILY = {"STOKEN", "STOKEN_BFESS"}
_PAN_PTOKEN_FAMILY = {"PTOKEN", "PTOKEN_BFESS"}


def _strip_stoken_prefix(value: Any) -> str:
    """去掉 stokenList 条目的产品前缀（`netdisk#...` / `pp#...` / `tb#...`）。"""
    text = str(value or "").strip()
    if not text or "#" not in text:
        return text
    prefix, _, rest = text.partition("#")
    if prefix.strip().lower() in {"netdisk", "pan", "pan.baidu.com", "pp", "tb", "pcs"}:
        return rest.strip()
    return text


PAN_STOKEN_MIN_LENGTH = 8
_PAN_STOKEN_RE = re.compile(r"^[A-Za-z0-9_\-~+/=]{8,}$")


def _is_plausible_pan_stoken(token: Any) -> bool:
    """网盘 STOKEN 的基本形状校验（真实值通常 64 位 hex；空/短/异常字符丢弃）。

    只用于本地候选过滤，不是安全边界：目的是防止把空串或明显非 STOKEN 的
    占位值（例如 session.stoken 的裸 passport 值）当网盘 STOKEN 保存。
    """
    text = str(token or "").strip()
    return bool(text) and bool(_PAN_STOKEN_RE.match(text))


def _cookie_value(cookies: Optional[Mapping[str, Any]], name: str) -> str:
    """按 Cookie 名取值，兼容主名与 `_BFESS` 变体（大小写不敏感）。"""
    if not isinstance(cookies, Mapping) or not name:
        return ""
    upper = str(name).strip().upper()
    candidates = (upper, upper + "_BFESS")
    for candidate in candidates:
        for key, value in cookies.items():
            if str(key or "").strip().upper() == candidate and str(value or "").strip():
                return str(value).strip()
    return ""


def _set_cookie_value(cookies: Dict[str, str], name: str, value: str) -> None:
    """更新 Cookie 主名；若已有 `_BFESS` 变体则同步，避免新旧值并存。"""
    token = str(value or "").strip()
    if not token or not name:
        return
    cookies[name] = token
    bfess = f"{name}_BFESS"
    if bfess in cookies:
        cookies[bfess] = token


def _sync_cookie_family(cookies: Dict[str, str], base: str) -> None:
    bfess = f"{base}_BFESS"
    if cookies.get(base) and cookies.get(bfess):
        cookies[bfess] = cookies[base]
    elif cookies.get(bfess) and not cookies.get(base):
        cookies[base] = cookies[bfess]


def _parse_cookie_map(cookie: Any) -> Dict[str, str]:
    """把 Cookie 头/映射归一化为 {name: value}（去掉 `Cookie:` 前缀与空值）。"""
    if isinstance(cookie, Mapping):
        out: Dict[str, str] = {}
        for name, value in cookie.items():
            key = str(name or "").strip()
            item = str(value or "").strip()
            if key and item:
                out[key] = item
        return out
    text = str(cookie or "").strip()
    if text.lower().startswith("cookie:"):
        text = text[len("cookie:") :].strip()
    out = {}
    for part in re.split(r"[;\r\n]+", text):
        if "=" not in part:
            continue
        name, value = part.split("=", 1)
        key = name.strip()
        item = value.strip()
        if key and item:
            out[key] = item
    return out


def _join_cookie_map(cookies: Mapping[str, Any]) -> str:
    return "; ".join(
        f"{str(name).strip()}={str(value).strip()}"
        for name, value in cookies.items()
        if str(name or "").strip() and str(value or "").strip()
    )


def _unique_strings(values: Iterable[Any]) -> List[str]:
    out: List[str] = []
    for value in values:
        text = str(value or "").strip()
        if text and text not in out:
            out.append(text)
    return out


def _netdisk_stokens_from_value(value: Any) -> List[str]:
    """解析 stokenList（HTML 转义的 JSON 数组）里的 `netdisk#...` 条目。"""
    tokens: List[str] = []
    if isinstance(value, str):
        text = html.unescape(value).strip()
        if not text:
            return []
        parsed: Any = None
        try:
            parsed = json.loads(text)
        except Exception:
            parsed = None
        if isinstance(parsed, (list, dict)):
            return _netdisk_stokens_from_value(parsed)
        if not parsed:
            parsed = _parse_passport_json(text)
        if isinstance(parsed, (list, dict)) and parsed:
            return _netdisk_stokens_from_value(parsed)
        items = re.findall(r"""["']([^"']+)["']""", text)
        if not items:
            items = [part.strip() for part in re.split(r"[\s,]+", text) if part.strip()]
    elif isinstance(value, Mapping):
        items = []
        for key, item in value.items():
            key_text = str(key or "").strip()
            item_text = str(item or "").strip()
            if key_text.lower() in {"netdisk", "pan", "pan.baidu.com"} and item_text:
                tokens.append(_strip_stoken_prefix(item_text))
                continue
            items.extend([key_text, item_text])
    elif isinstance(value, (list, tuple, set)):
        items = [str(item) for item in value]
    else:
        return []
    for item in items:
        text = str(item or "").strip()
        lowered = text.lower()
        for prefix in ("netdisk#", "pan.baidu.com#", "pan#"):
            index = lowered.find(prefix)
            if index < 0:
                continue
            tail = text[index + len(prefix) :]
            match = re.match(r"[A-Za-z0-9_\-~+/=]+", tail)
            token = match.group(0) if match else tail.strip().strip("\"'<>&, ")
            token = token.split("#")[0].strip()
            if token:
                tokens.append(token)
            break
    return _unique_strings(tokens)


def _netdisk_stokens_from_login(session_data: Mapping[str, Any], raw_text: str = "") -> List[str]:
    """从 qrbdusslogin 的 data.session 与原始正文提取网盘域 STOKEN。

    实测响应形如：
      session.stoken     = "7fed..."（stokenList 中 `pp#7fed...`，passport 域）
      session.stokenList = "[&quot;pp#...&quot;,&quot;netdisk#07ae...&quot;]"
    旧实现只取 session.stoken（passport），导致网盘接口 errno=-6；这里优先
    `netdisk#` 条目，并兼容旧版 HTML `<stoken>netdisk#...</stoken>`。
    """
    tokens: List[str] = []
    for key in ("stokenList", "stoken_list"):
        tokens.extend(_netdisk_stokens_from_value(session_data.get(key)))
    # 某些版本 session.stoken 本身就是 netdisk#...；普通裸 token 不在此处采信。
    tokens.extend(_netdisk_stokens_from_value(session_data.get("stoken")))
    if not tokens and raw_text:
        text = html.unescape(str(raw_text))
        for match in re.finditer(r"<stoken>\s*(?:netdisk|pan|pan\.baidu\.com)#([^<\"'\s&]+)", text, re.I):
            tokens.append(match.group(1).strip())
        for match in re.finditer(r"(?:netdisk|pan|pan\.baidu\.com)#([A-Za-z0-9_\-~+/=]{8,})", text, re.I):
            tokens.append(match.group(1).strip())
    return _unique_strings(tokens)


def _filter_pan_cookies(cookies: Optional[Mapping[str, Any]]) -> Dict[str, str]:
    kept_names = {name.upper() for name in _PAN_COOKIE_KEEP}
    out: Dict[str, str] = {}
    for name, value in (cookies or {}).items():
        key = str(name or "").strip()
        item = str(value or "").strip()
        if key and item and key.upper() in kept_names:
            out[key] = item
    return out


def _pan_cookie_view(jar: Any) -> Dict[str, str]:
    try:
        view = jar.filter_cookies(URL("https://pan.baidu.com/"))
    except Exception:
        return {}
    return {
        str(key): str(getattr(morsel, "value", "") or "")
        for key, morsel in view.items()
        if str(key or "").strip() and str(getattr(morsel, "value", "") or "").strip()
    }


def _auth_hop_headers() -> Dict[str, str]:
    # auth hop 会 302 到 pan 首页；归 pan 请求：只留 UA（Referer/Accept-Language
    # 会触发 pan WAF 405，2026-12 实测）。
    return {"User-Agent": UA}


def _pan_home_headers() -> Dict[str, str]:
    return {
        "User-Agent": UA,
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    }


async def _fetch_pan_stoken(bduss: str, cookies: Optional[Dict[str, str]] = None) -> Dict[str, str]:
    """登录后走 passport auth hop（并兜底访问 pan 首页）拿 pan.baidu.com 自己的 STOKEN。

    关键：百度会在 passport 与 pan 域各发一个同名不同值的 STOKEN；网盘接口只认
    pan 域。qrbdusslogin 后必须让网盘「来要」一次 STOKEN（WebSignIn.followUp /
    访问 pan 首页），只守 BDUSS 会显示已登录但网盘接口 errno=-6。

    **405 冷却（复审 P1-2）**：入口若已在冷却期直接返回 {}；auth hop 或任一 pan 首页
    遇到 405/HTML405 时立即记冷却并返回 {}，不再访问第二个 PAN_HOME_URLS、也不再走
    urllib 回退，避免把已触发 WAF 的 pan 接口继续打爆。

    aiohttp 不可用时回退 urllib；urllib 的 CookieJar 按 pan > baidu.com 的域名
    权威度收集，避免同名 STOKEN 随便取一个。返回的 Cookie 可能不含 STOKEN
    （调用方会结合 stokenList/校验结果决定）。
    """
    if _pan_cooldown_remaining() > 0:
        return {}
    params = {
        "return_type": "5",
        "tpl": "netdisk",
        "u": "https://pan.baidu.com/disk/home",
    }
    seed_cookies: Dict[str, str] = {}
    for name, value in (cookies or {}).items():
        key = str(name or "").strip()
        text = str(value or "").strip()
        if not key or not text:
            continue
        # 旧的/只属于 passport 域的同名 STOKEN/PTOKEN 不能喂给 auth hop，
        # 否则它会被当成本次会话的网盘 STOKEN 带回。
        if key.upper() in (_PAN_STOKEN_FAMILY | _PAN_PTOKEN_FAMILY):
            continue
        seed_cookies[key] = text
    if bduss:
        seed_cookies["BDUSS"] = str(bduss)

    def _retry_after(response: Any) -> str:
        try:
            return str(response.headers.get("Retry-After", "") or "")
        except Exception:
            return ""

    partial: Dict[str, str] = {}
    try:
        jar = aiohttp.CookieJar(unsafe=True)
        if seed_cookies:
            jar.update_cookies(seed_cookies)
        connector = aiohttp.TCPConnector(ssl=_ssl_context())
        async with aiohttp.ClientSession(
            timeout=_timeout(12), cookie_jar=jar, connector=connector
        ) as session:
            async with session.get(QR_AUTH_URL, params=params, headers=_auth_hop_headers()) as response:
                auth_status = int(getattr(response, "status", 0) or 0)
                auth_text = await response.text()
            if _is_pan_405_response(auth_status, None, auth_text):
                _note_pan_blocked(_retry_after(response))
                return {}
            result = _pan_cookie_view(jar)
            if _cookie_value(result, "STOKEN"):
                return result
            partial = result
            for home_url in PAN_HOME_URLS:
                if _pan_cooldown_remaining() > 0:
                    return {}
                try:
                    async with session.get(home_url, headers=_pan_home_headers()) as response:
                        home_status = int(getattr(response, "status", 0) or 0)
                        home_text = await response.text()
                    if _is_pan_405_response(home_status, None, home_text):
                        _note_pan_blocked(_retry_after(response))
                        return {}
                except Exception:
                    continue
                result = _pan_cookie_view(jar)
                if _cookie_value(result, "STOKEN"):
                    return result
                if result:
                    partial = result
    except Exception:
        pass

    if _pan_cooldown_remaining() > 0:
        return {}
    try:
        _text, raw_cookies = await asyncio.to_thread(
            _urllib_get_text,
            QR_AUTH_URL,
            params,
            timeout=12,
            cookies=seed_cookies,
            headers=_auth_hop_headers(),
        )
    except Exception as exc:
        if getattr(exc, "code", 0) == 405:
            _note_pan_blocked(
                getattr(exc, "headers", {}).get("Retry-After", "")
                if getattr(exc, "headers", None)
                else ""
            )
            return {}
        return _filter_pan_cookies(partial)
    if _is_pan_405_response(0, None, _text):
        _note_pan_blocked()
        return {}
    allowed = _filter_pan_cookies(raw_cookies)
    if _cookie_value(allowed, "STOKEN"):
        return {**partial, **allowed}
    # urllib auth hop 没给 STOKEN 时，像 mediafans renew_session 一样直接访问 pan 首页。
    home_seed = dict(seed_cookies)
    for key, value in allowed.items():
        if key.upper() not in _PAN_STOKEN_FAMILY:
            home_seed[key] = value
    for home_url in PAN_HOME_URLS:
        if _pan_cooldown_remaining() > 0:
            return {}
        try:
            _home_text, home_raw = await asyncio.to_thread(
                _urllib_get_text,
                home_url,
                None,
                timeout=12,
                cookies=home_seed,
                headers=_pan_home_headers(),
            )
        except Exception as exc:
            if getattr(exc, "code", 0) == 405:
                _note_pan_blocked(
                    getattr(exc, "headers", {}).get("Retry-After", "")
                    if getattr(exc, "headers", None)
                    else ""
                )
                return {}
            continue
        if _is_pan_405_response(0, None, _home_text):
            _note_pan_blocked()
            return {}
        home_allowed = _filter_pan_cookies(home_raw)
        merged = {**partial, **allowed, **home_allowed}
        if _cookie_value(merged, "STOKEN"):
            return merged
        if home_allowed:
            allowed = {**allowed, **home_allowed}
    return _filter_pan_cookies({**partial, **allowed})


class _PanApiTransportError(RuntimeError):
    pass


def _pan_api_headers() -> Dict[str, str]:
    return {
        "User-Agent": PAN_UA,
        "Accept": "application/json, text/plain, */*",
    }


async def _pan_api_get_json(
    url: str,
    params: Optional[Dict[str, Any]],
    cookie_header: str,
    *,
    timeout: float = 8.0,
) -> Tuple[int, Dict[str, Any], str]:
    """带 Cookie 的网盘 GET：返回 (HTTP status, JSON dict, 原始文本)；失败抛 transport。

    ``timeout`` 是**整个调用**（aiohttp 尝试 + 可选 urllib 回退）的总预算，不是每
    次 socket 的预算；aiohttp 超时后不再叠加一次 urllib 超时，避免最坏 2×timeout。
    """
    if _pan_cooldown_remaining() > 0:
        # 冷却期内连 transport 都不发起；调用方应先返回 unavailable/warning。
        raise _PanApiTransportError(PAN_BLOCKED_MESSAGE)
    timeout = max(0.5, float(timeout))
    deadline = time.monotonic() + timeout
    retry_after: Any = ""
    headers = _pan_api_headers()
    if cookie_header:
        headers["Cookie"] = cookie_header
    try:
        remaining = max(0.5, deadline - time.monotonic())
        connector = aiohttp.TCPConnector(ssl=_ssl_context())
        async with aiohttp.ClientSession(timeout=_timeout(remaining), connector=connector) as session:
            async with session.get(url, params=params, headers=headers) as response:
                status = int(getattr(response, "status", 0) or 0)
                try:
                    retry_after = response.headers.get("Retry-After", "")
                except Exception:
                    retry_after = ""
                text = await response.text()
    except Exception as exc:
        remaining = deadline - time.monotonic()
        # aiohttp 已经等到超时 / 预算用完时不再叠加 urllib 回退；只有快速失败
        # （典型是 SteamOS 老 TLS 栈）才值得换 urllib 再试一次。
        if _is_timeout_exception(exc) or remaining < 0.8:
            raise _PanApiTransportError(
                f"{type(exc).__name__}: {_safe_detail(exc, 160)}"
            ) from exc
        # aiohttp TLS 不可用/被代理拦截时回退 urllib（同样带 Cookie 头）。
        try:
            text, _cookies = await asyncio.to_thread(
                _urllib_get_text,
                url,
                params,
                timeout=max(0.5, remaining),
                cookies=_parse_cookie_map(cookie_header),
                headers=headers,
            )
            status = 200
        except urllib.error.HTTPError as http_exc:
            # 400 带 {"errno":-6} 时 urllib 会抛 HTTPError；必须保留状态码/正文供分类。
            try:
                text = http_exc.read().decode("utf-8", "replace")
            except Exception:
                text = ""
            status = int(getattr(http_exc, "code", 0) or 0)
            try:
                retry_after = http_exc.headers.get("Retry-After", "")
            except Exception:
                retry_after = ""
            if not status:
                raise _PanApiTransportError(f"HTTPError: {_safe_detail(http_exc, 160)}") from http_exc
        except Exception as exc2:
            raise _PanApiTransportError(
                f"{type(exc).__name__}: {_safe_detail(exc, 160)}"
            ) from exc2
    payload = _parse_passport_json(text)
    if _is_pan_405_response(status, payload, text):
        # WAF 限流：立刻冷却；本次响应仍按 405 返回给上层转为 unavailable。
        _note_pan_blocked(retry_after)
    return status, payload, text


def _is_timeout_exception(exc: BaseException) -> bool:
    if isinstance(exc, asyncio.TimeoutError):
        return True
    name = type(exc).__name__.lower()
    return "timeout" in name or "timed out" in str(exc).lower()


async def _pan_api_get_json_retry(
    url: str,
    params: Optional[Dict[str, Any]],
    cookie_header: str,
    *,
    timeout: float = PAN_VERIFY_TIMEOUT_SECONDS,
    attempts: int = 2,
) -> Tuple[int, Dict[str, Any], str]:
    """单次短超时重试器；候选 STOKEN 探针固定传 attempts=1（候选间不重试）。"""
    if _pan_cooldown_remaining() > 0:
        raise _PanApiTransportError(PAN_BLOCKED_MESSAGE)
    attempts = max(1, int(attempts or 1))
    last = ""
    for attempt in range(attempts):
        try:
            status, payload, text = await asyncio.wait_for(
                _pan_api_get_json(url, params, cookie_header, timeout=timeout),
                timeout=max(0.5, float(timeout)) + 0.25,
            )
        except _PanApiTransportError as exc:
            last = str(exc)
        except asyncio.TimeoutError:
            last = "百度网盘接口请求超时"
        else:
            if status < 500:
                return status, payload, text
            last = f"HTTP {status}"
        if attempt + 1 < attempts:
            await asyncio.sleep(0.15)
    raise _PanApiTransportError(last or "百度网盘接口暂时不可用")


def _payload_errno(payload: Optional[Mapping[str, Any]]) -> Optional[int]:
    if not isinstance(payload, Mapping) or not payload:
        return None
    for key in ("errno", "error_code", "code"):
        if key in payload:
            try:
                return int(payload[key])
            except Exception:
                continue
    return 0


def _upstream_error_detail(payload: Optional[Mapping[str, Any]]) -> str:
    if not isinstance(payload, Mapping):
        return ""
    for key in ("errmsg", "msg", "show_msg", "message"):
        value = payload.get(key)
        if value:
            detail = _safe_detail(value, 120)
            if detail:
                return detail
    return ""


def _classify_pan_login_error(
    errno: Optional[int], status: int, payload: Optional[Mapping[str, Any]]
) -> Tuple[str, str]:
    """把网盘 API errno 归类成可操作文案（登录失效 vs 风控/账号限制）。"""
    detail = _upstream_error_detail(payload)
    if errno == 0 and status >= 400:
        # 明确收口：HTTP 失败却带 errno=0 的畸形响应不能当 ok。
        return "transport", f"百度网盘接口 HTTP {status}（响应 errno=0 异常），请稍后重试"
    if errno is not None and errno in _PAN_LOGIN_ERRNO_STAGES:
        stage, base = _PAN_LOGIN_ERRNO_STAGES[errno]
        return stage, f"{base}（errno={errno}{'；' + detail if detail else ''}）"
    if errno is None:
        if status >= 400:
            return "transport", f"百度网盘接口暂时不可用（HTTP {status}），请稍后重试"
        return "transport", "百度网盘接口返回异常响应（非 JSON），请稍后重试"
    if errno != 0:
        detail_part = f"：{detail}" if detail else ""
        return "error", f"百度网盘接口返回错误（errno={errno}{detail_part}）"
    return "ok", ""


async def _refresh_pan_stoken(
    bduss: str, cookies: Mapping[str, str], *, timeout: float = 6.0
) -> Dict[str, str]:
    """BDUSS 仍有效时访问 pan 域换一份新的 STOKEN（mediafans renew_session 思路）。"""
    try:
        return await asyncio.wait_for(
            _fetch_pan_stoken(bduss, dict(cookies)), timeout=max(1.0, float(timeout))
        )
    except Exception:
        return {}


async def verify_pan_login(
    cookie: Any,
    *,
    stoken_candidates: Optional[Sequence[str]] = None,
    timeout: float = PAN_VERIFY_TIMEOUT_SECONDS,
    budget: float = PAN_VERIFY_TOTAL_BUDGET_SECONDS,
    check_list: bool = True,
) -> Dict[str, Any]:
    """登录成功后真实验活：uinfo（BDUSS）+ gettemplatevariable（pan STOKEN）+ 可选 list。

    预算控制（复审 P1-3）：
    - 单次短超时默认 3.5s（aiohttp + urllib 回退共享同一个 deadline，不会 2×）；
    - 总预算默认 20s，每个候选按剩余预算公平分配；候选之间不重试；
    - uinfo 失败可重试 1 次；STOKEN 候选逐个单次短超时，-6/未知 errno 继续下一个，
      仅明确风控/账号限制（-20/-7）立即终止；全部候选失败后若拿到过 -6，才访问
      pan 域续一份 STOKEN 再复验（受剩余预算限制）；
    - uinfo 成功 + gettemplatevariable 成功 = 强验活；/api/list 只是补充探针，
      任何失败/超时/预算不足都降级 warning，不推翻强验活结论。
    返回带 ``ok`` 的字典（含 ``cookie``，STOKEN 续期/候选切换后会更新；不用于日志）。
    只做只读 GET，不写 store；错误信息不含 Cookie 值。
    """
    cookies = _parse_cookie_map(cookie)
    checks: List[Dict[str, Any]] = []
    base: Dict[str, Any] = {
        "ok": False,
        "stage": "error",
        "errno": 0,
        "message": "",
        "user": "",
        "vip_type": 0,
        "bdstoken_ok": False,
        "stoken_ok": False,
        "list_ok": False,
        "checks": checks,
        "cookie": _join_cookie_map(cookies),
    }
    budget = max(1.0, float(budget))
    deadline = time.monotonic() + budget

    def _remaining() -> float:
        return max(0.0, deadline - time.monotonic())

    bduss = _cookie_value(cookies, "BDUSS")
    if not bduss:
        checks.append({"id": "bduss", "label": "BDUSS", "status": "fail", "detail": "缺少 BDUSS"})
        base.update({"stage": "login_invalid", "message": "百度登录 Cookie 不完整（缺少 BDUSS），请重新扫码登录"})
        return base
    checks.append({"id": "bduss", "label": "BDUSS", "status": "ok", "detail": "已获取 BDUSS"})
    if _pan_cooldown_remaining() > 0:
        # 冷却期内 health/verify 不发任何请求，直接返回「已保留登录」。
        checks.append(
            {
                "id": "pan_cooldown",
                "label": "网盘接口",
                "status": "warn",
                "detail": f"HTTP405 限流冷却中（约 {int(_pan_cooldown_remaining())}s）",
            }
        )
        base.update({"stage": "unavailable", "transient": True, "message": PAN_BLOCKED_MESSAGE})
        return base
    header = _join_cookie_map(cookies)

    # 1) xpan nas uinfo：证明 BDUSS 真实可调；同时取权威账号名。可短重试 1 次。
    uinfo_timeout = min(float(timeout), max(0.5, _remaining() / PAN_VERIFY_UINFO_ATTEMPTS))
    try:
        status, payload, _text = await _pan_api_get_json_retry(
            PAN_UINFO_URL,
            {"method": "uinfo"},
            header,
            timeout=uinfo_timeout,
            attempts=PAN_VERIFY_UINFO_ATTEMPTS,
        )
    except _PanApiTransportError as exc:
        if _pan_cooldown_remaining() > 0 or str(exc) == PAN_BLOCKED_MESSAGE:
            checks.append({"id": "uinfo", "label": "账号信息", "status": "warn", "detail": "HTTP405 限流冷却"})
            base.update({"stage": "unavailable", "transient": True, "message": PAN_BLOCKED_MESSAGE})
            return base
        checks.append({"id": "uinfo", "label": "账号信息", "status": "fail", "detail": "网络/接口不可用"})
        base.update(
            {
                "stage": "transport",
                "message": f"百度网盘登录态校验暂不可用（{_safe_detail(exc, 160)}），请稍后重试或重新扫码",
            }
        )
        return base
    if _is_pan_405_response(status, payload, _text):
        _note_pan_blocked()
        checks.append({"id": "uinfo", "label": "账号信息", "status": "warn", "detail": "HTTP405 限流"})
        base.update({"stage": "unavailable", "transient": True, "message": PAN_BLOCKED_MESSAGE})
        return base
    errno = _payload_errno(payload)
    if status == 200 and errno == 0:
        user = str(
            payload.get("baidu_name")
            or payload.get("netdisk_name")
            or payload.get("username")
            or ""
        ).strip()
        try:
            vip_type = int(payload.get("vip_type", 0) or 0)
        except Exception:
            vip_type = 0
        checks.append({"id": "uinfo", "label": "账号信息", "status": "ok", "detail": user or "已登录"})
        base.update({"user": user, "vip_type": vip_type})
    else:
        stage, message = _classify_pan_login_error(errno, status, payload)
        checks.append(
            {
                "id": "uinfo",
                "label": "账号信息",
                "status": "fail",
                "detail": message,
            }
        )
        base.update({"stage": stage, "errno": int(errno or 0), "message": message})
        return base

    # 2) gettemplatevariable：只有正确/网盘域 STOKEN 才返回 errno=0 + bdstoken。
    candidates: List[str] = []
    for item in stoken_candidates or []:
        token = _strip_stoken_prefix(item)
        if token and token not in candidates:
            candidates.append(token)
    cookie_token = _cookie_value(cookies, "STOKEN")
    if cookie_token and cookie_token not in candidates:
        candidates.append(cookie_token)

    tmpl_params = {
        "clienttype": "0",
        "app_id": "250528",
        "web": "1",
        "fields": json.dumps(["bdstoken", "username"], ensure_ascii=False),
    }

    async def _try_stoken(token: str, call_timeout: float):
        """返回 (outcome, trial_cookie, errno, payload, http_status)。

        outcome: ok | stoken_invalid(-6) | fatal(明确风控/账号限制) | transport | other。
        only -20/-7 are fatal；-9/2/-1/0+HTTP>=400 等未知/非明确风控 errno 不终止，
        继续尝试下一个候选（复审 P1-3）。
        """
        trial = dict(cookies)
        _set_cookie_value(trial, "STOKEN", token)
        trial_header = _join_cookie_map(trial)
        try:
            tstatus, tpayload, _ttext = await _pan_api_get_json_retry(
                PAN_TEMPLATE_VARS_URL,
                tmpl_params,
                trial_header,
                timeout=call_timeout,
                attempts=1,
            )
        except _PanApiTransportError:
            if _pan_cooldown_remaining() > 0:
                return "blocked", trial, 0, {}, 0
            return "transport", trial, 0, {}, 0
        if _is_pan_405_response(tstatus, tpayload, _ttext):
            _note_pan_blocked()
            return "blocked", trial, 0, tpayload, tstatus
        if tstatus >= 500 or tstatus in (408, 425, 429):
            return "transport", trial, 0, tpayload, tstatus
        terror = _payload_errno(tpayload)
        if tstatus == 200 and terror == 0:
            return "ok", trial, 0, tpayload, tstatus
        if terror == -6:
            return "stoken_invalid", trial, -6, tpayload, tstatus
        if terror in (-20, -7):
            return "fatal", trial, int(terror), tpayload, tstatus
        if terror is None:
            return "transport", trial, 0, tpayload, tstatus
        return "other", trial, int(terror), tpayload, tstatus

    working: Optional[Tuple[Dict[str, str], Dict[str, Any]]] = None
    saw_stoken_invalid = False
    saw_transport = False
    other_failure: Optional[Tuple[Dict[str, str], int, Dict[str, Any], int]] = None
    auth_failure: Optional[Tuple[Dict[str, str], int, Dict[str, Any]]] = None
    for index, token in enumerate(candidates):
        remaining = _remaining()
        if remaining < 0.8:
            saw_transport = True
            break
        left = max(1, len(candidates) - index)
        call_timeout = min(float(timeout), max(0.5, remaining / left))
        outcome, trial, terror, tpayload, tstatus = await _try_stoken(token, call_timeout)
        if outcome == "ok":
            working = (trial, tpayload)
            break
        if outcome == "stoken_invalid":
            saw_stoken_invalid = True
            continue
        if outcome == "fatal":
            auth_failure = (trial, terror, tpayload)
            break
        if outcome == "transport":
            saw_transport = True
            continue
        if outcome == "blocked":
            # HTTP405：已记冷却；立即停止候选探测，返回 unavailable。
            break
        # outcome == "other"：未知/非明确风控 errno，记住后继续试其它候选。
        other_failure = (trial, terror, tpayload, tstatus)

    if (
        working is None
        and auth_failure is None
        and _pan_cooldown_remaining() <= 0
        and (saw_stoken_invalid or not candidates)
    ):
        # 候选全是 -6（或压根没有候选）：BDUSS 还活着就访问 pan 域续一份 STOKEN。
        remaining = _remaining()
        if remaining > 1.2:
            refresh_timeout = min(6.0, max(0.5, remaining - 0.8))
            renewed = await _refresh_pan_stoken(bduss, cookies, timeout=refresh_timeout)
            fresh = _cookie_value(renewed, "STOKEN")
            if fresh and fresh not in candidates:
                candidates.append(fresh)
                trial = dict(cookies)
                for name, value in _filter_pan_cookies(renewed).items():
                    if name.upper() not in _PAN_STOKEN_FAMILY:
                        trial.setdefault(name, value)
                _set_cookie_value(trial, "STOKEN", fresh)
                remaining = _remaining()
                if remaining >= 0.8:
                    try:
                        tstatus, tpayload, _ttext = await _pan_api_get_json_retry(
                            PAN_TEMPLATE_VARS_URL,
                            tmpl_params,
                            _join_cookie_map(trial),
                            timeout=min(float(timeout), remaining),
                            attempts=1,
                        )
                    except _PanApiTransportError:
                        saw_transport = True
                    else:
                        if _is_pan_405_response(tstatus, tpayload, _ttext):
                            _note_pan_blocked()
                            saw_transport = True
                        if tstatus >= 500 or tstatus in (408, 425, 429):
                            saw_transport = True
                        else:
                            terror = _payload_errno(tpayload)
                            if tstatus == 200 and terror == 0:
                                working = (trial, tpayload)
                            elif terror == -6:
                                saw_stoken_invalid = True
                            elif terror in (-20, -7):
                                auth_failure = (trial, int(terror), tpayload)
                            elif terror is None:
                                saw_transport = True
                            else:
                                other_failure = (trial, int(terror), tpayload, tstatus)
                else:
                    saw_transport = True
        else:
            saw_transport = True

    if working is None:
        if _pan_cooldown_remaining() > 0:
            checks.append(
                {"id": "stoken", "label": "网盘 STOKEN", "status": "warn", "detail": "HTTP405 限流冷却中"}
            )
            base.update({"stage": "unavailable", "transient": True, "message": PAN_BLOCKED_MESSAGE})
            return base
        if auth_failure is not None:
            trial, terror, tpayload = auth_failure
            stage, message = _classify_pan_login_error(terror, 200, tpayload)
            checks.append({"id": "stoken", "label": "网盘 STOKEN", "status": "fail", "detail": message})
            base.update(
                {
                    "stage": stage,
                    "errno": int(terror or 0),
                    "message": message,
                    "cookie": _join_cookie_map(trial),
                }
            )
            return base
        if other_failure is not None:
            trial, terror, tpayload, tstatus = other_failure
            stage, message = _classify_pan_login_error(terror, tstatus, tpayload)
            if stage == "ok":
                stage, message = "error", "百度网盘 STOKEN 校验返回异常响应，请稍后重试"
            checks.append({"id": "stoken", "label": "网盘 STOKEN", "status": "fail", "detail": message})
            base.update(
                {
                    "stage": stage,
                    "errno": int(terror or 0),
                    "message": message,
                    "cookie": _join_cookie_map(trial),
                }
            )
            return base
        if saw_transport:
            checks.append({"id": "stoken", "label": "网盘 STOKEN", "status": "warn", "detail": "接口暂时不可用或超时"})
            base.update(
                {
                    "stage": "transport",
                    "message": "百度登录已确认，但校验网盘 STOKEN 时接口暂时不可用或超时，请稍后重试或重新扫码",
                }
            )
            return base
        checks.append(
            {
                "id": "stoken",
                "label": "网盘 STOKEN",
                "status": "fail",
                "detail": "未取得网盘域 STOKEN（passport STOKEN 不可用）",
            }
        )
        base.update(
            {
                "stage": "stoken_invalid",
                "errno": -6,
                "message": "百度登录已确认，但未取得有效的网盘 STOKEN（errno=-6），转存/列表会失败，请重新扫码登录",
            }
        )
        return base

    cookies, tmpl_payload = working
    result = tmpl_payload.get("result") if isinstance(tmpl_payload, dict) else None
    bdstoken = ""
    tmpl_user = ""
    if isinstance(result, dict):
        bdstoken = str(result.get("bdstoken") or "").strip()
        tmpl_user = str(result.get("username") or result.get("displayname") or "").strip()
    checks.append(
        {
            "id": "stoken",
            "label": "网盘 STOKEN",
            "status": "ok",
            "detail": "gettemplatevariable 可用（网盘域 STOKEN 有效）",
        }
    )
    if not base.get("user") and tmpl_user:
        base["user"] = tmpl_user
    base.update(
        {
            "ok": True,
            "stage": "ok",
            "bdstoken_ok": bool(bdstoken),
            "stoken_ok": True,
            "cookie": _join_cookie_map(cookies),
        }
    )

    # 3) /api/list 只读补充探针：必须带 template 拿到的 bdstoken；任何失败仅 warning，
    #    不推翻 uinfo + gettemplatevariable 的强验活结论（复审 P1-4/P1-3）。
    if check_list:
        if not bdstoken:
            checks.append(
                {
                    "id": "list",
                    "label": "文件列表",
                    "status": "warn",
                    "detail": "未取得 bdstoken，跳过列表探针（不影响登录态判定）",
                }
            )
        else:
            list_params = {
                "dir": "/",
                "order": "name",
                "desc": "0",
                "start": "0",
                "limit": "1",
                "web": "1",
                "clienttype": "0",
                "app_id": "250528",
                "bdstoken": bdstoken,
            }
            remaining = _remaining()
            if remaining < 0.5:
                checks.append(
                    {
                        "id": "list",
                        "label": "文件列表",
                        "status": "warn",
                        "detail": "登录态校验预算不足，跳过列表探针（不影响登录态判定）",
                    }
                )
            else:
                try:
                    lstatus, lpayload, _ltext = await _pan_api_get_json_retry(
                        PAN_LIST_URL,
                        list_params,
                        _join_cookie_map(cookies),
                        timeout=min(float(timeout), remaining),
                        attempts=PAN_VERIFY_LIST_ATTEMPTS,
                    )
                except Exception:
                    # list 只是补充探针，任何异常（含超时/解析/未知实现错误）都只 warning。
                    checks.append(
                        {"id": "list", "label": "文件列表", "status": "warn", "detail": "列表接口暂时不可用（不影响登录态判定）"}
                    )
                else:
                    if _is_pan_405_response(lstatus, lpayload, _ltext):
                        _note_pan_blocked()
                        checks.append(
                            {
                                "id": "list",
                                "label": "文件列表",
                                "status": "warn",
                                "detail": PAN_BLOCKED_MESSAGE,
                            }
                        )
                        if base.get("ok"):
                            base["message"] = "百度网盘登录态校验通过"
                            base["checks"] = checks
                        return base
                    lerrno = _payload_errno(lpayload)
                    if lstatus == 200 and lerrno == 0:
                        base["list_ok"] = True
                        checks.append({"id": "list", "label": "文件列表", "status": "ok", "detail": "api/list 可用"})
                    else:
                        _lstage, lmessage = _classify_pan_login_error(lerrno, lstatus, lpayload)
                        checks.append(
                            {
                                "id": "list",
                                "label": "文件列表",
                                "status": "warn",
                                "detail": lmessage or "列表接口返回异常（不影响登录态判定）",
                            }
                        )

    if base.get("ok"):
        base["message"] = "百度网盘登录态校验通过"
        base["checks"] = checks
    return base


async def complete_login(v: str, *, cookies: Optional[Dict[str, str]] = None) -> Dict[str, Any]:
    """用 unicast 返回的 v 换取 BDUSS/STOKEN/PTOKEN；验活非阻塞（默认跳过）。

    关键修复（对照 tvbox-silicon PR #7531 / 现网 qrbdusslogin 样例）：
    - data.session.stoken 是 passport 域 STOKEN（stokenList `pp#...`），
      网盘域是 `stokenList` 里的 `netdisk#...`；旧实现只取 session.stoken 会误用；
    - 有 netdisk# 直接采信并跳过 auth hop；没有才走 auth hop/pan 首页补 STOKEN；
    - Cookie 含 BDUSS + pan STOKEN（+PTOKEN/BAIDUID 等）；只有缺 BDUSS/STOKEN 才抛错；
    - 在线验活默认跳过（FREEDECK_BAIDU_VERIFY=1 才做一次短验活），失败仅 warning，
      返回 verified=False + warning，绝不因 405/transport/未知失败拒绝已确认登录；
    - 兼容只有 BDUSS_BFESS / STOKEN_BFESS 的账号，以及 aiohttp 不可用时的 urllib 回退。
    """
    value = str(v or "").strip()
    if not value:
        raise BaiduQrError("百度登录凭证 v 为空")
    ts = str(int(time.time() * 1000))
    sec = str(int(time.time()))
    params = {
        "v": ts,
        "bduss": value,
        "u": "https://pan.baidu.com/disk/home",
        "loginVersion": "v4",
        "qrcode": "1",
        "tpl": "netdisk",
        "apiver": "v3",
        "tt": ts,
        "traceid": "",
        "time": sec,
        "alg": "v3",
        "callback": f"bd__cbs__{random.randint(100000, 999999)}",
    }
    headers = {"User-Agent": UA, "Referer": "https://pan.baidu.com/"}
    text = ""
    last_error = ""
    login_cookies: Dict[str, str] = {}
    pan_cookies: Dict[str, str] = {}
    attempts = [True]
    for verify in attempts:
        try:
            jar = aiohttp.CookieJar(unsafe=True)
            if cookies:
                jar.update_cookies(cookies)
            connector = aiohttp.TCPConnector(ssl=_ssl_context() if verify else False)
            async with aiohttp.ClientSession(
                timeout=_timeout(16), cookie_jar=jar, connector=connector
            ) as session:
                async with session.get(QR_LOGIN_URL, params=params, headers=headers) as response:
                    text = await response.text()
                    if response.status != 200:
                        last_error = f"HTTP {response.status}: {_safe_detail(text, 200)}"
                        text = ""
                        break
                    login_cookies = {
                        str(cookie.key): str(cookie.value)
                        for cookie in jar
                        if str(getattr(cookie, "key", "") or "").strip()
                    }
                    # 只保留对 pan.baidu.com 生效的 Cookie；passport 专属的
                    # STOKEN/UBI/PASSID 不能拼进后续发往网盘的 Cookie Header。
                    pan_cookies = _pan_cookie_view(jar)
                    break
        except aiohttp.ConnectionTimeoutError as exc:
            raise BaiduQrError("百度登录连接超时（网络不可达），请检查网络后重新扫码") from exc
        except Exception as exc:
            last_error = f"{type(exc).__name__}: {_safe_detail(exc, 200)}"
            if verify and _is_cert_failure(exc):
                if baidu_insecure_tls_enabled():
                    _warn_baidu_insecure_tls("百度扫码登录确认")
                    attempts.append(False)
                    continue
            break
    if not text.strip():
        try:
            text, urllib_cookies = await asyncio.to_thread(
                _urllib_get_text, QR_LOGIN_URL, params, timeout=15, cookies=cookies
            )
            login_cookies = urllib_cookies if isinstance(urllib_cookies, dict) else {}
            pan_cookies = {}
        except Exception as exc:
            detail = last_error or f"{type(exc).__name__}: {_safe_detail(exc, 200)}"
            raise BaiduQrError(f"百度登录网络错误: {_safe_detail(detail, 300)}") from exc
        if not text.strip():
            raise BaiduQrError("百度登录响应为空")
    data = _parse_login_payload(text)
    data_obj = data.get("data") if isinstance(data.get("data"), dict) else {}
    session_data = data_obj.get("session") if isinstance(data_obj.get("session"), dict) else {}
    if not isinstance(session_data, dict):
        session_data = {}
    user = data_obj.get("user") if isinstance(data_obj.get("user"), dict) else {}
    if not isinstance(user, dict):
        user = {}

    bduss = (
        str(session_data.get("bduss", "") or "").strip()
        or str(session_data.get("bduss_bfess", "") or "").strip()
        or _cookie_value(pan_cookies, "BDUSS")
        or _cookie_value(login_cookies, "BDUSS")
    )
    if not bduss:
        message = ""
        if isinstance(data.get("errInfo"), dict):
            message = _safe_detail(data["errInfo"].get("msg", ""), 200)
        if not message:
            message = _safe_detail(data.get("message") or data.get("errmsg") or "", 200)
        errno = data.get("errno", data.get("code", ""))
        raise BaiduQrError(message or f"百度扫码登录未返回 BDUSS（errno={errno}）")

    session_ptoken = str(session_data.get("ptoken", "") or "").strip()
    netdisk_tokens = _netdisk_stokens_from_login(session_data, text)
    if not netdisk_tokens:
        # 兜底：某些响应把 `<stoken>netdisk#...</stoken>` 放在 HTML 片段里。
        netdisk_tokens = _netdisk_stokens_from_login({}, text)
    # 只接受形状正常的 netdisk# 值；明显不是 STOKEN 的短值/占位值直接丢弃。
    netdisk_tokens = [token for token in netdisk_tokens if _is_plausible_pan_stoken(token)]

    seed: Dict[str, str] = {}
    for source in (cookies or {}, login_cookies):
        if not isinstance(source, dict):
            continue
        for name, value in source.items():
            key = str(name or "").strip()
            item = str(value or "").strip()
            if not key or not item:
                continue
            # 旧的/只属于 passport 域的同名 token 不能喂给 auth hop，
            # 否则它会被当成本次会话的 STOKEN 带回。
            if key.upper() in (_PAN_STOKEN_FAMILY | _PAN_PTOKEN_FAMILY):
                continue
            seed[key] = item
    seed["BDUSS"] = bduss

    # 若 stokenList 已给出明确的 netdisk#（网盘域）token，直接采信并跳过 auth hop，
    # 减少登录后的 pan/auth 请求（WAF 405 风险的根源）；没有 netdisk# 时才 auth hop。
    # 复审 P1-1/P1-2：没有 netdisk# 且已在 405 冷却期时，不调用 auth hop（0 pan 请求），
    # 直接走可读的限流失败；也不会退而保存 session.stoken/login Cookie 的裸 passport 值。
    auth_cookies: Dict[str, str] = {}
    if not netdisk_tokens:
        if _pan_cooldown_remaining() > 0:
            raise BaiduQrError(
                "百度接口暂时限流（HTTP405），未取得网盘 STOKEN，请稍后重试扫码"
            )
        try:
            auth_cookies = await asyncio.wait_for(_fetch_pan_stoken(bduss, seed), timeout=8)
        except Exception:
            auth_cookies = {}
        if not isinstance(auth_cookies, dict):
            auth_cookies = {}
        if auth_cookies:
            pan_cookies = {**pan_cookies, **auth_cookies}
            auth_bduss = _cookie_value(auth_cookies, "BDUSS")
            if auth_bduss and auth_bduss != bduss:
                # auth hop/pan 首页可能轮换 BDUSS；采用最新值。
                bduss = auth_bduss
            auth_ptoken = _cookie_value(auth_cookies, "PTOKEN")
            if auth_ptoken:
                session_ptoken = auth_ptoken

    # STOKEN 候选（复审 P1-1 收紧）：**只接受**
    #   1) stokenList 的 netdisk#（上面已做过形状校验）；
    #   2) 本次 auth hop/pan 首页实际下发的 STOKEN（auth_cookies）。
    # 不再把 session.stoken（实测是 pp# passport 值）、qrbdusslogin 的通用
    # .baidu.com Cookie 或登录 Cookie 里的裸 STOKEN 当网盘 STOKEN——默认跳过 verify
    # 时没有机会再验活纠错，保存它们等于制造“显示已登录但每条线又要扫码”。
    candidates: List[str] = []

    def _add_candidate(token: Any) -> None:
        item = _strip_stoken_prefix(token)
        if _is_plausible_pan_stoken(item) and item not in candidates:
            candidates.append(item)

    for token in netdisk_tokens:
        _add_candidate(token)
    if not candidates and auth_cookies:
        _add_candidate(_cookie_value(auth_cookies, "STOKEN"))
    if not candidates:
        if _pan_cooldown_remaining() > 0:
            raise BaiduQrError(
                "百度接口暂时限流（HTTP405），未取得网盘 STOKEN，请稍后重试扫码"
            )
        raise BaiduQrError(
            "百度扫码已确认，但未取得有效的网盘 STOKEN（auth hop 未下发），请稍后重试扫码"
        )

    ptoken = (
        _cookie_value(pan_cookies, "PTOKEN")
        or session_ptoken
        or _cookie_value(login_cookies, "PTOKEN")
        or _cookie_value(cookies, "PTOKEN")
    )

    cookie_map: Dict[str, str] = {"BDUSS": bduss}
    if candidates:
        cookie_map["STOKEN"] = candidates[0]
    if ptoken:
        cookie_map["PTOKEN"] = ptoken
    # 保留扫码会话里的 BAIDUID 等 Cookie，降低后续 share/verify 的风控概率。
    # 顺序：pan/auth 后对 pan 生效的 Cookie（最新）→ 登录响应 → getqrcode 原始
    # Cookie；只补缺不覆盖已解析出的 BDUSS/STOKEN/PTOKEN。
    for source in (pan_cookies, login_cookies, cookies or {}):
        if not isinstance(source, dict):
            continue
        for name, value in source.items():
            key = str(name or "").strip()
            item = str(value or "").strip()
            if key and item and key not in cookie_map:
                cookie_map[key] = item
    for base in ("BDUSS", "STOKEN", "PTOKEN"):
        _sync_cookie_family(cookie_map, base)

    user_account = str(
        user.get("displayName") or user.get("username") or user.get("userId") or ""
    ).strip()
    if not user_account:
        alternate = str(data_obj.get("userName") or data_obj.get("username") or "").strip()
        if alternate and not alternate.startswith(("http://", "https://")):
            user_account = alternate

    # 登录成功不再被在线验活阻塞（WAF 405 会误杀已确认登录）：
    # - 默认不验活（0 个 pan 请求），返回 verified=False + verification_skipped=True；
    # - 仅 FREEDECK_BAIDU_VERIFY=1 时做一次短只读验活（不跑 list），失败只作 warning；
    # - 只有 BDUSS 缺失 / STOKEN 缺失这类硬条件才抛错。
    verified = False
    warning = ""
    verification_skipped = True
    bdstoken_ok = False
    vip_type = 0
    final_user = user_account
    if baidu_login_verify_enabled():
        verification_skipped = False
        if _pan_cooldown_remaining() > 0:
            warning = PAN_BLOCKED_MESSAGE
        else:
            probe: Dict[str, Any] = {}
            try:
                probe = await asyncio.wait_for(
                    verify_pan_login(
                        cookie_map,
                        stoken_candidates=candidates,
                        timeout=PAN_VERIFY_TIMEOUT_SECONDS,
                        budget=min(PAN_VERIFY_TOTAL_BUDGET_SECONDS, 12.0),
                        check_list=False,
                    ),
                    timeout=PAN_VERIFY_OUTER_TIMEOUT_SECONDS,
                )
            except asyncio.TimeoutError:
                warning = "登录态在线校验超时（不影响登录已保存）"
            except Exception as exc:
                warning = f"登录态在线校验失败（不影响登录已保存）：{_safe_detail(exc, 160)}"
            if isinstance(probe, dict) and probe.get("ok"):
                verified = True
                bdstoken_ok = bool(probe.get("bdstoken_ok"))
                try:
                    vip_type = int(probe.get("vip_type") or 0)
                except Exception:
                    vip_type = 0
                final_user = str(probe.get("user") or "").strip() or user_account
                probe_cookie = _parse_cookie_map(probe.get("cookie"))
                if probe_cookie:
                    cookie_map = probe_cookie
            elif not warning:
                warning = str(
                    (probe or {}).get("message") or "百度网盘登录态在线校验未通过（不影响登录已保存）"
                )

    final_bduss = _cookie_value(cookie_map, "BDUSS") or bduss
    if not _cookie_value(cookie_map, "STOKEN"):
        raise BaiduQrError("百度扫码已确认，但未取得有效的网盘 STOKEN，请重新扫码登录")
    return {
        "cookie": _join_cookie_map(cookie_map),
        "BDUSS": final_bduss,
        "user_account": final_user,
        "verified": bool(verified),
        "warning": warning,
        "verification_skipped": bool(verification_skipped),
        "bdstoken_ok": bool(bdstoken_ok),
        "vip_type": int(vip_type),
    }
