# baidu_client.py - 百度网盘分享解析与直链获取
#
# Phase 1: 仅供 Freedeck “自定义源导入”使用（分享解析 + 直链下载）。

from __future__ import annotations

import json
import asyncio
import os
import re
import ssl
import time
from typing import Any, Dict, List, Optional, Tuple
from urllib import error as urllib_error
from urllib import request as urllib_request
from urllib.parse import parse_qs, unquote, urlencode, urlparse

import aiohttp
from yarl import URL

from tianyi_client import ResolvedFile, ResolvedShare


class BaiduApiError(RuntimeError):
    """百度网盘相关异常。"""

    def __init__(self, message: str, *, diagnostics: Optional[Dict[str, Any]] = None):
        super().__init__(message)
        self.diagnostics = diagnostics or {}


def is_baidu_web_auth_error(exc: BaseException) -> bool:
    if not isinstance(exc, BaiduApiError):
        return False
    diagnostics = getattr(exc, "diagnostics", {}) or {}
    stage = str(diagnostics.get("stage", "") or "").strip().lower()
    if stage == "login":
        return True
    payload = diagnostics.get("payload") if isinstance(diagnostics, dict) else None
    errno = 0
    if isinstance(payload, dict):
        try:
            errno = int(payload.get("errno", payload.get("error_code", 0)) or 0)
        except Exception:
            errno = 0
    message = str(exc or "").strip().lower()
    if errno == -6 and stage in {"gettemplatevariable", "transfer", "filemetas", "dlink_redirect"}:
        return True
    return "缺少 bduss" in message.lower()


_UA = (
    # 说明：Baidu 部分接口会对含 AppleWebKit/Chrome 的 UA 做更严格的校验（缺少 sec-ch-ua 等头会返回 405）。
    # 这里使用更“朴素”的 UA，避免触发 405。
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64)"
)

BAIDU_CLIENT_REV = "2026-03-06.5"

_CA_CANDIDATE_FILES = (
    "/etc/ssl/certs/ca-certificates.crt",
    "/etc/pki/tls/certs/ca-bundle.crt",
    "/etc/ssl/cert.pem",
    "/etc/openssl/certs/ca-certificates.crt",
)


def _build_ssl_context() -> Tuple[ssl.SSLContext, Dict[str, Any]]:
    """为百度相关请求构建 TLS 上下文（显式指定 CA bundle，兼容 Decky Python）。"""
    diagnostics: Dict[str, Any] = {
        "mode": "verify",
        "selected_ca_file": "",
        "candidate_ca_files": [],
        "candidate_errors": [],
    }

    env_cert_file = str(os.environ.get("SSL_CERT_FILE", "") or "").strip()
    candidates: List[str] = [os.path.join(os.path.dirname(os.path.realpath(__file__)), "cacert.pem")]
    if env_cert_file:
        candidates.append(env_cert_file)
    candidates.extend(list(_CA_CANDIDATE_FILES))

    try:
        import certifi  # type: ignore

        certifi_path = str(certifi.where() or "").strip()
        if certifi_path:
            candidates.append(certifi_path)
    except Exception:
        pass

    dedup_candidates: List[str] = []
    seen = set()
    for raw in candidates:
        path = os.path.realpath(os.path.expanduser(str(raw).strip()))
        if not path or path in seen:
            continue
        seen.add(path)
        dedup_candidates.append(path)

    diagnostics["candidate_ca_files"] = dedup_candidates
    for path in dedup_candidates:
        if not os.path.isfile(path):
            continue
        try:
            # 注意：直接使用 create_default_context(cafile=...) 在部分环境会触发
            # Baidu 侧 405（疑似 WAF/TLS 指纹相关）。改为先创建默认上下文再 load_verify_locations，
            # 兼顾证书可用性与兼容性。
            context = ssl.create_default_context()
            context.load_verify_locations(cafile=path)
            diagnostics["selected_ca_file"] = path
            return context, diagnostics
        except Exception as exc:
            diagnostics["candidate_errors"].append({"path": path, "error": str(exc)})

    context = ssl.create_default_context()
    diagnostics["selected_ca_file"] = "system_default"

    # 仅用于紧急排障，默认不关闭校验。
    insecure_flag = str(os.environ.get("FREEDECK_BAIDU_INSECURE_TLS", "") or "").strip().lower()
    if insecure_flag in {"1", "true", "yes"}:
        context.check_hostname = False
        context.verify_mode = ssl.CERT_NONE
        diagnostics["mode"] = "insecure"
        diagnostics["selected_ca_file"] = "insecure_env_override"

    return context, diagnostics


def _extract_pwd_from_url(share_url: str) -> str:
    try:
        parsed = urlparse(str(share_url or "").strip())
        query = parse_qs(parsed.query or "")
        pwd = query.get("pwd") or query.get("password") or []
        return str(pwd[0] if pwd else "").strip()
    except Exception:
        return ""


def _extract_surl_from_url(share_url: str) -> str:
    url = str(share_url or "").strip()
    if not url:
        return ""
    try:
        parsed = urlparse(url)
    except Exception:
        return ""
    query = parse_qs(parsed.query or "")
    surl_list = query.get("surl") or []
    if surl_list:
        return str(surl_list[0] or "").strip()
    path = str(parsed.path or "")
    if "/s/" in path:
        code = path.split("/s/", 1)[1].split("/", 1)[0]
        code = code.split("?", 1)[0].strip()
        if code.startswith("1") and len(code) > 1:
            return code[1:]
        return code
    return ""


def _parse_cookie_header(cookie: str) -> Dict[str, str]:
    kv: Dict[str, str] = {}
    for part in str(cookie or "").split(";"):
        if "=" not in part:
            continue
        name, value = part.split("=", 1)
        name = name.strip()
        value = value.strip()
        if not name or not value:
            continue
        kv[name] = value
    return kv


_URL_TRAIL_STRIP_RE = re.compile(r"[)\]】】>＞,，。;；!！?？]+$")


def _sanitize_share_url(raw: str) -> str:
    """从用户粘贴文本中提取可用的百度分享链接。"""
    text = str(raw or "").strip()
    if not text:
        return ""

    def _clean(value: str) -> str:
        value = str(value or "").strip()
        while True:
            new_value = _URL_TRAIL_STRIP_RE.sub("", value).strip()
            if new_value == value:
                break
            value = new_value
        return value

    # 优先提取 https?:// 开头的链接（允许文本中夹杂提取码等信息）。
    for match in re.finditer(r"https?://[^\s]+", text, flags=re.IGNORECASE):
        candidate = _clean(match.group(0))
        lower_candidate = candidate.lower()
        if "pan.baidu.com" in lower_candidate:
            idx2 = lower_candidate.rfind("pan.baidu.com")
            if idx2 >= 0:
                tail2 = _clean(candidate[idx2:])
                if tail2.lower().startswith("pan.baidu.com"):
                    candidate = "https://" + tail2
        try:
            host = str(urlparse(candidate).hostname or "").lower()
        except Exception:
            host = ""
        if host and (host.endswith(".baidu.com") or host == "baidu.com"):
            return candidate

    # 其次尝试提取 pan.baidu.com/xxx 形式的子串。
    m = re.search(r"(?i)(?:www\.|m\.)?pan\.baidu\.com/[^\s]+", text)
    if m:
        return _clean("https://" + m.group(0))

    # 修复类似 "pan.baidu.cpan.baidu.com/..." 的拼接错误：抓取最后一次出现的 pan.baidu.com/
    idx = text.lower().rfind("pan.baidu.com/")
    if idx >= 0:
        tail = _clean(text[idx:])
        return "https://" + tail if not tail.startswith("http") else tail

    return _clean(text)


def _extract_pwd_from_text(text: str) -> str:
    """从粘贴文本中尝试提取提取码/访问码。"""
    raw = str(text or "")
    for pattern in (
        r"(?:提取码|访问码|密码|口令)\s*[:：]?\s*([A-Za-z0-9]{4,8})",
        r"(?:提取码|访问码|密码|口令)\s+([A-Za-z0-9]{4,8})",
    ):
        m = re.search(pattern, raw, flags=re.IGNORECASE)
        if m:
            return str(m.group(1) or "").strip()
    return ""


def _extract_int_field(html: str, key: str) -> int:
    text = str(html or "")
    for pattern in (
        rf"['\"]{re.escape(key)}['\"]\s*:\s*['\"]?(\d+)['\"]?",
        rf"\b{re.escape(key)}\b\s*:\s*['\"]?(\d+)['\"]?",
    ):
        m = re.search(pattern, text)
        if m:
            try:
                return int(m.group(1))
            except Exception:
                continue
    return 0


def _extract_str_field(html: str, key: str) -> str:
    text = str(html or "")
    for pattern in (
        rf"['\"]{re.escape(key)}['\"]\s*:\s*['\"]([^'\"]+)['\"]",
        rf"\b{re.escape(key)}\s*:\s*['\"]([^'\"]+)['\"]",
    ):
        m = re.search(pattern, text)
        if m:
            return str(m.group(1) or "").strip()
    return ""


def _has_bduss(cookie_dict: Dict[str, str]) -> bool:
    """兼容 BDUSS / BDUSS_BFESS 等多种 cookie 名称。"""
    for name in cookie_dict.keys():
        if str(name).startswith("BDUSS"):
            return True
    return False


_BAIDU_TOKEN_ERRNO_HINTS = {
    -6: "百度网盘登录已失效，请重新扫码登录百度网盘",
    -7: "百度网盘账号被限制，请检查账号状态后重试",
    -9: "百度网盘登录已失效，请重新扫码登录百度网盘",
    -20: "百度网盘要求安全验证，请重新扫码登录百度网盘",
    2: "百度网盘参数错误，可能是 Cookie 不完整，请重新扫码登录",
}


def _baidu_token_error_hint(errno: int) -> str:
    return _BAIDU_TOKEN_ERRNO_HINTS.get(int(errno), f"百度网盘接口返回未知错误（errno={int(errno)}）")


def _baidu_error_detail(errno: int, show_msg: str = "") -> str:
    """拼装网盘接口错误：保留上游提示，并为常见登录/风控 errno 追加上下文提示。"""
    message = str(show_msg or "").strip()
    hint = _BAIDU_TOKEN_ERRNO_HINTS.get(int(errno))
    if message and hint and message != hint:
        return f"{message}；{hint}"
    return message or hint or "unknown"


def _baidu_login_failure(errno: int, show_msg: str = "") -> Tuple[str, str]:
    """登录健康检查的失效/风控分类，避免把风控或 Cookie 不完整都说成「登录已失效」。"""
    errno = int(errno or 0)
    message = str(show_msg or "").strip()[:160]
    detail = f"：{message}" if message else ""
    if errno == -20:
        return "risk_control", f"百度网盘要求安全验证（风控 errno=-20{detail}），请稍后重试或重新扫码登录"
    if errno == -7:
        return "account_restricted", f"百度账号被限制（errno=-7{detail}），请检查账号状态后重试"
    if errno in (-6, -9):
        return "login_invalid", f"百度登录已失效（errno={errno}{detail}），请重新扫码登录"
    if errno in (-4, 2):
        return "login_invalid", f"百度登录 Cookie 不完整或已失效（errno={errno}{detail}），请重新扫码登录"
    return "login_invalid", _baidu_error_detail(errno, message)


