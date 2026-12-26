"""百度 Passport 网页扫码登录（BDUSS/Cookie）。"""

from __future__ import annotations

import asyncio
import html
import http.cookiejar
import json
import logging
import os
import re
import ssl
import time
import urllib.request
from typing import Any, Dict, Optional, Tuple
from urllib.parse import urlencode

import aiohttp
from yarl import URL

QRCODE_URL = "https://passport.baidu.com/v2/api/getqrcode"
UNICAST_URL = "https://passport.baidu.com/channel/unicast"
QR_LOGIN_URL = "https://passport.baidu.com/v3/login/main/qrbdusslogin"
UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0 Safari/537.36"
HEADERS = {
    "User-Agent": UA,
    "Accept": "application/json, text/plain, */*",
    "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
    "Referer": "https://passport.baidu.com/",
}

# 上游错误正文可能回显 sign/cookie/token 等登录凭证，进入面板/日志前统一脱敏。
_SENSITIVE_TEXT_RE = re.compile(
    r"(?i)\b(bduss|stoken|ptoken|bdstoken|access_token|refresh_token|client_secret|secret_key|"
    r"session_key|session_secret|cookie|sign|pwd|randsk|sekey)\b(\s*[=:]\s*)([^\s&;，,]+)"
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


def _urllib_fetch(
    url: str,
    params: Optional[Dict[str, Any]] = None,
    *,
    timeout: float = 15.0,
    insecure: bool = False,
    cookies: Optional[Dict[str, str]] = None,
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
    cookies = {cookie.name: cookie.value for cookie in jar}
    return text, cookies


def _urllib_get_text(
    url: str,
    params: Optional[Dict[str, Any]] = None,
    *,
    timeout: float = 15.0,
    cookies: Optional[Dict[str, str]] = None,
) -> Tuple[str, Dict[str, str]]:
    """默认按内置 CA 校验；仅显式开关允许证书失败后不校验重试一次。"""
    try:
        return _urllib_fetch(url, params, timeout=timeout, cookies=cookies)
    except Exception as exc:
        if not _is_cert_failure(exc) or not baidu_insecure_tls_enabled():
            raise
        _warn_baidu_insecure_tls("百度扫码 urllib 回退")
        return _urllib_fetch(url, params, timeout=timeout, insecure=True, cookies=cookies)


def _is_cert_failure(exc: BaseException) -> bool:
    text = str(exc).lower()
    return (
        isinstance(exc, ssl.SSLCertVerificationError)
        or "certificate verify failed" in text
        or "certificate_verify_failed" in text
        or "unable to get local issuer" in text
    )


async def request_qr() -> Dict[str, Any]:
    params = {
        "lp": "pc",
        "qrloginfrom": "pc",
        "apiver": "v3",
        "tpl": "netdisk",
        "tt": str(int(time.time() * 1000)),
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
    data = _parse_jsonish(text)
    if not data:
        raise BaiduQrError(f"百度二维码响应异常: {_safe_detail(text, 300)}")
    if int(data.get("errno", 0) or 0) != 0:
        raise BaiduQrError(_safe_detail(data.get("prompt") or f"百度二维码 errno={data.get('errno')}", 300))
    sign = str(data.get("sign", "") or "").strip()
    imgurl = str(data.get("imgurl", "") or "").strip()
    if not sign:
        raise BaiduQrError("百度二维码缺少 sign")
    if imgurl and not imgurl.startswith(("http://", "https://")):
        imgurl = "https://" + imgurl.lstrip("/")
    return {
        "sign": sign,
        "imgurl": imgurl,
        "prompt": str(data.get("prompt", "") or ""),
        "cookies": cookies,
    }


async def fetch_qr_image(imgurl: str) -> bytes:
    url = str(imgurl or "").strip()
    if not url:
        return b""
    try:
        connector = aiohttp.TCPConnector(ssl=_ssl_context())
        async with aiohttp.ClientSession(timeout=_timeout(12), connector=connector) as session:
            async with session.get(url, headers=HEADERS) as response:
                if response.status != 200:
                    return b""
                return await response.read()
    except Exception as exc:
        if not _is_cert_failure(exc):
            return b""
        if not baidu_insecure_tls_enabled():
            return b""
        _warn_baidu_insecure_tls("百度二维码图片下载")
        try:
            request = urllib.request.Request(url, headers=HEADERS)
            with urllib.request.urlopen(request, timeout=12, context=ssl._create_unverified_context()) as response:
                return response.read()
        except Exception:
            return b""


def parse_qr_poll_payload(text: str) -> Dict[str, Any]:
    """解析 unicast 轮询响应（独立出来便于单测）。

    百度约定：errno=1 未扫码；errno=0 + channel_v(status/v) 表示已扫/已确认；
    其余 errno 只有明确提示"失效/过期"才判 expired，其余按 error 处理，
    避免把风控/临时错误误判成二维码过期而丢掉会话。
    """
    raw = str(text or "").strip()
    if not raw:
        return {"status": "error", "error": "轮询响应为空"}
    data = _parse_jsonish(raw)
    if not data:
        return {"status": "error", "error": f"响应不是 JSON: {_safe_detail(raw, 120)}"}
    try:
        errno = int(data.get("errno", 0) or 0)
    except Exception:
        errno = -1
    prompt = _safe_detail(data.get("prompt", ""), 200)
    if errno == 1:
        return {"status": "waiting"}
    if errno != 0:
        expired_markers = ("失效", "过期", "超时", "expired", "timeout")
        prompt_lower = prompt.lower()
        if errno == 2 or any(marker in prompt_lower for marker in expired_markers):
            return {"status": "expired", "error": prompt or f"errno={errno}"}
        return {"status": "error", "error": prompt or f"百度轮询 errno={errno}"}
    channel_v = data.get("channel_v")
    try:
        payload = json.loads(channel_v) if isinstance(channel_v, str) else (channel_v or {})
    except Exception:
        payload = {}
    if not isinstance(payload, dict):
        payload = {}
    try:
        status = int(payload.get("status", -1))
    except Exception:
        status = -1
    value = str(payload.get("v", "") or "").strip()
    # 先看 status：status=1 是“已扫码未确认”，此时 channel_v 也可能带临时 v，
    # 绝不能提前当 confirmed 去换 BDUSS（会让扫码后直接登录失败）。
    if status == 1:
        return {"status": "scanned"}
    if status == 0:
        return {"status": "confirmed", "v": value} if value else {"status": "waiting"}
    # 兼容没有 status 字段、只返回 v 的历史响应。
    if value:
        return {"status": "confirmed", "v": value}
    return {"status": "waiting"}


async def poll_qr(
    sign: str,
    *,
    timeout: float = 8.0,
    cookies: Optional[Dict[str, str]] = None,
) -> Dict[str, Any]:
    """单次轮询；百度长轮询超时/空 body 视为仍在等待。

    - 读超时（长轮询没消息）→ waiting；
    - TCP 连接超时 → error（网络不可达，不能一直显示"等待扫码"）；
    - aiohttp 整体不可用时回退 urllib，并复用 getqrcode 的 cookie。
    """
    params = {
        "channel_id": str(sign or "").strip(),
        "tpl": "netdisk",
        "apiver": "v3",
        "tt": str(int(time.time() * 1000)),
        "_": str(int(time.time() * 1000)),
    }
    headers = {"User-Agent": UA, "Referer": "https://passport.baidu.com/"}
    text = ""
    last_error = ""
    login_cookies: Dict[str, str] = {}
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
                    if response.status >= 400:
                        last_error = f"百度轮询 HTTP {response.status}: {_safe_detail(text, 200)}"
                        text = ""
                        break
                    if not text.strip():
                        return {"status": "waiting"}
                    break
        except aiohttp.ConnectionTimeoutError:
            # TCP 连接超时是网络不可达，不是"还没扫码"：不要反复显示等待。
            return {"status": "error", "error": "连接 passport.baidu.com 超时（网络不可达）"}
        except asyncio.TimeoutError:
            # 长轮询读超时属于正常等待。
            return {"status": "waiting"}
        except Exception as exc:
            last_error = f"{type(exc).__name__}: {_safe_detail(exc, 200)}"
            if "timeout" in str(exc).lower():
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
        except Exception as exc:
            detail = last_error or f"{type(exc).__name__}: {_safe_detail(exc, 200)}"
            return {"status": "error", "error": _safe_detail(detail, 300)}
        if not text.strip():
            return {"status": "waiting"}
    return parse_qr_poll_payload(text)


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


async def _fetch_pan_stoken(bduss: str, cookies: Optional[Dict[str, str]] = None) -> Dict[str, str]:
    """登录后走 passport auth hop，拿 pan.baidu.com 自己的 STOKEN。

    aiohttp 不可用（SteamOS/proot 老 TLS 栈）时回退 urllib；回退没有域名
    过滤能力，但 auth hop 下发的 STOKEN/PTOKEN 仍可用于拼 Cookie Header。
    """
    params = {
        "return_type": "5",
        "tpl": "netdisk",
        "u": "https://pan.baidu.com/disk/home",
    }
    seed_cookies: Dict[str, str] = {}
    for name, value in (cookies or {}).items():
        key = str(name or "").strip()
        text = str(value or "").strip()
        if key and text:
            seed_cookies[key] = text
    if bduss:
        seed_cookies["BDUSS"] = str(bduss)
    try:
        jar = aiohttp.CookieJar(unsafe=True)
        if seed_cookies:
            jar.update_cookies(seed_cookies)
        connector = aiohttp.TCPConnector(ssl=_ssl_context())
        async with aiohttp.ClientSession(
            timeout=_timeout(15), cookie_jar=jar, connector=connector
        ) as session:
            async with session.get(
                "https://passport.baidu.com/v3/login/api/auth/",
                params=params,
                headers={"User-Agent": UA, "Referer": "https://pan.baidu.com/"},
            ) as response:
                await response.text()
            pan_cookies = jar.filter_cookies(URL("https://pan.baidu.com/"))
            result = {
                str(key): str(getattr(morsel, "value", "") or "")
                for key, morsel in pan_cookies.items()
                if str(key or "").strip() and str(getattr(morsel, "value", "") or "").strip()
            }
            if result.get("STOKEN"):
                return result
    except Exception:
        pass
    try:
        _text, raw_cookies = await asyncio.to_thread(
            _urllib_get_text,
            "https://passport.baidu.com/v3/login/api/auth/",
            params,
            timeout=15,
            cookies=seed_cookies,
        )
    except Exception:
        return {}
    return {
        str(key): str(value)
        for key, value in (raw_cookies or {}).items()
        if str(key or "").strip()
        and str(value or "").strip()
        and str(key).upper() in {"STOKEN", "PTOKEN", "STOKEN_BFESS", "BAIDUID", "BAIDUID_BFESS", "BDUSS"}
    }


async def complete_login(v: str, *, cookies: Optional[Dict[str, str]] = None) -> Dict[str, Any]:
    """用 unicast 返回的 v 换取 BDUSS/STOKEN/PTOKEN。

    aiohttp 不可用（SteamOS/proot 老 TLS 栈）时回退到 urllib，并带上
    getqrcode 下发的 cookie，保证换登录态与二维码是同一会话。
    """
    value = str(v or "").strip()
    if not value:
        raise BaiduQrError("百度登录凭证 v 为空")
    ts = str(int(time.time() * 1000))
    params = {
        "v": ts,
        "bduss": value,
        "u": "https://pan.baidu.com/disk/home",
        "loginVersion": "v4",
        "qrcode": "1",
        "tpl": "netdisk",
        "apiver": "v3",
        "tt": ts,
    }
    headers = {"User-Agent": UA, "Referer": "https://passport.baidu.com/"}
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
                    try:
                        # 只保留对 pan.baidu.com 生效的 Cookie；passport 专属的
                        # STOKEN/UBI/PASSID 不能拼进后续发往网盘的 Cookie Header。
                        pan_view = jar.filter_cookies(URL("https://pan.baidu.com/"))
                    except Exception:
                        pan_view = {}
                    pan_cookies = {
                        str(key): str(getattr(morsel, "value", "") or "")
                        for key, morsel in pan_view.items()
                        if str(key or "").strip()
                        and str(getattr(morsel, "value", "") or "").strip()
                    }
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
    session_data = data.get("data", {}).get("session") if isinstance(data.get("data"), dict) else {}
    if not isinstance(session_data, dict):
        session_data = {}
    bduss = (
        str(session_data.get("bduss", "") or "").strip()
        or str(pan_cookies.get("BDUSS", "") or "").strip()
        or str(login_cookies.get("BDUSS", "") or "").strip()
    )
    session_stoken = str(session_data.get("stoken", "") or "").strip()
    session_ptoken = str(session_data.get("ptoken", "") or "").strip()
    # 优先使用响应 JSON 里的 stoken；Cookie 只在确认对 pan.baidu.com 生效时
    # 才采信。仅拿到 passport 域的 STOKEN 时不能跳过 auth hop。
    stoken = session_stoken or str(pan_cookies.get("STOKEN", "") or "").strip()
    ptoken = session_ptoken or str(pan_cookies.get("PTOKEN", "") or "").strip()
    if not bduss:
        message = ""
        if isinstance(data.get("errInfo"), dict):
            message = _safe_detail(data["errInfo"].get("msg", ""), 200)
        if not message:
            message = _safe_detail(data.get("message") or data.get("errmsg") or "", 200)
        errno = data.get("errno", data.get("code", ""))
        raise BaiduQrError(message or f"百度扫码登录未返回 BDUSS（errno={errno}）")
    auth_cookies: Dict[str, str] = {}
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
            if key.upper() in {"STOKEN", "PTOKEN"}:
                continue
            seed[key] = item
    seed["BDUSS"] = bduss
    # qrbdusslogin 的 data.session.stoken / Set-Cookie 不保证是 pan.baidu.com
    # 域的 STOKEN（Go 客户端也总是在登录后再走一次 passport auth hop）。因此
    # 始终尝试 auth hop，拿到 pan 域 STOKEN 时优先采用；失败再回退到 JSON/Cookie。
    try:
        # 控制登录总耗时：前端单次 poll 超时 15s，auth hop 不能无限拖住。
        auth_cookies = await asyncio.wait_for(_fetch_pan_stoken(bduss, seed), timeout=8)
    except Exception:
        auth_cookies = {}
    if auth_cookies:
        pan_cookies = {**pan_cookies, **auth_cookies}
        auth_stoken = str(pan_cookies.get("STOKEN", "") or "").strip()
        auth_ptoken = str(pan_cookies.get("PTOKEN", "") or "").strip()
        if auth_stoken:
            stoken = auth_stoken
        if auth_ptoken:
            ptoken = auth_ptoken
    if not stoken:
        # auth hop 失败时保留旧行为兜底（例如 Set-Cookie 里带的是 .baidu.com 的 STOKEN，
        # urllib 回退无法做域名过滤）。
        stoken = (
            str(pan_cookies.get("STOKEN", "") or "").strip()
            or str(login_cookies.get("STOKEN", "") or "").strip()
        )
    if not ptoken:
        ptoken = (
            str(pan_cookies.get("PTOKEN", "") or "").strip()
            or str(login_cookies.get("PTOKEN", "") or "").strip()
        )
    cookie_map: Dict[str, str] = {"BDUSS": bduss}
    if stoken:
        cookie_map["STOKEN"] = stoken
    if ptoken:
        cookie_map["PTOKEN"] = ptoken
    # 保留扫码会话里的 BAIDUID 等 Cookie，降低后续 share/verify 的风控概率。
    # 顺序：登录/auth 后对 pan 生效的 Cookie（最新）→ 登录响应 → getqrcode
    # 原始 Cookie；只补缺不覆盖已解析出的 BDUSS/STOKEN/PTOKEN。
    for source in (pan_cookies, login_cookies, cookies or {}):
        if not isinstance(source, dict):
            continue
        for name, value in source.items():
            key = str(name or "").strip()
            item = str(value or "").strip()
            if key and item and key not in cookie_map:
                cookie_map[key] = item
    user = data.get("data", {}).get("user") if isinstance(data.get("data"), dict) else {}
    if not isinstance(user, dict):
        user = {}
    return {
        "cookie": "; ".join(f"{key}={value}" for key, value in cookie_map.items()),
        "BDUSS": bduss,
        "user_account": str(user.get("displayName") or user.get("username") or user.get("userId") or "").strip(),
    }