def _extract_bdstoken_from_html(text: str) -> str:
    """从 pan 首页 HTML / 内嵌 JSON 中兜底提取 bdstoken。"""
    raw = str(text or "")
    for pattern in (
        r'"bdstoken"\s*:\s*"([^"]+)"',
        r"'bdstoken'\s*:\s*'([^']+)'",
        r'\bbdstoken\s*=\s*"([^"]+)"',
    ):
        match = re.search(pattern, raw)
        if match:
            token = str(match.group(1) or "").strip()
            if token:
                return token
    return ""


_PAN_HOME_PAGES = ("https://pan.baidu.com/disk/main", "https://pan.baidu.com/disk/home")


async def _fetch_bdstoken_from_home_pages(
    session: aiohttp.ClientSession,
    *,
    headers: Optional[Dict[str, str]] = None,
) -> str:
    """从 pan 首页 HTML 兜底提取 bdstoken。

    `/disk/home` 在无有效登录态/页面改版时会 302 到登录页并返回 405（实测），
    当前可用的首页是 `/disk/main`（实测 200 且包含 bdstoken 字段）；两个都试，
    只有 2xx 且确实解析到非空 token 才采用。
    """
    # 405 冷却期（与 baidu_qr 共享 _PAN_BLOCKED_UNTIL）：不再访问 pan 首页；
    # 遇到 405/HTML405 立即记冷却并停止，不再试第二个首页。
    try:
        from baidu_qr import (
            is_pan_405_response as _is_pan_405,
            note_pan_blocked as _note_blocked,
            pan_cooldown_remaining as _cooldown_left,
        )
    except Exception:  # pragma: no cover - baidu_qr 未打包时降级为不冷却
        def _cooldown_left() -> float:
            return 0.0

        def _note_blocked(retry_after: Any = None) -> float:
            return 0.0

        def _is_pan_405(status: Any, payload: Any = None, text: Any = "") -> bool:
            try:
                code = int(status or 0)
            except Exception:
                code = 0
            return code == 405 or ("<html" in str(text or "").lower() and "405" in str(text or ""))

    if float(_cooldown_left() or 0.0) > 0:
        return ""
    merged_headers = {
        "User-Agent": _UA,
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
        "Referer": "https://pan.baidu.com/",
    }
    for name, value in (headers or {}).items():
        if str(name or "").strip() and str(value or "").strip():
            merged_headers[str(name)] = str(value)
    saw_405 = False
    last_retry_after = ""
    for url in _PAN_HOME_PAGES:
        try:
            async with session.get(url, headers=merged_headers) as response:
                status = int(getattr(response, "status", 0) or 0)
                page_text = await response.text()
                retry_after = ""
                try:
                    retry_after = response.headers.get("Retry-After", "")
                except Exception:
                    retry_after = ""
        except Exception:
            continue
        if _is_pan_405(status, None, page_text):
            # 保留旧的 /disk/main 405 → /disk/home 兜底（登录页也可能 405）；
            # 只有两页都没拿到 token 且确实遇过 405，才记冷却。
            saw_405 = True
            last_retry_after = retry_after or last_retry_after
            continue
        if status >= 400:
            continue
        token = _extract_bdstoken_from_html(page_text)
        if token:
            return token
    if saw_405:
        _note_blocked(last_retry_after)
    return ""


async def _share_verify(
    session: aiohttp.ClientSession,
    *,
    share_url: str,
    surl: str,
    pwd: str,
    ssl_context: Optional[ssl.SSLContext] = None,
) -> Dict[str, Any]:
    params = {
        "surl": surl,
        "t": str(int(time.time() * 1000)),
        "channel": "chunlei",
        "clienttype": "0",
        "web": "1",
    }
    headers = {
        "Referer": share_url,
        "Origin": "https://pan.baidu.com",
        "X-Requested-With": "XMLHttpRequest",
        "Accept": "application/json, text/plain, */*",
        "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
    }
    async with session.post(
        "https://pan.baidu.com/share/verify",
        params=params,
        data={"pwd": pwd, "vcode": "", "vcode_str": ""},
        headers=headers,
    ) as resp:
        status = int(resp.status)
        if status == 405:
            def _run() -> Dict[str, Any]:
                request_url = "https://pan.baidu.com/share/verify?" + urlencode(params, doseq=True)
                payload_data = urlencode({"pwd": pwd, "vcode": "", "vcode_str": ""}, doseq=True).encode("utf-8")
                request = urllib_request.Request(request_url, data=payload_data, method="POST")
                request.add_header("User-Agent", _UA)
                request.add_header("Referer", str(share_url or "").strip())
                request.add_header("Origin", "https://pan.baidu.com")
                request.add_header("X-Requested-With", "XMLHttpRequest")
                request.add_header("Accept", "application/json, text/plain, */*")
                request.add_header("Accept-Language", "zh-CN,zh;q=0.9,en;q=0.8")
                try:
                    cookie_view = session.cookie_jar.filter_cookies(URL("https://pan.baidu.com/"))
                    cookie_text = "; ".join(
                        f"{key}={morsel.value}"
                        for key, morsel in cookie_view.items()
                        if str(key or "").strip() and str(getattr(morsel, "value", "") or "").strip()
                    )
                except Exception:
                    cookie_text = ""
                if cookie_text:
                    request.add_header("Cookie", cookie_text)
                try:
                    with urllib_request.urlopen(request, timeout=20, context=ssl_context) as urllib_resp:
                        text = urllib_resp.read().decode("utf-8", errors="ignore")
                except urllib_error.HTTPError as exc:
                    text = exc.read().decode("utf-8", errors="ignore")
                    raise BaiduApiError(
                        f"百度网盘验证失败：HTTP {int(getattr(exc, 'code', 0) or 0)}",
                        diagnostics={
                            "stage": "share_verify",
                            "status": int(getattr(exc, "code", 0) or 0),
                            "url": request_url,
                            "body_head": text[:200],
                            "transport": "urllib",
                        },
                    ) from exc
                try:
                    payload = json.loads(text or "{}")
                except Exception as exc:
                    raise BaiduApiError(
                        f"百度网盘验证返回解析失败：{exc}",
                        diagnostics={"stage": "share_verify", "status": 200, "url": request_url, "body_head": text[:200], "transport": "urllib"},
                    ) from exc
                return payload if isinstance(payload, dict) else {}

            return await asyncio.to_thread(_run)
        if status >= 400:
            body = await resp.text()
            raise BaiduApiError(
                f"百度网盘验证失败：HTTP {status}",
                diagnostics={"stage": "share_verify", "status": status, "url": str(resp.url), "body_head": body[:200]},
            )
        try:
            payload = await resp.json(content_type=None)
        except Exception as exc:
            body = await resp.text()
            raise BaiduApiError(
                f"百度网盘验证返回解析失败：{exc}",
                diagnostics={"stage": "share_verify", "status": status, "url": str(resp.url), "body_head": body[:200]},
            ) from exc
    return payload if isinstance(payload, dict) else {}


async def _share_list(
    session: aiohttp.ClientSession,
    *,
    share_url: str,
    share_id: int,
    uk: int,
    page: int = 1,
    num: int = 200,
    dir_path: str = "",
    sekey: str = "",
    ssl_context: Optional[ssl.SSLContext] = None,
) -> Dict[str, Any]:
    dir_text = str(dir_path or "").strip()
    sekey_text = str(sekey or "").strip()
    params = {
        "shareid": str(int(share_id)),
        "uk": str(int(uk)),
        "page": str(int(page)),
        "num": str(int(num)),
        "dir": dir_text,
        # 重要：当前百度接口要求根目录列表必须携带 root=1，否则会返回 errno=2（啊哦，链接出错了）。
        "root": "1" if not dir_text else "0",
        "order": "time",
        "desc": "1",
        "channel": "chunlei",
        "clienttype": "0",
        "web": "1",
        "t": str(int(time.time() * 1000)),
    }
    if sekey_text:
        params["sekey"] = sekey_text
    headers = {
        "Referer": share_url,
        "X-Requested-With": "XMLHttpRequest",
        "Accept": "application/json, text/plain, */*",
        "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
    }
    async with session.get("https://pan.baidu.com/share/list", params=params, headers=headers) as resp:
        status = int(resp.status)
        if status == 405:
            def _run() -> Dict[str, Any]:
                request_url = "https://pan.baidu.com/share/list?" + urlencode(params, doseq=True)
                request = urllib_request.Request(request_url, method="GET")
                request.add_header("User-Agent", _UA)
                request.add_header("Referer", str(share_url or "").strip())
                request.add_header("X-Requested-With", "XMLHttpRequest")
                request.add_header("Accept", "application/json, text/plain, */*")
                request.add_header("Accept-Language", "zh-CN,zh;q=0.9,en;q=0.8")
                try:
                    cookie_view = session.cookie_jar.filter_cookies(URL("https://pan.baidu.com/"))
                    cookie_text = "; ".join(
                        f"{key}={morsel.value}"
                        for key, morsel in cookie_view.items()
                        if str(key or "").strip() and str(getattr(morsel, "value", "") or "").strip()
                    )
                except Exception:
                    cookie_text = ""
                if cookie_text:
                    request.add_header("Cookie", cookie_text)
                try:
                    with urllib_request.urlopen(request, timeout=20, context=ssl_context) as urllib_resp:
                        text = urllib_resp.read().decode("utf-8", errors="ignore")
                except urllib_error.HTTPError as exc:
                    text = exc.read().decode("utf-8", errors="ignore")
                    raise BaiduApiError(
                        f"百度网盘列表请求失败：HTTP {int(getattr(exc, 'code', 0) or 0)}",
                        diagnostics={
                            "stage": "share_list",
                            "status": int(getattr(exc, "code", 0) or 0),
                            "url": request_url,
                            "body_head": text[:200],
                            "transport": "urllib",
                        },
                    ) from exc
                try:
                    payload = json.loads(text or "{}")
                except Exception as exc:
                    raise BaiduApiError(
                        f"百度网盘列表返回解析失败：{exc}",
                        diagnostics={"stage": "share_list", "status": 200, "url": request_url, "body_head": text[:200], "transport": "urllib"},
                    ) from exc
                return payload if isinstance(payload, dict) else {}

            return await asyncio.to_thread(_run)
        if status >= 400:
            body = await resp.text()
            raise BaiduApiError(
                f"百度网盘列表请求失败：HTTP {status}",
                diagnostics={"stage": "share_list", "status": status, "url": str(resp.url), "body_head": body[:200]},
            )
        try:
            payload = await resp.json(content_type=None)
        except Exception as exc:
            body = await resp.text()
            raise BaiduApiError(
                f"百度网盘列表返回解析失败：{exc}",
                diagnostics={"stage": "share_list", "status": status, "url": str(resp.url), "body_head": body[:200]},
            ) from exc
    return payload if isinstance(payload, dict) else {}


def _is_truthy_flag(value: Any) -> bool:
    """将百度接口的 isdir 等字段规范化为 bool。"""
    if value is None:
        return False
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        try:
            return int(value) != 0
        except Exception:
            return False
    text = str(value).strip().lower()
    return text in {"1", "true", "yes", "y", "on"}


async def resolve_baidu_share(share_url: str, cookie: str) -> Tuple[ResolvedShare, Dict[str, Any]]:
    """解析百度网盘分享链接，返回文件列表与下载上下文。"""
    url = _sanitize_share_url(share_url)
    if not url:
        raise BaiduApiError("分享链接为空")

    # 从粘贴文本兜底提取提取码（优先用 URL 里的 ?pwd=...）
    surl = _extract_surl_from_url(url)
    if not surl:
        raise BaiduApiError("百度网盘链接无效，缺少 sharecode")
    pwd = _extract_pwd_from_url(url) or _extract_pwd_from_text(share_url)

    # 尽量使用稳定的 init 页面做入口，减少短链跳转差异。
    canonical_url = url
    try:
        host = str(urlparse(url).hostname or "").lower()
    except Exception:
        host = ""
    if host.endswith("pan.baidu.com"):
        canonical_url = f"https://pan.baidu.com/share/init?surl={surl}"
        if pwd:
            canonical_url = canonical_url + "&pwd=" + pwd
    canonical_url_no_pwd = f"https://pan.baidu.com/share/init?surl={surl}"
    s_url = f"https://pan.baidu.com/s/1{surl}"
    s_url_with_pwd = s_url + ("?pwd=" + pwd if pwd else "")

    timeout = aiohttp.ClientTimeout(total=14)
    headers = {
        "User-Agent": _UA,
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
    }
    cookie_dict = _parse_cookie_header(cookie)

    ssl_context, tls_diag = _build_ssl_context()
    connector = aiohttp.TCPConnector(ssl=ssl_context)
    async with aiohttp.ClientSession(
        timeout=timeout,
        headers=headers,
        connector=connector,
        cookie_jar=aiohttp.CookieJar(unsafe=True),
    ) as session:
        # 预热一次首页以获取基础 Cookie（某些网络环境下可降低 405/风控概率）。
        try:
            async with session.get("https://pan.baidu.com/", headers={"Referer": "https://pan.baidu.com/"}, allow_redirects=True) as resp:
                await resp.text()
        except Exception:
            pass

        if cookie_dict:
            try:
                session.cookie_jar.update_cookies(cookie_dict, response_url=URL("https://pan.baidu.com/"))
            except Exception:
                pass

        # 参考 freedeck-go：访问分享页前先用提取码调用 share/verify，
        # 拿到 randsk 后以 BDCLND cookie 再打开 /s/1... 页面。
        pre_randsk = ""
        pre_verify_error = ""
        try:
            pre_verify = await _share_verify(
                session,
                share_url=canonical_url,
                surl=surl,
                pwd=pwd,
                ssl_context=ssl_context,
            )
            if int(pre_verify.get("errno", 0) or 0) == 0:
                pre_randsk = str(pre_verify.get("randsk") or "").strip()
            else:
                pre_verify_error = str(pre_verify.get("show_msg") or pre_verify.get("err_msg") or "")
        except Exception as exc:
            # 页面兜底流程仍可继续；真正的错误在后续 list/verify 中返回。
            pre_verify_error = str(exc)
        if pre_randsk:
            try:
                session.cookie_jar.update_cookies(
                    {"BDCLND": pre_randsk}, response_url=URL("https://pan.baidu.com/")
                )
            except Exception:
                pass

        async def fetch_html(target_url: str, *, referer: str) -> Tuple[str, str, int, Dict[str, str]]:
            async def _fetch_html_via_urllib() -> Tuple[str, str, int, Dict[str, str]]:
                def _run() -> Tuple[str, str, int, Dict[str, str]]:
                    request = urllib_request.Request(str(target_url or "").strip(), method="GET")
                    request.add_header("User-Agent", str(headers.get("User-Agent", _UA)))
                    request.add_header("Accept", str(headers.get("Accept", "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8")))
                    request.add_header("Accept-Language", str(headers.get("Accept-Language", "zh-CN,zh;q=0.9,en;q=0.8")))
                    request.add_header("Referer", str(referer or "https://pan.baidu.com/"))
                    effective_cookie = str(cookie or "").strip()
                    if effective_cookie:
                        request.add_header("Cookie", effective_cookie)
                    try:
                        with urllib_request.urlopen(request, timeout=20, context=ssl_context) as resp:
                            status = int(getattr(resp, "status", 200) or 200)
                            final = str(getattr(resp, "geturl", lambda: target_url)() or target_url)
                            body = resp.read().decode("utf-8", errors="ignore")
                            headers_view = dict(getattr(resp, "headers", {}) or {})
                            return body, final, status, headers_view
                    except urllib_error.HTTPError as exc:
                        status = int(getattr(exc, "code", 0) or 0)
                        final = str(getattr(exc, "geturl", lambda: target_url)() or target_url)
                        body = exc.read().decode("utf-8", errors="ignore")
                        headers_view = dict(getattr(exc, "headers", {}) or {})
                        return body, final, status, headers_view

                return await asyncio.to_thread(_run)

            async with session.get(target_url, headers={"Referer": referer}, allow_redirects=True) as resp:
                status = int(resp.status)
                final_url = str(resp.url)
                html = await resp.text()
                headers_view = dict(resp.headers)
                if status == 405 and "pan.baidu.com" in str(urlparse(target_url).hostname or "").lower():
                    return await _fetch_html_via_urllib()
                return html, final_url, status, headers_view

        candidates: List[str] = []
        for candidate in (canonical_url, canonical_url_no_pwd, s_url_with_pwd, s_url, url):
            candidate = str(candidate or "").strip()
            if not candidate:
                continue
            if candidate not in candidates:
                candidates.append(candidate)

        html = ""
        final_url = ""
        status = 0
        used_url = ""
        resp_headers: Dict[str, str] = {}
        attempts: List[Dict[str, Any]] = []
        redirect_statuses = {301, 302, 303, 307, 308}
        selected_probe: Optional[Dict[str, Any]] = None
        best_probe: Optional[Dict[str, Any]] = None
        for candidate in candidates:
            try:
                html, final_url, status, resp_headers = await fetch_html(candidate, referer="https://pan.baidu.com/")
                used_url = candidate
            except aiohttp.ClientConnectorCertificateError as exc:
                attempts.append({"url": candidate, "error": f"ssl_verify_failed:{exc}"})
                continue
            except aiohttp.ClientError as exc:
                attempts.append({"url": candidate, "error": str(exc)})
                continue
            except Exception as exc:
                attempts.append({"url": candidate, "error": str(exc)})
                continue

            redirect_location = str(resp_headers.get("Location", "") or "").strip()
            # 有些环境会返回非 2xx 状态但仍携带分享页 HTML（例如 405 被用作风控拦截码）。
            share_id_hint = _extract_int_field(html, "shareid") or _extract_int_field(html, "shareId")
            uk_hint = _extract_int_field(html, "share_uk") or _extract_int_field(html, "shareUk") or _extract_int_field(html, "uk")
            attempts.append(
                {
                    "url": candidate,
                    "final_url": final_url,
                    "status": status,
                    "redirect_location": redirect_location,
                    "has_html": bool(html),
                    "html_size": len(html or ""),
                    "share_id_hint": share_id_hint,
                    "uk_hint": uk_hint,
                }
            )
            if html:
                probe_score = (
                    2 if share_id_hint > 0 else 0,
                    1 if uk_hint > 0 else 0,
                    1 if 200 <= status < 300 else 0,
                    len(html or ""),
                )
                if best_probe is None or probe_score > tuple(best_probe.get("score") or ()):
                    best_probe = {
                        "html": html,
                        "final_url": final_url,
                        "status": status,
                        "resp_headers": dict(resp_headers),
                        "used_url": candidate,
                        "score": probe_score,
                    }
            if share_id_hint > 0 and uk_hint > 0:
                selected_probe = {
                    "html": html,
                    "final_url": final_url,
                    "status": status,
                    "resp_headers": dict(resp_headers),
                    "used_url": candidate,
                }
                break

            # 自分享/APP 口令链接偶发返回 302 空体，或命中非目标页面的 2xx HTML。
            # 这里不要在第一条候选上提前停止，继续探测其他规范化候选（/share/init、/s/1...）。
            if status in redirect_statuses or not html or status >= 400:
                await asyncio.sleep(0.15)

        active_probe = selected_probe or best_probe
        if active_probe is not None:
            html = str(active_probe.get("html", "") or "")
            final_url = str(active_probe.get("final_url", "") or "")
            status = int(active_probe.get("status", 0) or 0)
            used_url = str(active_probe.get("used_url", "") or "")
            probe_headers = active_probe.get("resp_headers")
            resp_headers = dict(probe_headers) if isinstance(probe_headers, dict) else {}

        if status >= 400 or not html:
            raise BaiduApiError(
                f"访问百度网盘失败：HTTP {status or 'unknown'}",
                diagnostics={
                    "stage": "fetch_share_html",
                    "tls": tls_diag,
                    "attempts": attempts,
                    "status": status,
                    "url": used_url or canonical_url,
                    "final_url": final_url,
                    "resp_headers": {k: resp_headers.get(k, "") for k in ("Content-Type", "Server", "Location", "Set-Cookie") if k in resp_headers},
                    "body_head": (html or "")[:200],
                },
            )

        share_id = (
            _extract_int_field(html, "shareid")
            or _extract_int_field(html, "shareId")
            or _extract_int_field(html, "share_id")
        )
        # 注意：百度分享页里 `uk` 可能是当前登录用户，真正的分享者字段通常是 `share_uk`。
        uk = _extract_int_field(html, "share_uk") or _extract_int_field(html, "shareUk") or _extract_int_field(html, "uk")
        sign = _extract_str_field(html, "sign") or _extract_str_field(html, "share_sign") or _extract_str_field(html, "shareSign")
        timestamp = str(
            _extract_int_field(html, "timestamp")
            or _extract_int_field(html, "share_timestamp")
            or _extract_int_field(html, "shareTimestamp")
            or 0
        ).strip()
        bdstoken = _extract_str_field(html, "bdstoken")

        ctx: Dict[str, Any] = {
            "provider": "baidu",
            "client_rev": BAIDU_CLIENT_REV,
            "share_url": final_url or used_url or canonical_url,
            "canonical_url": canonical_url,
            "http_status": status,
            "fetch_attempts": attempts,
            "surl": surl,
            "share_id": share_id,
            "uk": uk,
            "sign": sign,
            "timestamp": timestamp,
            "bdstoken": bdstoken,
            "pwd": pwd,
            "tls": tls_diag,
        }
        if pre_randsk:
            ctx["randsk"] = pre_randsk
            ctx["sekey"] = unquote(pre_randsk)
        elif pre_verify_error:
            ctx["pre_verify_error"] = pre_verify_error

        if share_id <= 0 or uk <= 0:
            title = ""
            try:
                title_match = re.search(r"<title[^>]*>(.*?)</title>", html, flags=re.IGNORECASE | re.DOTALL)
                title = re.sub(r"\s+", " ", (title_match.group(1) if title_match else "")).strip()
            except Exception:
                title = ""
            if title:
                ctx["html_title"] = title
            lowered = (html or "").lower()
            if "captcha" in lowered or "安全验证" in html or "人机验证" in html:
                raise BaiduApiError(
                    "百度网盘需要安全验证/验证码，请先用浏览器打开该分享链接通过验证后再重试",
                    diagnostics=ctx,
                )
            raise BaiduApiError("百度网盘链接解析失败：未获取 shareid/uk（可能链接失效或页面结构变化）", diagnostics=ctx)

        share_url_for_api = str(ctx.get("share_url") or url).strip() or str(url)
        sekey = str(ctx.get("sekey") or "").strip()

        payload = await _share_list(
            session,
            share_url=share_url_for_api,
            share_id=share_id,
            uk=uk,
            page=1,
            num=100,
            dir_path="",
            sekey=sekey,
            ssl_context=ssl_context,
        )
        errno = int(payload.get("errno", 0) or 0)
        if errno in {9019, -9}:
            access_code = str(pwd or "").strip()
            if not access_code:
                raise BaiduApiError("百度网盘分享需要提取码，请在链接里带上 ?pwd=xxxx 或在页面输入提取码", diagnostics=ctx)

            verify_payload = await _share_verify(
                session,
                share_url=share_url_for_api,
                surl=surl,
                pwd=access_code,
                ssl_context=ssl_context,
            )
            verify_errno = int(verify_payload.get("errno", 0) or 0)
            ctx["verify_errno"] = verify_errno
            if verify_errno != 0:
                verify_msg = str(verify_payload.get("show_msg") or verify_payload.get("err_msg") or "").strip()
                if verify_msg:
                    raise BaiduApiError(f"提取码验证失败：{verify_msg}（errno={verify_errno}）", diagnostics={**ctx, "payload": verify_payload})
                raise BaiduApiError(f"提取码验证失败 errno={verify_errno}", diagnostics={**ctx, "payload": verify_payload})

            # 可能返回 randsk（也可能只在 Set-Cookie 里）。
            randsk = str(verify_payload.get("randsk") or "").strip()
            if not randsk:
                try:
                    cookies_view = session.cookie_jar.filter_cookies(URL("https://pan.baidu.com/"))
                    cookie_item = cookies_view.get("BDCLND")
                    randsk = str(cookie_item.value) if cookie_item else ""
                except Exception:
                    randsk = ""
            if randsk:
                ctx["randsk"] = randsk
                ctx["sekey"] = unquote(randsk)
                sekey = str(ctx.get("sekey") or "").strip()

            payload = await _share_list(
                session,
                share_url=share_url_for_api,
                share_id=share_id,
                uk=uk,
                page=1,
                num=100,
                dir_path="",
                sekey=sekey,
                ssl_context=ssl_context,
            )
            errno = int(payload.get("errno", 0) or 0)

        if errno != 0:
            show_msg = str(payload.get("show_msg") or payload.get("err_msg") or "").strip()
            if show_msg:
                raise BaiduApiError(f"百度网盘解析失败：{show_msg}（errno={errno}）", diagnostics={**ctx, "payload": payload})
            raise BaiduApiError(f"百度网盘解析失败 errno={errno}", diagnostics={**ctx, "payload": payload})

        from collections import deque

        max_files = 5000
        max_dirs = 800
        per_page = 100
        max_pages = 60

        # 根目录也要翻页：模拟器合集经常 500+ 文件，只取第一页会漏游戏。
        root_items: List[Any] = []
        first_batch = payload.get("list") or []
        if isinstance(first_batch, list):
            root_items.extend(first_batch)
        root_page = 1
        while len(first_batch) >= per_page and root_page < max_pages:
            root_page += 1
            page_payload = await _share_list(
                session,
                share_url=share_url_for_api,
                share_id=share_id,
                uk=uk,
                page=root_page,
                num=per_page,
                dir_path="",
                sekey=sekey,
                ssl_context=ssl_context,
            )
            page_errno = int(page_payload.get("errno", 0) or 0)
            if page_errno != 0:
                break
            batch = page_payload.get("list") or []
            if not isinstance(batch, list) or not batch:
                break
            root_items.extend(batch)
            first_batch = batch

        visited_dirs: set[str] = set()
        seen_file_ids: set[str] = set()
        dir_queue: deque[str] = deque()
        files: List[ResolvedFile] = []

        def consume_item(item: Any) -> None:
            if not isinstance(item, dict):
                return
            file_id = str(item.get("fs_id") or item.get("fid") or "").strip()
            name = str(item.get("server_filename") or item.get("name") or "").strip()
            if not file_id or not name:
                return
            is_folder = _is_truthy_flag(item.get("isdir")) or bool(item.get("is_folder"))
            if is_folder:
                path = str(item.get("path") or "").strip()
                if path:
                    dir_queue.append(path)
                return
            if file_id in seen_file_ids:
                return
            seen_file_ids.add(file_id)
            try:
                size = max(0, int(item.get("size") or 0))
            except Exception:
                size = 0
            path = str(item.get("path") or "").strip()
            folder_path = str(os.path.dirname(path) or "/").strip() if path else ""
            files.append(
                ResolvedFile(
                    file_id=file_id,
                    name=name,
                    size=size,
                    is_folder=False,
                    path=path,
                    folder_path=folder_path,
                )
            )

        for item in root_items:
            consume_item(item)

        while dir_queue and len(files) < max_files and len(visited_dirs) < max_dirs:
            dir_path = str(dir_queue.popleft() or "").strip()
            if not dir_path or dir_path in visited_dirs:
                continue
            visited_dirs.add(dir_path)

            page = 1
            while page <= max_pages and len(files) < max_files:
                payload = await _share_list(
                    session,
                    share_url=share_url_for_api,
                    share_id=share_id,
                    uk=uk,
                    page=page,
                    num=per_page,
                    dir_path=dir_path,
                    sekey=sekey,
                    ssl_context=ssl_context,
                )
                errno = int(payload.get("errno", 0) or 0)
                if errno in {9019, -9}:
                    access_code = str(pwd or "").strip()
                    if not access_code:
                        raise BaiduApiError(
                            "百度网盘分享需要提取码，请在链接里带上 ?pwd=xxxx 或在页面输入提取码",
                            diagnostics={**ctx, "dir": dir_path},
                        )
                    verify_payload = await _share_verify(
                        session,
                        share_url=share_url_for_api,
                        surl=surl,
                        pwd=access_code,
                        ssl_context=ssl_context,
                    )
                    verify_errno = int(verify_payload.get("errno", 0) or 0)
                    ctx["verify_errno"] = verify_errno
                    if verify_errno != 0:
                        verify_msg = str(verify_payload.get("show_msg") or verify_payload.get("err_msg") or "").strip()
                        if verify_msg:
                            raise BaiduApiError(
                                f"提取码验证失败：{verify_msg}（errno={verify_errno}）",
                                diagnostics={**ctx, "payload": verify_payload, "dir": dir_path},
                            )
                        raise BaiduApiError(
                            f"提取码验证失败 errno={verify_errno}",
                            diagnostics={**ctx, "payload": verify_payload, "dir": dir_path},
                        )
                    randsk = str(verify_payload.get("randsk") or "").strip()
                    if not randsk:
                        try:
                            cookies_view = session.cookie_jar.filter_cookies(URL("https://pan.baidu.com/"))
                            cookie_item = cookies_view.get("BDCLND")
                            randsk = str(cookie_item.value) if cookie_item else ""
                        except Exception:
                            randsk = ""
                    if randsk:
                        ctx["randsk"] = randsk
                        ctx["sekey"] = unquote(randsk)
                        sekey = str(ctx.get("sekey") or "").strip()
                        try:
                            session.cookie_jar.update_cookies(
                                {"BDCLND": randsk}, response_url=URL("https://pan.baidu.com/")
                            )
                        except Exception:
                            pass

                    payload = await _share_list(
                        session,
                        share_url=share_url_for_api,
                        share_id=share_id,
                        uk=uk,
                        page=page,
                        num=per_page,
                        dir_path=dir_path,
                        sekey=sekey,
                        ssl_context=ssl_context,
                    )
                    errno = int(payload.get("errno", 0) or 0)

                if errno != 0:
                    show_msg = str(payload.get("show_msg") or payload.get("err_msg") or "").strip()
                    if show_msg:
                        raise BaiduApiError(
                            f"百度网盘解析失败：{show_msg}（errno={errno}）",
                            diagnostics={**ctx, "payload": payload, "dir": dir_path},
                        )
                    raise BaiduApiError(
                        f"百度网盘解析失败 errno={errno}",
                        diagnostics={**ctx, "payload": payload, "dir": dir_path},
                    )

                batch = payload.get("list") or []
                if not isinstance(batch, list):
                    batch = []
                batch = [v for v in batch if isinstance(v, dict)]
                if not batch:
                    break
                for item in batch:
                    consume_item(item)
                if len(batch) < per_page:
                    break
                page += 1

        resolved = ResolvedShare(
            share_code=surl,
            share_id=str(int(share_id)),
            pwd=str(pwd or ""),
            files=files,
        )
        return resolved, ctx


async def fetch_baidu_download_url(cookie: str, ctx: Dict[str, Any], file_id: str, *, file_name: str = "") -> str:
    """根据解析上下文获取单文件直链（返回 dlink）。

    说明：
    - 直接调用 /api/sharedownload 在较新版本页面下经常返回加密 token（list 为字符串），无法直接用于 aria2。
    - 为提高稳定性，这里采用“保存到网盘(share/transfer) → 再用 /api/download 获取 dlink”的流程。
    """
    cookie_dict = _parse_cookie_header(cookie)
    if not _has_bduss(cookie_dict):
        raise BaiduApiError("未登录百度网盘（缺少 BDUSS）", diagnostics={"stage": "login", "ctx": ctx})

    share_url = str(ctx.get("share_url", "") or "").strip()
    share_id = int(ctx.get("share_id") or 0)
    uk = int(ctx.get("uk") or 0)
    randsk = str(ctx.get("randsk", "") or "").strip()
    sekey = str(ctx.get("sekey", "") or "").strip()

    if not share_url or share_id <= 0 or uk <= 0:
        raise BaiduApiError("百度网盘下载上下文不完整", diagnostics={"file_id": file_id, "ctx": ctx})

    try:
        share_file_id = int(str(file_id or "").strip())
    except Exception as exc:
        raise BaiduApiError("file_id 无效", diagnostics={"file_id": file_id, "ctx": ctx}) from exc

    # 参考 freedeck-go：转存目标可以直接由文件名确定，避免异步 task 不返回 to 时找不到路径。
    safe_file_name = os.path.basename(str(file_name or "").replace("\\", "/")).strip()
    # 重试/补下路径可能没有传 file_name（旧调用方或历史任务）；此时沿用任务
    # share_ctx 里上次保存的转存路径，避免异步 transfer 不返回 to 时“缺少目标路径”。
    cached_transfer_path = str(
        ctx.get("baidu_transfer_path") or ctx.get("_last_transfer_to_path") or ""
    ).strip()
    target_path = f"/FreedeckTmp/{safe_file_name}" if safe_file_name else cached_transfer_path

    timeout = aiohttp.ClientTimeout(total=30)
    headers = {
        "User-Agent": _UA,
        "Accept": "application/json, text/plain, */*",
        "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
    }

    ssl_context, tls_diag = _build_ssl_context()
    connector = aiohttp.TCPConnector(ssl=ssl_context)
    async with aiohttp.ClientSession(timeout=timeout, headers=headers, connector=connector) as session:
        try:
            session.cookie_jar.update_cookies(cookie_dict, response_url=URL("https://pan.baidu.com/"))
        except Exception:
            pass

        # 若已知 sekey/randsk，预置 BDCLND cookie（提取码分享需要）。
        if randsk:
            try:
                session.cookie_jar.update_cookies({"BDCLND": randsk}, response_url=URL("https://pan.baidu.com/"))
            except Exception:
                pass

        async def request_json(
            method: str,
            url: str,
            *,
            params: Optional[Dict[str, Any]] = None,
            data: Optional[Dict[str, Any]] = None,
            headers_override: Optional[Dict[str, str]] = None,
        ) -> Dict[str, Any]:
            merged_headers = dict(headers_override or {})

            async def _request_json_via_urllib() -> Dict[str, Any]:
                def _run() -> Dict[str, Any]:
                    request_url = str(url or "").strip()
                    if params:
                        query = urlencode({str(key): value for key, value in params.items()}, doseq=True)
                        joiner = "&" if "?" in request_url else "?"
                        request_url = f"{request_url}{joiner}{query}"
                    payload_data = None
                    if data:
                        payload_data = urlencode({str(key): value for key, value in data.items()}, doseq=True).encode("utf-8")
                    request = urllib_request.Request(request_url, data=payload_data, method=str(method or "GET").upper())
                    request.add_header("User-Agent", str(headers.get("User-Agent", _UA)))
                    request.add_header("Accept", str(headers.get("Accept", "application/json, text/javascript, */*; q=0.01")))
                    effective_cookie = str(cookie or "").strip()
                    if randsk and "BDCLND=" not in effective_cookie:
                        effective_cookie = f"{effective_cookie}; BDCLND={randsk}" if effective_cookie else f"BDCLND={randsk}"
                    if effective_cookie:
                        request.add_header("Cookie", effective_cookie)
                    for key, value in merged_headers.items():
                        request.add_header(str(key), str(value))
                    try:
                        with urllib_request.urlopen(request, timeout=25, context=ssl_context) as resp:
                            status = int(getattr(resp, "status", 200) or 200)
                            text = resp.read().decode("utf-8", errors="ignore")
                    except urllib_error.HTTPError as exc:
                        status = int(getattr(exc, "code", 0) or 0)
                        text = exc.read().decode("utf-8", errors="ignore")
                        raise BaiduApiError(
                            f"百度网盘请求失败：HTTP {status}",
                            diagnostics={
                                "stage": "http",
                                "status": status,
                                "url": request_url,
                                "body_head": text[:200],
                                "transport": "urllib",
                            },
                        ) from exc
                    try:
                        payload = json.loads(text or "{}")
                    except Exception:
                        payload = {}
                    if not isinstance(payload, dict):
                        return {}
                    return payload

                return await asyncio.to_thread(_run)

            try:
                async with session.request(
                    method,
                    url,
                    params=params,
                    data=data,
                    headers=merged_headers,
                    allow_redirects=True,
                ) as resp:
                    status = int(resp.status)
                    if status == 405 and "pan.baidu.com" in str(urlparse(url).hostname or "").lower():
                        return await _request_json_via_urllib()
                    if status >= 400:
                        body = await resp.text()
                        raise BaiduApiError(
                            f"百度网盘请求失败：HTTP {status}",
                            diagnostics={"stage": "http", "status": status, "url": str(resp.url), "body_head": body[:200]},
                        )
                    payload = await resp.json(content_type=None)
            except aiohttp.ClientConnectorCertificateError as exc:
                raise BaiduApiError(
                    f"访问百度网盘失败（证书校验失败）：{exc}",
                    diagnostics={"stage": "http", "url": url, "tls": tls_diag},
                ) from exc
            except aiohttp.ClientError as exc:
                raise BaiduApiError(
                    f"访问百度网盘失败：{exc}",
                    diagnostics={"stage": "http", "url": url, "tls": tls_diag},
                ) from exc
            if not isinstance(payload, dict):
                return {}
            return payload

        # 1) 获取 pan 侧 bdstoken，用于 share/transfer
        tpl = await request_json(
            "GET",
            "https://pan.baidu.com/api/gettemplatevariable",
            params={"fields": json.dumps(["bdstoken"], ensure_ascii=False)},
            headers_override={
                "Referer": "https://pan.baidu.com/disk/home",
                "X-Requested-With": "XMLHttpRequest",
            },
        )
        tpl_errno = int(tpl.get("errno", 0) or 0)
        bdstoken = ""
        tpl_result = tpl.get("result") if isinstance(tpl.get("result"), dict) else {}
        if tpl_errno == 0:
            bdstoken = str(tpl_result.get("bdstoken") or "").strip()
        if not bdstoken:
            # 接口偶发/字段变更时，用 pan 首页 HTML 兜底；登录失效时这里也拿不到 token。
            bdstoken = await _fetch_bdstoken_from_home_pages(
                session,
                headers={
                    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
                    "Referer": "https://pan.baidu.com/",
                },
            )
        if not bdstoken:
            hint = _baidu_token_error_hint(tpl_errno) if tpl_errno else "缺少 bdstoken"
            raise BaiduApiError(
                f"获取百度网盘参数失败：{hint}（errno={tpl_errno}）",
                diagnostics={"stage": "gettemplatevariable", "file_id": file_id, "ctx": ctx, "payload": tpl},
            )

        # 2) 确保 /FreedeckTmp 目录存在（参考 freedeck-go 的 createFolder）
        try:
            await request_json(
                "POST",
                "https://pan.baidu.com/api/create",
                params={"a": "commit", "bdstoken": bdstoken},
                data={"path": "/FreedeckTmp", "isdir": "1", "block_list": "[]"},
                headers_override={
                    "Referer": "https://pan.baidu.com/disk/home",
                    "X-Requested-With": "XMLHttpRequest",
                },
            )
        except Exception:
            # -8（目录已存在）或接口不支持时继续 transfer。
            pass

        # 2) 保存到网盘（share/transfer）
        transfer_cache = ctx.get("_transfer_cache")
        if not isinstance(transfer_cache, dict):
            transfer_cache = {}
            ctx["_transfer_cache"] = transfer_cache

        transfer_cache_meta = ctx.get("_transfer_cache_meta")
        if not isinstance(transfer_cache_meta, dict):
            transfer_cache_meta = {}
            ctx["_transfer_cache_meta"] = transfer_cache_meta
        cached_meta = transfer_cache_meta.get(str(file_id))
        cached_to_path = ""
        if isinstance(cached_meta, dict):
            cached_to_path = str(cached_meta.get("to_path") or "").strip()

        cached_to_fsid = transfer_cache.get(str(file_id))
        to_fs_id: Optional[int] = None
        # 旧版本可能只缓存了 to_fs_id，没有缓存 to_path，会导致后续 filemetas 无法取到路径。
        # 这种情况下直接走一次 transfer 获取最新信息。
        if cached_to_fsid is not None and cached_to_path:
            try:
                to_fs_id = int(str(cached_to_fsid).strip())
            except Exception:
                to_fs_id = None

        if to_fs_id is None:
            transfer_params: Dict[str, Any] = {
                "shareid": str(int(share_id)),
                "from": str(int(uk)),
                "ondup": "overwrite",
                "async": "1",
                "channel": "chunlei",
                "web": "1",
                "clienttype": "0",
            }
            if bdstoken:
                transfer_params["bdstoken"] = bdstoken
            if sekey:
                transfer_params["sekey"] = sekey

            transfer_payload = await request_json(
                "POST",
                "https://pan.baidu.com/share/transfer",
                params=transfer_params,
                data={
                    "fsidlist": json.dumps([share_file_id], ensure_ascii=False),
                    "path": "/FreedeckTmp",
                    "type": "1",
                },
                headers_override={
                    "Referer": share_url,
                    "Origin": "https://pan.baidu.com",
                    "X-Requested-With": "XMLHttpRequest",
                },
            )
            transfer_errno = int(transfer_payload.get("errno", 0) or 0)
            if transfer_errno != 0:
                show_msg = str(transfer_payload.get("show_msg") or transfer_payload.get("err_msg") or "").strip()
                raise BaiduApiError(
                    f"保存到网盘失败：{_baidu_error_detail(transfer_errno, show_msg)}（errno={transfer_errno}）",
                    diagnostics={"stage": "transfer", "file_id": file_id, "ctx": ctx, "payload": transfer_payload},
                )

            extra = transfer_payload.get("extra") if isinstance(transfer_payload.get("extra"), dict) else {}
            extra_list = extra.get("list") if isinstance(extra.get("list"), list) else []
            to_path = ""
            if extra_list and isinstance(extra_list[0], dict):
                to_path = str(extra_list[0].get("to") or "").strip()
                try:
                    to_fs_id = int(extra_list[0].get("to_fs_id") or 0) or None
                except Exception:
                    to_fs_id = None
            if not to_path and target_path:
                to_path = target_path
            if to_path:
                ctx["_last_transfer_to_path"] = to_path
                ctx["baidu_transfer_path"] = to_path

            task_id = 0
            try:
                task_id = int(transfer_payload.get("task_id") or 0)
            except Exception:
                task_id = 0

            if to_fs_id is None and task_id > 0:
                # 大文件/批量可能异步，轮询 taskquery
                deadline = time.time() + 35
                while time.time() < deadline:
                    await asyncio.sleep(0.8)
                    task_payload = await request_json(
                        "GET",
                        "https://pan.baidu.com/share/taskquery",
                        params={"taskid": str(int(task_id)), **({"bdstoken": bdstoken} if bdstoken else {})},
                        headers_override={"Referer": share_url, "X-Requested-With": "XMLHttpRequest"},
                    )
                    task_errno = int(task_payload.get("errno", 0) or 0)
                    if task_errno != 0:
                        continue
                    task_info = task_payload.get("task_info") if isinstance(task_payload.get("task_info"), dict) else {}
                    status = str(task_info.get("status") or task_payload.get("status") or "").strip().lower()
                    if status in {"running", "pending", "doing", "0", "1"}:
                        continue
                    task_list = task_info.get("list") if isinstance(task_info.get("list"), list) else []
                    if task_list and isinstance(task_list[0], dict):
                        try:
                            to_fs_id = int(task_list[0].get("to_fs_id") or 0) or None
                        except Exception:
                            to_fs_id = None
                    if status in {"success", "succeed", "done", "2"} and to_fs_id is not None:
                        break
                    if status in {"fail", "failed", "error", "-1"}:
                        show_msg = str(task_payload.get("show_msg") or task_payload.get("err_msg") or "").strip()
                        raise BaiduApiError(
                            f"保存到网盘失败：{show_msg or status}",
                            diagnostics={"stage": "taskquery", "file_id": file_id, "ctx": ctx, "payload": task_payload},
                        )

            if to_fs_id is None:
                raise BaiduApiError(
                    "保存到网盘失败：缺少 to_fs_id",
                    diagnostics={"stage": "transfer", "file_id": file_id, "ctx": ctx, "payload": transfer_payload},
                )

            transfer_cache[str(file_id)] = int(to_fs_id)
            transfer_cache_meta = ctx.get("_transfer_cache_meta")
            if not isinstance(transfer_cache_meta, dict):
                transfer_cache_meta = {}
                ctx["_transfer_cache_meta"] = transfer_cache_meta
            transfer_cache_meta[str(file_id)] = {
                "to_fs_id": int(to_fs_id),
                "to_path": str(to_path or ctx.get("_last_transfer_to_path") or "").strip(),
            }

        # 3) 用 filemetas 获取 dlink，并解析出最终下载地址（302 Location）
        # 说明：/api/download 返回的 d.pcs 链接在部分环境会出现 dstime 偏移导致 31360 过期，
        # 改用 /api/filemetas → dlink → 302 Location（baidupcs）更稳定。
        transfer_cache_meta = ctx.get("_transfer_cache_meta")
        if not isinstance(transfer_cache_meta, dict):
            transfer_cache_meta = {}
            ctx["_transfer_cache_meta"] = transfer_cache_meta

        cached_meta = transfer_cache_meta.get(str(file_id))
        to_path = ""
        if isinstance(cached_meta, dict):
            to_path = str(cached_meta.get("to_path") or "").strip()

        if not to_path:
            # transfer 返回 extra.list[0].to 为保存后的完整路径
            # 若没有（极少数异步任务），用文件名推导 /FreedeckTmp/name。
            to_path = str(ctx.get("_last_transfer_to_path") or "").strip() or target_path

        if not to_path:
            raise BaiduApiError(
                "保存到网盘成功但缺少目标路径（to）",
                diagnostics={"stage": "transfer", "file_id": file_id, "ctx": ctx, "to_fs_id": to_fs_id},
            )

        filemetas_payload = await request_json(
            "GET",
            "https://pan.baidu.com/api/filemetas",
            params={
                "target": json.dumps([to_path], ensure_ascii=False),
                "dlink": "1",
                "web": "5",
                # 不要传 origin=dlna，部分账号会触发 31329 hit illeage dlna
            },
            headers_override={
                "Referer": "https://pan.baidu.com/disk/home",
                "X-Requested-With": "XMLHttpRequest",
            },
        )
        fm_errno = int(filemetas_payload.get("errno", 0) or 0)
        if fm_errno != 0:
            show_msg = str(filemetas_payload.get("errmsg") or filemetas_payload.get("show_msg") or "").strip()
            raise BaiduApiError(
                f"获取直链失败：{_baidu_error_detail(fm_errno, show_msg)}（errno={fm_errno}）",
                diagnostics={"stage": "filemetas", "file_id": file_id, "ctx": ctx, "payload": filemetas_payload},
            )

        info = filemetas_payload.get("info")
        if not isinstance(info, list) or not info:
            raise BaiduApiError(
                "获取直链失败：filemetas 返回缺少 info",
                diagnostics={"stage": "filemetas", "file_id": file_id, "ctx": ctx, "payload": filemetas_payload},
            )
        first = info[0] if isinstance(info[0], dict) else {}
        dlink = str(first.get("dlink") or "").strip()
        if not dlink:
            raise BaiduApiError(
                "获取直链失败：filemetas dlink 为空",
                diagnostics={"stage": "filemetas", "file_id": file_id, "ctx": ctx, "payload": filemetas_payload},
            )
        if dlink.startswith("http://"):
            dlink = "https://" + dlink[len("http://") :]

        # dlink 需要 cookie 才能返回 302 Location
        try:
            async with session.get(
                dlink,
                allow_redirects=False,
                headers={
                    "User-Agent": "pan.baidu.com",
                    "Cookie": cookie,
                },
            ) as resp:
                status = int(resp.status)
                location = str(resp.headers.get("Location") or "").strip()
                if status in {301, 302, 303, 307, 308} and location:
                    return location
                body = await resp.text(errors="ignore")
                raise BaiduApiError(
                    f"获取直链失败：HTTP {status}",
                    diagnostics={
                        "stage": "dlink_redirect",
                        "file_id": file_id,
                        "status": status,
                        "dlink": dlink[:200],
                        "location": location,
                        "body_head": body[:200],
                    },
                )
        except aiohttp.ClientConnectorCertificateError as exc:
            raise BaiduApiError(
                f"访问百度网盘失败（证书校验失败）：{exc}",
                diagnostics={"stage": "dlink_redirect", "file_id": file_id, "tls": tls_diag},
            ) from exc
        except aiohttp.ClientError as exc:
            raise BaiduApiError(
                f"访问百度网盘失败：{exc}",
                diagnostics={"stage": "dlink_redirect", "file_id": file_id, "tls": tls_diag},
            ) from exc


async def fetch_baidu_home_file_dlink(
    *,
    cookie: str,
    path: str,
    access_token: str = "",
    origin: str = "",
    with_info: bool = False,
) -> Any:
    """对“用户自己网盘中的文件”通过网页登录态获取 dlink（不跟随到最终下载节点）。

    `origin="dlna"` 可复用 AList 的 crack 思路；
    `with_info=True` 时返回 `{"dlink": ..., "info": ..., "path": ..., "origin": ...}`。
    """
    cookie_dict = _parse_cookie_header(cookie)
    normalized_access_token = str(access_token or "").strip()
    if not normalized_access_token and not _has_bduss(cookie_dict):
        raise BaiduApiError("未登录百度网盘（缺少 BDUSS）", diagnostics={"stage": "login"})

    normalized_path = str(path or "").strip()
    if not normalized_path:
        raise BaiduApiError("百度网盘文件路径为空", diagnostics={"stage": "home_filemetas"})

    timeout = aiohttp.ClientTimeout(total=20)
    headers = {
        "User-Agent": _UA,
        "Accept": "application/json, text/plain, */*",
        "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
    }

    ssl_context, tls_diag = _build_ssl_context()
    connector = aiohttp.TCPConnector(ssl=ssl_context)
    async with aiohttp.ClientSession(timeout=timeout, headers=headers, connector=connector) as session:
        try:
            session.cookie_jar.update_cookies(cookie_dict, response_url=URL("https://pan.baidu.com/"))
        except Exception:
            pass

        async def request_json(
            method: str,
            url: str,
            *,
            params: Optional[Dict[str, Any]] = None,
            data: Optional[Dict[str, Any]] = None,
            headers_override: Optional[Dict[str, str]] = None,
        ) -> Dict[str, Any]:
            merged_headers = dict(headers_override or {})

            async def _request_json_via_urllib() -> Dict[str, Any]:
                def _run() -> Dict[str, Any]:
                    request_url = str(url or "").strip()
                    if params:
                        query = urlencode({str(key): value for key, value in params.items()}, doseq=True)
                        joiner = "&" if "?" in request_url else "?"
                        request_url = f"{request_url}{joiner}{query}"
                    payload_data = None
                    if data:
                        payload_data = urlencode({str(key): value for key, value in data.items()}, doseq=True).encode("utf-8")
                    request = urllib_request.Request(request_url, data=payload_data, method=str(method or "GET").upper())
                    request.add_header("User-Agent", str(headers.get("User-Agent", _UA)))
                    request.add_header("Accept", str(headers.get("Accept", "application/json, text/javascript, */*; q=0.01")))
                    effective_cookie = str(cookie or "").strip()
                    if effective_cookie:
                        request.add_header("Cookie", effective_cookie)
                    for key, value in merged_headers.items():
                        request.add_header(str(key), str(value))
                    try:
                        with urllib_request.urlopen(request, timeout=25, context=ssl_context) as resp:
                            status = int(getattr(resp, "status", 200) or 200)
                            text = resp.read().decode("utf-8", errors="ignore")
                    except urllib_error.HTTPError as exc:
                        status = int(getattr(exc, "code", 0) or 0)
                        text = exc.read().decode("utf-8", errors="ignore")
                        raise BaiduApiError(
                            f"百度网盘请求失败：HTTP {status}",
                            diagnostics={
                                "stage": "http",
                                "status": status,
                                "url": request_url,
                                "body_head": text[:200],
                                "transport": "urllib",
                            },
                        ) from exc
                    try:
                        payload = json.loads(text or "{}")
                    except Exception:
                        payload = {}
                    return payload if isinstance(payload, dict) else {}

                return await asyncio.to_thread(_run)

            try:
                async with session.request(
                    method,
                    url,
                    params=params,
                    data=data,
                    headers=merged_headers,
                    allow_redirects=True,
                ) as resp:
                    status = int(resp.status)
                    if status == 405 and "pan.baidu.com" in str(urlparse(url).hostname or "").lower():
                        return await _request_json_via_urllib()
                    if status >= 400:
                        body = await resp.text()
                        raise BaiduApiError(
                            f"百度网盘请求失败：HTTP {status}",
                            diagnostics={"stage": "http", "status": status, "url": str(resp.url), "body_head": body[:200]},
                        )
                    payload = await resp.json(content_type=None)
            except aiohttp.ClientConnectorCertificateError as exc:
                raise BaiduApiError(
                    f"访问百度网盘失败（证书校验失败）：{exc}",
                    diagnostics={"stage": "http", "url": url, "tls": tls_diag},
                ) from exc
            except aiohttp.ClientError as exc:
                raise BaiduApiError(
                    f"访问百度网盘失败：{exc}",
                    diagnostics={"stage": "http", "url": url, "tls": tls_diag},
                ) from exc
            return payload if isinstance(payload, dict) else {}

        params = {
            "target": json.dumps([normalized_path], ensure_ascii=False),
            "dlink": "1",
            "web": "5",
        }
        if normalized_access_token:
            params["access_token"] = normalized_access_token
        normalized_origin = str(origin or "").strip()
        if normalized_origin:
            params["origin"] = normalized_origin

        filemetas_payload = await request_json(
            "GET",
            "https://pan.baidu.com/api/filemetas",
            params=params,
            headers_override={
                "Referer": "https://pan.baidu.com/disk/home",
                "X-Requested-With": "XMLHttpRequest",
            },
        )
        fm_errno = int(filemetas_payload.get("errno", 0) or 0)
        if fm_errno != 0:
            show_msg = str(filemetas_payload.get("errmsg") or filemetas_payload.get("show_msg") or "").strip()
            raise BaiduApiError(
                f"获取网页登录直链失败：{show_msg or 'unknown'}（errno={fm_errno}）",
                diagnostics={"stage": "home_filemetas", "path": normalized_path, "payload": filemetas_payload},
            )
        info = filemetas_payload.get("info")
        if not isinstance(info, list) or not info:
            raise BaiduApiError(
                "获取网页登录直链失败：filemetas 返回缺少 info",
                diagnostics={"stage": "home_filemetas", "path": normalized_path, "payload": filemetas_payload},
            )
        first = info[0] if isinstance(info[0], dict) else {}
        dlink = str(first.get("dlink") or "").strip()
        if not dlink:
            raise BaiduApiError(
                "获取网页登录直链失败：filemetas dlink 为空",
                diagnostics={
                    "stage": "home_filemetas",
                    "path": normalized_path,
                    "access_token": bool(normalized_access_token),
                    "origin": normalized_origin,
                    "payload": filemetas_payload,
                },
            )
        if dlink.startswith("http://"):
            dlink = "https://" + dlink[len("http://") :]
        if with_info:
            return {
                "dlink": dlink,
                "info": dict(first),
                "path": normalized_path,
                "origin": normalized_origin,
            }
        return dlink


async def fetch_baidu_home_file_dlink_alist(
    *,
    cookie: str,
    path: str,
    access_token: str,
) -> Dict[str, Any]:
    """按 AList `crack` 思路获取百度自有网盘文件 dlink。"""
    payload = await fetch_baidu_home_file_dlink(
        cookie=cookie,
        path=path,
        access_token=access_token,
        origin="dlna",
        with_info=True,
    )
    if not isinstance(payload, dict):
        raise BaiduApiError(
            "百度网盘 AList 实验链路返回格式异常",
            diagnostics={"stage": "home_filemetas_alist", "path": str(path or "").strip()},
        )

    dlink = str(payload.get("dlink", "") or "").strip()
    info = payload.get("info") if isinstance(payload.get("info"), dict) else {}
    if not dlink:
        raise BaiduApiError(
            "百度网盘 AList 实验链路未返回 dlink",
            diagnostics={"stage": "home_filemetas_alist", "path": str(path or "").strip(), "payload": payload},
        )

    return {
        "dlink": dlink,
        "info": dict(info),
        "path": str(payload.get("path", path) or path).strip(),
        "origin": "dlna",
        "headers": {
            "User-Agent": "netdisk",
        },
    }


async def fetch_baidu_home_video_dlink_alist(
    *,
    cookie: str,
    path: str,
    file_id: str,
    access_token: str,
) -> Dict[str, Any]:
    """按 AList `crack_video` 思路获取百度自有网盘视频文件 dlink。"""
    normalized_access_token = str(access_token or "").strip()
    normalized_path = str(path or "").strip()
    normalized_file_id = str(file_id or "").strip()
    if not normalized_access_token:
        raise BaiduApiError("百度网盘 AList 视频链路缺少 access_token", diagnostics={"stage": "home_mediainfo_alist"})
    if not normalized_path:
        raise BaiduApiError("百度网盘 AList 视频链路缺少文件路径", diagnostics={"stage": "home_mediainfo_alist"})
    if not normalized_file_id:
        raise BaiduApiError("百度网盘 AList 视频链路缺少文件 ID", diagnostics={"stage": "home_mediainfo_alist"})

    cookie_dict = _parse_cookie_header(cookie)
    timeout = aiohttp.ClientTimeout(total=20)
    headers = {
        "User-Agent": _UA,
        "Accept": "application/json, text/plain, */*",
        "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
    }
    ssl_context, tls_diag = _build_ssl_context()
    connector = aiohttp.TCPConnector(ssl=ssl_context)
    async with aiohttp.ClientSession(timeout=timeout, headers=headers, connector=connector) as session:
        try:
            if cookie_dict:
                session.cookie_jar.update_cookies(cookie_dict, response_url=URL("https://pan.baidu.com/"))
        except Exception:
            pass

        params = {
            "access_token": normalized_access_token,
            "type": "VideoURL",
            "path": normalized_path,
            "fs_id": normalized_file_id,
            "devuid": "0%1",
            "clienttype": "1",
            "channel": "android_15_25010PN30C_bd-netdisk_1523a",
            "nom3u8": "1",
            "dlink": "1",
            "media": "1",
            "origin": "dlna",
        }
        try:
            async with session.get(
                "https://pan.baidu.com/api/mediainfo",
                params=params,
                allow_redirects=True,
            ) as resp:
                status = int(resp.status or 0)
                body_text = await resp.text()
                if status >= 400:
                    raise BaiduApiError(
                        f"百度网盘请求失败：HTTP {status}",
                        diagnostics={
                            "stage": "home_mediainfo_alist",
                            "status": status,
                            "url": str(resp.url),
                            "body_head": body_text[:200],
                        },
                    )
                try:
                    payload = json.loads(body_text or "{}")
                except Exception:
                    payload = {}
        except aiohttp.ClientConnectorCertificateError as exc:
            raise BaiduApiError(
                f"访问百度网盘失败（证书校验失败）：{exc}",
                diagnostics={"stage": "home_mediainfo_alist", "path": normalized_path, "tls": tls_diag},
            ) from exc
        except aiohttp.ClientError as exc:
            raise BaiduApiError(
                f"访问百度网盘失败：{exc}",
                diagnostics={"stage": "home_mediainfo_alist", "path": normalized_path, "tls": tls_diag},
            ) from exc

    if not isinstance(payload, dict):
        raise BaiduApiError(
            "百度网盘 AList 视频链路返回格式异常",
            diagnostics={"stage": "home_mediainfo_alist", "path": normalized_path, "payload_type": type(payload).__name__},
        )
    errno = int(payload.get("errno", payload.get("error_code", 0)) or 0)
    if errno not in {0, 31023}:
        show_msg = str(payload.get("errmsg") or payload.get("show_msg") or "").strip()
        raise BaiduApiError(
            f"获取 AList 视频直链失败：{show_msg or 'unknown'}（errno={errno}）",
            diagnostics={"stage": "home_mediainfo_alist", "path": normalized_path, "payload": payload},
        )
    dlink = str(((payload.get("info") or {}) if isinstance(payload.get("info"), dict) else {}).get("dlink") or "").strip()
    if not dlink:
        raise BaiduApiError(
            "百度网盘 AList 视频链路未返回 dlink",
            diagnostics={"stage": "home_mediainfo_alist", "path": normalized_path, "payload": payload},
        )
    return {
        "dlink": dlink,
        "info": payload.get("info") if isinstance(payload.get("info"), dict) else {},
        "path": normalized_path,
        "origin": "dlna",
        "headers": {
            "User-Agent": "netdisk",
        },
    }


async def delete_baidu_home_file(*, cookie: str, path: str) -> bool:
    """删除保存在用户网盘的 /FreedeckTmp 临时文件。"""
    normalized_path = str(path or "").strip()
    cookie_dict = _parse_cookie_header(cookie)
    if not normalized_path or not _has_bduss(cookie_dict):
        return False
    timeout = aiohttp.ClientTimeout(total=25)
    headers = {
        "User-Agent": _UA,
        "Accept": "application/json, text/plain, */*",
        "Referer": "https://pan.baidu.com/disk/home",
        "X-Requested-With": "XMLHttpRequest",
    }
    ssl_context, _ = _build_ssl_context()
    connector = aiohttp.TCPConnector(ssl=ssl_context)
    async with aiohttp.ClientSession(timeout=timeout, headers=headers, connector=connector) as session:
        session.cookie_jar.update_cookies(cookie_dict, response_url=URL("https://pan.baidu.com/"))
        tpl: Dict[str, Any] = {}
        try:
            async with session.get(
                "https://pan.baidu.com/api/gettemplatevariable",
                params={"fields": json.dumps(["bdstoken"], ensure_ascii=False)},
            ) as resp:
                if int(getattr(resp, "status", 0) or 0) < 400:
                    tpl = await resp.json(content_type=None)
                else:
                    await resp.text()
        except Exception:
            tpl = {}
        tpl_errno = int((tpl or {}).get("errno", 0) or 0)
        bdstoken = ""
        tpl_result = (tpl or {}).get("result")
        if tpl_errno == 0 and isinstance(tpl_result, dict):
            bdstoken = str(tpl_result.get("bdstoken") or "").strip()
        if not bdstoken:
            # 与 fetch_baidu_download_url 一致：接口偶发/字段变更时用首页 HTML 兜底。
            bdstoken = await _fetch_bdstoken_from_home_pages(session)
            if bdstoken:
                tpl_errno = 0
        if not bdstoken:
            hint = _baidu_token_error_hint(tpl_errno) if tpl_errno else "缺少 bdstoken"
            raise BaiduApiError(
                f"删除百度临时文件失败：{hint}（errno={tpl_errno}）",
                diagnostics={"stage": "delete_token", "payload": tpl},
            )
        async with session.post(
            "https://pan.baidu.com/api/filemanager",
            params={
                "opera": "delete",
                "async": "0",
                "onnest": "fail",
                "bdstoken": bdstoken,
                "channel": "chunlei",
                "web": "1",
                "clienttype": "0",
            },
            data={"filelist": json.dumps([normalized_path], ensure_ascii=False)},
            headers={"Origin": "https://pan.baidu.com"},
        ) as resp:
            payload = await resp.json(content_type=None)
        errno = int((payload or {}).get("errno", 0) or 0)
        if errno == 132:
            raise BaiduApiError("百度删除临时文件需要安全验证", diagnostics={"stage": "delete", "payload": payload})
        if errno != 0:
            raise BaiduApiError(f"删除百度临时文件失败 errno={errno}", diagnostics={"stage": "delete", "payload": payload})
        return True


async def check_baidu_web_health(cookie: str, *, deep: bool = False) -> Dict[str, Any]:
    """检查网页百度登录状态；默认只做一次 uinfo 探针，尽量少打 pan 接口。

    WAF 405 规避：
    - 默认浅检查：只请求 uinfo，成功即返回（不再自动打 template/home/filemetas）；
    - uinfo 遇 405/HTML405 立刻记录模块级冷却（baidu_qr._PAN_BLOCKED_UNTIL），
      本次及冷却期内的 health/verify 都不再发请求，返回 unavailable/transient，
      **不暗示登录失效**（登录态保留）；
    - ``deep=True``（或 FREEDECK_BAIDU_HEALTH_DEEP=1）才继续 template / bdstoken /
      转存目录检查；任何 405 都立即停止后续请求并只作 warning。

    返回字段与旧版兼容：ok/stage/message/user/vip_type/checks/tls；405 时额外
    transient=True。默认浅检查的 bdstoken_ok/tmp_folder_ok 为 False（未检查）。
    """
    cookie_dict = _parse_cookie_header(cookie)
    has_bduss = _has_bduss(cookie_dict)
    has_stoken = any(str(name).upper().startswith("STOKEN") for name in cookie_dict)
    checks: List[Dict[str, Any]] = [
        {"id": "bduss", "label": "BDUSS", "status": "ok" if has_bduss else "fail",
         "detail": "已获取登录 Cookie" if has_bduss else "未登录，请先扫码"},
        {"id": "stoken", "label": "STOKEN", "status": "ok" if has_stoken else "warn",
         "detail": "已获取网盘 STOKEN" if has_stoken else "缺少 STOKEN，转存可能失败（重新扫码可补齐）"},
    ]
    if not has_bduss:
        return {
            "ok": False,
            "stage": "login",
            "message": "未登录百度网盘，请先扫码登录",
            "user": "",
            "vip_type": 0,
            "checks": checks,
        }

    # 延迟导入 baidu_qr 的 405 冷却/helper（避免 baidu_client 在未打包 baidu_qr 的
    # 旧 helper 里直接 import 失败；正常插件/新 helper 都有 baidu_qr）。
    try:
        from baidu_qr import (
            PAN_BLOCKED_MESSAGE as _pan_blocked_message,
            is_pan_405_response as _is_pan_405,
            note_pan_blocked as _note_blocked,
            pan_cooldown_remaining as _cooldown_left,
        )
    except Exception:  # pragma: no cover - baidu_qr 缺失时的降级实现
        _pan_blocked_message = "百度接口暂时限流（HTTP405），登录态已保留，请稍后重试"

        def _cooldown_left() -> float:
            return 0.0

        def _note_blocked(retry_after: Any = None) -> float:
            return 0.0

        def _is_pan_405(status: Any, payload: Any = None, text: Any = "") -> bool:
            try:
                code = int(status or 0)
            except Exception:
                code = 0
            if code == 405:
                return True
            if isinstance(payload, dict) and payload:
                return False
            lower = str(text or "").lower()
            return "<html" in lower and ("405" in lower or "not allowed" in lower)

    cooldown_left = float(_cooldown_left() or 0.0)
    if cooldown_left > 0:
        checks.append(
            {
                "id": "pan_cooldown",
                "label": "网盘接口",
                "status": "warn",
                "detail": f"HTTP405 限流冷却中（约 {int(cooldown_left)}s）",
            }
        )
        return {
            "ok": False,
            "stage": "unavailable",
            "transient": True,
            "message": _pan_blocked_message,
            "user": "",
            "vip_type": 0,
            "checks": checks,
            "tls": {},
        }

    if not deep:
        try:
            deep = str(os.environ.get("FREEDECK_BAIDU_HEALTH_DEEP", "") or "").strip().lower() in {
                "1",
                "true",
                "yes",
                "on",
            }
        except Exception:
            deep = False

    timeout = aiohttp.ClientTimeout(total=12)
    headers = {
        "User-Agent": _UA,
        "Accept": "application/json, text/plain, */*",
        "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
        "Referer": "https://pan.baidu.com/disk/home",
    }
    ssl_context, tls_diag = _build_ssl_context()
    connector = aiohttp.TCPConnector(ssl=ssl_context)
    async with aiohttp.ClientSession(timeout=timeout, headers=headers, connector=connector) as session:
        session.cookie_jar.update_cookies(cookie_dict, response_url=URL("https://pan.baidu.com/"))

        async def get_json(url: str, params: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
            async with session.get(url, params=params) as response:
                status = int(getattr(response, "status", 0) or 0)
                body_text = ""
                try:
                    body_text = await response.text()
                except Exception:
                    body_text = ""
                payload: Any = None
                if body_text:
                    try:
                        payload = json.loads(body_text)
                    except Exception:
                        payload = None
                if not isinstance(payload, dict):
                    try:
                        payload = await response.json(content_type=None)
                    except Exception:
                        payload = None
                diag: Dict[str, Any] = {
                    "stage": "http",
                    "status": status,
                    "body_head": body_text[:200],
                }
                if isinstance(payload, dict):
                    diag["payload"] = payload
                if status == 401:
                    raise BaiduApiError("百度登录已失效", diagnostics=diag)
                if status >= 400:
                    if isinstance(payload, dict) and payload.get("errno") is not None:
                        raise BaiduApiError(
                            f"百度接口 errno={payload.get('errno')}", diagnostics=diag
                        )
                    raise BaiduApiError(f"百度接口 HTTP {status}", diagnostics=diag)
                if not isinstance(payload, dict):
                    raise BaiduApiError("百度接口返回非 JSON 响应", diagnostics=diag)
                return payload

        try:
            user_payload = await get_json("https://pan.baidu.com/rest/2.0/xpan/nas", {"method": "uinfo"})
        except BaiduApiError as exc:
            diag = getattr(exc, "diagnostics", {}) or {}
            payload = diag.get("payload") if isinstance(diag, dict) else None
            http_status = int(diag.get("status", 0) or 0) if isinstance(diag, dict) else 0
            body_head = str(diag.get("body_head") or "") if isinstance(diag, dict) else ""
            if _is_pan_405(http_status, payload, body_head):
                _note_blocked(diag.get("retry_after") if isinstance(diag, dict) else "")
                checks.append(
                    {"id": "user", "label": "账号信息", "status": "warn", "detail": "HTTP405 限流"}
                )
                return {
                    "ok": False,
                    "stage": "unavailable",
                    "transient": True,
                    "message": _pan_blocked_message,
                    "user": "",
                    "vip_type": 0,
                    "checks": checks,
                    "tls": tls_diag,
                    "context": diag,
                }
            if isinstance(payload, dict) and payload.get("errno") is not None:
                try:
                    failure_errno = int(payload.get("errno"))
                except Exception:
                    failure_errno = 0
                stage, message = _baidu_login_failure(
                    failure_errno,
                    str(payload.get("errmsg") or payload.get("msg") or payload.get("show_msg") or ""),
                )
            elif http_status == 401:
                stage, message = "login_invalid", "百度登录已失效，请重新扫码登录"
            else:
                # 405/5xx/HTML 可能是网关或 WAF 临时拦截，不能直接断言 Cookie 失效。
                stage = "unavailable"
                message = f"百度登录状态检查暂不可用（{str(exc)[:120]}），请稍后重试"
            return {
                "ok": False,
                "stage": stage,
                "transient": stage == "unavailable",
                "message": message,
                "user": "",
                "vip_type": 0,
                "checks": checks + [{"id": "user", "label": "账号信息", "status": "fail", "detail": str(exc)}],
                "tls": tls_diag,
                "context": diag,
            }
        user_errno = int(user_payload.get("errno", 0) or 0)
        if user_errno != 0:
            stage, message = _baidu_login_failure(
                user_errno,
                str(user_payload.get("errmsg") or user_payload.get("show_msg") or ""),
            )
            return {
                "ok": False,
                "stage": stage,
                "message": message,
                "user": "",
                "vip_type": 0,
                "checks": checks + [
                    {
                        "id": "user",
                        "label": "账号信息",
                        "status": "fail",
                        "detail": f"errno={user_errno}" + (f"：{message}" if message else ""),
                    }
                ],
                "tls": tls_diag,
            }
        user_name = str(user_payload.get("baidu_name") or user_payload.get("netdisk_name") or "").strip()
        vip_type = int(user_payload.get("vip_type", 0) or 0)
        checks.append({"id": "user", "label": "账号信息", "status": "ok", "detail": user_name or "已登录"})

        if not deep:
            # 默认只打这一个探针：成功即认为登录有效，不继续 template/list/home。
            message = (
                "百度登录正常（已通过账号信息校验；未检查 bdstoken/转存目录）"
                if has_stoken
                else "登录可用，但缺少 STOKEN；转存失败时请重新扫码"
            )
            return {
                "ok": True,
                "stage": "ok",
                "message": message,
                "user": user_name,
                "vip_type": vip_type,
                "bdstoken_ok": False,
                "tmp_folder_ok": False,
                "checks": checks,
                "tls": tls_diag,
                "shallow": True,
            }

        # ---- deep（手动/排障可选）：template → 首页 bdstoken 兜底 → 转存目录 ----
        token_error = ""
        token_errno = 0
        bdstoken = ""
        token_blocked = False
        try:
            token_payload = await get_json(
                "https://pan.baidu.com/api/gettemplatevariable",
                {
                    "clienttype": "0",
                    "app_id": "250528",
                    "web": "1",
                    "fields": json.dumps(["bdstoken"], ensure_ascii=False),
                },
            )
            token_errno = int(token_payload.get("errno", 0) or 0)
            token_result = token_payload.get("result")
            bdstoken = str(token_result.get("bdstoken") or "").strip() if isinstance(token_result, dict) else ""
        except BaiduApiError as exc:
            diag = getattr(exc, "diagnostics", {}) or {}
            payload = diag.get("payload") if isinstance(diag, dict) else None
            http_status = int(diag.get("status", 0) or 0) if isinstance(diag, dict) else 0
            body_head = str(diag.get("body_head") or "") if isinstance(diag, dict) else ""
            if _is_pan_405(http_status, payload, body_head):
                _note_blocked(diag.get("retry_after") if isinstance(diag, dict) else "")
                token_blocked = True
                token_errno = 405
                token_error = _pan_blocked_message
            elif isinstance(payload, dict) and payload.get("errno") is not None:
                try:
                    token_errno = int(payload.get("errno"))
                except Exception:
                    token_errno = -1
                token_error = str(exc)
            else:
                token_errno = -1
                token_error = str(exc)
        if token_blocked:
            checks.append(
                {"id": "bdstoken", "label": "bdstoken", "status": "warn", "detail": _pan_blocked_message}
            )
            return {
                "ok": True,
                "stage": "ok",
                "transient": True,
                "message": "百度登录正常；bdstoken 检查遇百度接口限流（HTTP405），登录态已保留，请稍后重试",
                "user": user_name,
                "vip_type": vip_type,
                "bdstoken_ok": False,
                "tmp_folder_ok": False,
                "checks": checks,
                "tls": tls_diag,
            }
        if not bdstoken and token_errno == 0:
            # 与下载/清理链路一致：仅 template 正常空 result 时用首页 HTML 兜底。
            fallback_token = await _fetch_bdstoken_from_home_pages(session)
            if fallback_token:
                bdstoken = fallback_token
                token_errno = 0
        if bdstoken:
            checks.append({"id": "bdstoken", "label": "bdstoken", "status": "ok", "detail": "获取成功"})
        else:
            checks.append({
                "id": "bdstoken",
                "label": "bdstoken",
                "status": "fail",
                "detail": token_error or f"获取失败 errno={token_errno}",
            })

        tmp_folder_ok = False
        folder_blocked = False
        try:
            folder_payload = await get_json(
                "https://pan.baidu.com/api/filemetas",
                {"target": json.dumps(["/FreedeckTmp"], ensure_ascii=False), "dlink": "1", "web": "5"},
            )
            folder_errno = int(folder_payload.get("errno", 0) or 0)
            tmp_folder_ok = folder_errno == 0
            checks.append({
                "id": "tmp_folder",
                "label": "转存目录",
                "status": "ok" if tmp_folder_ok else "warn",
                "detail": "可访问 /FreedeckTmp" if tmp_folder_ok else f"目录不存在或不可访问 errno={folder_errno}（首次下载会自动创建）",
            })
        except BaiduApiError as exc:
            diag = getattr(exc, "diagnostics", {}) or {}
            payload = diag.get("payload") if isinstance(diag, dict) else None
            http_status = int(diag.get("status", 0) or 0) if isinstance(diag, dict) else 0
            body_head = str(diag.get("body_head") or "") if isinstance(diag, dict) else ""
            if _is_pan_405(http_status, payload, body_head):
                _note_blocked(diag.get("retry_after") if isinstance(diag, dict) else "")
                folder_blocked = True
                checks.append(
                    {"id": "tmp_folder", "label": "转存目录", "status": "warn", "detail": _pan_blocked_message}
                )
            else:
                checks.append({"id": "tmp_folder", "label": "转存目录", "status": "warn", "detail": str(exc)})

    stoken_invalid = user_errno == 0 and token_errno == -6
    if stoken_invalid:
        # BDUSS 有效但 gettemplatevariable -6：常见于 Cookie 里带的是 passport 域
        # STOKEN（或旧 STOKEN）；网盘接口只认 pan 域 STOKEN，转存必挂。
        for check in checks:
            if check.get("id") == "stoken":
                check["status"] = "fail"
                check["detail"] = "网盘 STOKEN 无效（errno=-6）；可能是 passport 域 STOKEN，请重新扫码"
    login_ok = bool(bdstoken) and user_errno == 0 and not stoken_invalid
    if stoken_invalid:
        message = "百度登录 BDUSS 有效，但网盘 STOKEN 无效（errno=-6，可能拿到 passport 域值）；转存/列目录会失败，请重新扫码登录"
    elif folder_blocked and login_ok:
        message = "百度登录正常；转存目录检查遇百度接口限流（HTTP405），登录态已保留，请稍后重试"
    elif not login_ok and user_errno == 0 and token_errno == -1:
        message = "百度登录有效，但获取 bdstoken 失败（接口暂时不可用），请稍后重试检查"
    elif not login_ok:
        message = "百度登录已失效或 bdstoken 不可用，请重新扫码登录"
    elif not has_stoken:
        message = "登录可用，但缺少 STOKEN；转存失败时请重新扫码"
    elif not tmp_folder_ok:
        message = "登录正常；/FreedeckTmp 尚未创建，首次下载会自动创建"
    else:
        message = "百度登录正常，转存目录可用"
    final_stage = (
        "ok"
        if login_ok
        else (
            "stoken_invalid"
            if stoken_invalid
            else ("unavailable" if user_errno == 0 and token_errno == -1 else "login_invalid")
        )
    )
    return {
        "ok": login_ok,
        "stage": final_stage,
        "transient": bool(folder_blocked or final_stage == "unavailable"),
        "message": message,
        "user": user_name,
        "vip_type": vip_type,
        "bdstoken_ok": bool(bdstoken),
        "tmp_folder_ok": tmp_folder_ok,
        "checks": checks,
        "tls": tls_diag,
    }
