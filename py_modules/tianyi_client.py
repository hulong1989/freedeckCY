# tianyi_client.py - 天翼官方接口客户端
#
# 该模块封装登录校验、分享解析、直链获取。

from __future__ import annotations

import asyncio
import hashlib
import html
import json
import logging
import os
import platform
import re
import shutil
import ssl
import subprocess
import time
from dataclasses import asdict, dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple
from urllib.parse import parse_qs, urlencode, urljoin, urlparse

try:
    # 某些 Decky 运行环境可能缺少 xml 标准库子模块，做兼容降级。
    from xml.etree import ElementTree as ET
except Exception:
    ET = None  # type: ignore[assignment]

import aiohttp

import store_paths

TLS_CA_CANDIDATE_FILES = (
    "/etc/ssl/certs/ca-certificates.crt",
    "/etc/pki/tls/certs/ca-bundle.crt",
    "/etc/ssl/cert.pem",
    "/etc/openssl/certs/ca-certificates.crt",
)
_XML_TOKEN_RE = re.compile(
    r"<(?P<tag>[A-Za-z_][\w:\-\.]*)[^>]*>(?P<body>.*?)</\1>",
    re.DOTALL,
)
_JSONP_RE = re.compile(r"^\s*[\w\.\$]+\((?P<body>[\s\S]+)\)\s*;?\s*$")
_SHARE_ID_PATTERNS = (
    re.compile(r'"share[Ii][Dd]"\s*:\s*"(?P<id>[A-Za-z0-9_-]{4,})"'),
    re.compile(r'"share[Ii][Dd]"\s*:\s*(?P<id>[A-Za-z0-9_-]{4,})'),
    re.compile(r"\bshare[Ii][Dd]\s*[:=]\s*['\"]?(?P<id>[A-Za-z0-9_-]{4,})['\"]?"),
    re.compile(r"[?&]shareId=(?P<id>[A-Za-z0-9_-]{4,})", re.IGNORECASE),
)
_LOGGER = logging.getLogger("freedeckcy")
_DEFAULT_BROWSER_UA = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/126.0.6478.183 Safari/537.36"
)
# Node 回退脚本放在 py_modules/node_fallback/（原先的 backend/ 会被 Decky CLI 当成
# custom backend，因为缺少 Dockerfile 导致 Store 构建失败，v0.58.25 Store 适配时迁移）。
_JS_NODE_FALLBACK_DIR = ("py_modules", "node_fallback")
_JS_SHARE_RESOLVER_RELATIVE_PATH = (*_JS_NODE_FALLBACK_DIR, "tianyi_share_resolver.js")
_JS_CLOUD_UPLOAD_RELATIVE_PATHS: Tuple[Tuple[str, ...], ...] = (
    (*_JS_NODE_FALLBACK_DIR, "tianyi_cloud_upload.js"),
    (*_JS_NODE_FALLBACK_DIR, "tianyi_cloud_upload.cjs"),
)

CLOUD_IMPL_ENV_VAR = "FREEDECKCY_CLOUD_IMPL"
CLOUD_IMPL_CHOICES = ("auto", "python", "node")


def is_login_rejected_error(text: object) -> bool:
    """判断天翼直链接口返回是否属于登录态/会话失效。

    除历史固定文案 ``response status is not successful`` 外，现网接口也会返回
    HTTP 400 + JSON：``{"errorCode":"InvalidSessionKey","errorMsg":"..."}``
    （例如 IP 变化触发的 ``check ip error``）或 ``invalid accessToken`` 等。
    这些同样应提示重新登录，而不是笼统的“直链请求失败”。
    """
    raw = str(text or "").lower()
    if "response status is not successful" in raw:
        return True
    if "status=400" in raw and "response status" in raw:
        return True
    markers = (
        "invalidsessionkey",
        "invalid sessionkey",
        "invalid session key",
        "sessionkey is invalid",
        "invalid_access_token",
        "invalid accesstoken",
        "invalid access token",
    )
    return any(marker in raw for marker in markers)


def resolve_cloud_impl(env: Optional[Dict[str, str]] = None) -> str:
    """Resolve the cloud/share implementation switch.

    Values: auto (Python first, Node only if Python modules are unavailable),
    python (never touch Node), node (legacy Node path). Invalid/blank -> auto.
    """
    source = env if isinstance(env, dict) else os.environ
    raw = str(source.get(CLOUD_IMPL_ENV_VAR, "auto") or "").strip().lower()
    aliases = {"py": "python", "js": "node", "javascript": "node", "": "auto"}
    raw = aliases.get(raw, raw)
    if raw not in CLOUD_IMPL_CHOICES:
        _LOGGER.warning("未知 %s=%r，回退 auto", CLOUD_IMPL_ENV_VAR, raw)
        return "auto"
    return raw

@dataclass
class ResolvedFile:
    """分享解析出的文件项。"""

    file_id: str
    name: str
    size: int
    is_folder: bool
    # 百度网盘会带网盘内路径；天翼解析默认留空
    path: str = ""
    folder_path: str = ""

    def to_dict(self) -> Dict[str, object]:
        """转字典给前端使用。"""
        return asdict(self)


@dataclass
class ResolvedShare:
    """分享解析结果。"""

    share_code: str
    share_id: str
    pwd: str
    files: List[ResolvedFile]
    diagnostics: Dict[str, object] = field(default_factory=dict)

    def to_dict(self) -> Dict[str, object]:
        """转字典给前端使用。"""
        return {
            "share_code": self.share_code,
            "share_id": self.share_id,
            "pwd": self.pwd,
            "files": [f.to_dict() for f in self.files],
            "diagnostics": self.diagnostics,
        }


@dataclass(frozen=True)
class ShareRequestProfile:
    """分享接口请求画像。"""

    name: str
    host: str
    endpoint: str
    method: str = "GET"
    use_form: bool = False


_SHARE_INFO_PROFILES: Tuple[ShareRequestProfile, ...] = (
    ShareRequestProfile(
        name="getShareInfoByCodeV2_get_cloud_query",
        host="cloud.189.cn",
        endpoint="/api/open/share/getShareInfoByCodeV2.action",
        method="GET",
        use_form=False,
    ),
    ShareRequestProfile(
        name="getShareInfoByCodeV2_post_cloud_form",
        host="cloud.189.cn",
        endpoint="/api/open/share/getShareInfoByCodeV2.action",
        method="POST",
        use_form=True,
    ),
    ShareRequestProfile(
        name="getShareInfoByCodeV2_post_api_form",
        host="api.cloud.189.cn",
        endpoint="/open/share/getShareInfoByCodeV2.action",
        method="POST",
        use_form=True,
    ),
)

_SHARE_CHECK_PROFILES: Tuple[ShareRequestProfile, ...] = (
    ShareRequestProfile(
        name="checkAccessCode_get_cloud_query",
        host="cloud.189.cn",
        endpoint="/api/open/share/checkAccessCode.action",
        method="GET",
        use_form=False,
    ),
    ShareRequestProfile(
        name="checkAccessCode_post_cloud_form",
        host="cloud.189.cn",
        endpoint="/api/open/share/checkAccessCode.action",
        method="POST",
        use_form=True,
    ),
    ShareRequestProfile(
        name="checkAccessCode_post_api_form",
        host="api.cloud.189.cn",
        endpoint="/open/share/checkAccessCode.action",
        method="POST",
        use_form=True,
    ),
)

_SHARE_LIST_PROFILES: Tuple[ShareRequestProfile, ...] = (
    ShareRequestProfile(
        name="listShareDir_get_cloud_query",
        host="cloud.189.cn",
        endpoint="/api/open/share/listShareDir.action",
        method="GET",
        use_form=False,
    ),
    ShareRequestProfile(
        name="listShareDir_get_api_query",
        host="api.cloud.189.cn",
        endpoint="/open/share/listShareDir.action",
        method="GET",
        use_form=False,
    ),
    ShareRequestProfile(
        name="listShareDir_post_cloud_form",
        host="cloud.189.cn",
        endpoint="/api/open/share/listShareDir.action",
        method="POST",
        use_form=True,
    ),
)


class TianyiApiError(RuntimeError):
    """天翼接口异常。"""

    def __init__(self, message: str, *, diagnostics: Optional[Dict[str, object]] = None):
        super().__init__(str(message))
        self.diagnostics: Dict[str, object] = diagnostics or {}


def parse_share_url(share_url: str) -> Tuple[str, str]:
    """解析分享链接，返回 share_code 与 pwd。"""
    raw = (share_url or "").strip()
    if not raw:
        raise TianyiApiError("分享链接为空")
    parsed = urlparse(raw)
    host = (parsed.netloc or "").lower()
    if host not in {"cloud.189.cn", "www.cloud.189.cn"}:
        raise TianyiApiError("链接格式无效，仅支持 cloud.189.cn 分享链接")
    path_parts = [part for part in (parsed.path or "").split("/") if part]
    qs = parse_qs(parsed.query or "", keep_blank_values=True)
    pwd = (qs.get("pwd", [""])[0] or "").strip()

    # 新版网页分享：https://cloud.189.cn/web/share?code=XXXX
    if path_parts[:2] == ["web", "share"]:
        share_code = (qs.get("code", [""])[0] or "").strip()
        if not share_code:
            raise TianyiApiError("链接格式无效，缺少 shareCode")
        return share_code, pwd

    if len(path_parts) < 2 or path_parts[0] != "t":
        raise TianyiApiError("链接格式无效，缺少 shareCode")
    share_code = path_parts[1].strip()
    if not share_code:
        raise TianyiApiError("链接格式无效，shareCode 为空")
    return share_code, pwd


def _now_ms() -> int:
    """返回毫秒时间戳。"""
    return int(time.time() * 1000)


def _format_tianyi_login_date(moment: Optional[datetime] = None) -> str:
    """qrcodeLoginState 的 date：本地时间 ``YYYY-MM-DD%H:%M:%S.SSS``（无日期间隔）。"""
    value = moment or datetime.now()
    return f"{value.strftime('%Y-%m-%d%H:%M:%S')}.{value.microsecond // 1000:03d}"


def _parse_qr_login_page_params(login_page_url: str, body: str = "") -> Tuple[str, str, str]:
    """从最终登录页 URL（优先）或旧版页内变量提取 ``appId/lt/reqId``。"""
    query = parse_qs(urlparse(str(login_page_url or "")).query or "", keep_blank_values=True)

    def _pick(key: str) -> str:
        return str((query.get(key) or [""])[0] or "").strip()

    app_id, lt, req_id = _pick("appId"), _pick("lt"), _pick("reqId")
    if (not lt or not req_id) and body:
        text = str(body)
        for name, pattern in (
            ("lt", r"""lt\s*=\s*["']([^"']+)["']"""),
            ("reqId", r"""reqId\s*=\s*["']([^"']+)["']"""),
        ):
            match = re.search(pattern, text)
            if not match:
                continue
            if name == "lt":
                lt = lt or str(match.group(1) or "").strip()
            else:
                req_id = req_id or str(match.group(1) or "").strip()
        if not app_id:
            match = re.search(r"""appKey\s*=\s*["']([^"']+)["']""", text)
            if match:
                app_id = str(match.group(1) or "").strip()
    return app_id, lt, req_id


def _qr_result_is_success(value: object) -> bool:
    """兼容 result 为 0 / "0" / 缺失，以及布尔 False。"""
    if value is None or value == "":
        return True
    if isinstance(value, bool):
        return not value
    return str(value).strip() in {"0", "false", "False"}


def _qr_bool_text(value: object) -> str:
    """把 appConf 的布尔/字符串字段规范成表单所需的 ``true/false``。"""
    if isinstance(value, bool):
        return "true" if value else "false"
    return "true" if str(value or "").strip().lower() in {"true", "1", "yes"} else "false"


# 官方 PC 扫码登录（2026-12 现网）参数：登录入口 / 二维码 / 轮询 / 换票必须全程一致。
TIANYI_QR_APP_ID = "9317140619"
TIANYI_QR_LOGIN_CLIENT_TYPE = "10020"  # unifyLoginForPC / 密码登录
TIANYI_QR_CLIENT_TYPE = "1"  # qrcodeLoginState 专用（与 10020 不同）
TIANYI_PC_CLIENT_TYPE = "TELEPC"  # getSessionForPC（与 OpenList PR #3105 一致）
TIANYI_PC_VERSION = "7.2.4.0"
TIANYI_PC_CHANNEL_ID = "web_cloud.189.cn"
TIANYI_QR_RETURN_URL = "https://m.cloud.189.cn/zhuanti/2020/loginErrorPc/index.html"
TIANYI_QR_LOGIN_URL = "https://cloud.189.cn/api/portal/unifyLoginForPC.action"
TIANYI_QR_APP_CONF_URL = "https://open.e.189.cn/api/logbox/oauth2/appConf.do"
TIANYI_QR_UUID_URL = "https://open.e.189.cn/api/logbox/oauth2/getUUID.do"
TIANYI_QR_STATE_URL = "https://open.e.189.cn/api/logbox/oauth2/qrcodeLoginState.do"
TIANYI_QR_IMAGE_URL = "https://open.e.189.cn/api/logbox/oauth2/image.do"
TIANYI_QR_SESSION_URL = "https://api.cloud.189.cn/getSessionForPC.action"
TIANYI_QR_SSO_LOGIN_URL = "https://cloud.189.cn/api/portal/ssoLogin.action"
TIANYI_QR_SSO_LOGIN_FALLBACK_URL = "https://cloud.189.cn/ssoLogin.action"
TIANYI_QR_MAIN_URL = "https://cloud.189.cn/web/main.action"
TIANYI_QR_UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/131.0.0.0 Safari/537.36"
TIANYI_USER_FINGER_FILE = "tianyi_user_finger.txt"

# finalize / 子请求预算：前端每轮 poll 约 30s，失败 3 次即终态；总预算必须明显小于它。
QR_LOGIN_FINALIZE_TIMEOUT_SECONDS = 20.0
QR_LOGIN_VERIFY_TIMEOUT_SECONDS = 5.0
QR_FAST_HTTP_TIMEOUT = aiohttp.ClientTimeout(total=7)

# 二维码图片的魔数 → MIME。远端 Content-Type 经常把 PNG 标成 image/jpeg，
# 这里按字节纠正；也兼容远端直接带 charset 等参数（aiohttp web.Response 会拒绝）。
_IMAGE_MAGIC_PREFIXES = (
    (b"\x89PNG\r\n\x1a\n", "image/png"),
    (b"\xff\xd8\xff", "image/jpeg"),
    (b"GIF87a", "image/gif"),
    (b"GIF89a", "image/gif"),
)


def _sniff_image_content_type(body: bytes, declared: str = "") -> str:
    """返回二维码图片的正确 Content-Type：优先按魔数，无法识别时回退声明的 image/*。"""
    raw = bytes(body or b"")
    for prefix, content_type in _IMAGE_MAGIC_PREFIXES:
        if raw.startswith(prefix):
            return content_type
    if raw[:4] == b"RIFF" and raw[8:12] == b"WEBP":
        return "image/webp"
    declared_main = str(declared or "").split(";", 1)[0].strip().lower()
    if declared_main.startswith("image/") and len(declared_main) > len("image/"):
        return declared_main
    return "application/octet-stream"


def _get_json_value(payload: Dict[str, object], *keys: str) -> str:
    """按候选键提取字符串值。"""
    lower_map: Dict[str, object] = {}
    for raw_key, raw_value in payload.items():
        lower_map[str(raw_key).strip().lower()] = raw_value
    for key in keys:
        value = payload.get(key)
        if value is None:
            value = lower_map.get(str(key).strip().lower())
        if value is None:
            continue
        text = str(value).strip()
        if text:
            return text
    target_keys = {str(key).strip().lower() for key in keys if str(key).strip()}
    if not target_keys:
        return ""
    stack: List[object] = [payload]
    visited_ids = set()
    while stack:
        current = stack.pop()
        obj_id = id(current)
        if obj_id in visited_ids:
            continue
        visited_ids.add(obj_id)
        if isinstance(current, dict):
            for raw_key, raw_value in current.items():
                key_name = str(raw_key).strip().lower()
                if key_name in target_keys:
                    text = str(raw_value or "").strip()
                    if text:
                        return text
                if isinstance(raw_value, (dict, list)):
                    stack.append(raw_value)
        elif isinstance(current, list):
            for item in current:
                if isinstance(item, (dict, list)):
                    stack.append(item)
    return ""


def _parse_int(value: object, default: int = 0) -> int:
    """解析整数。"""
    try:
        return int(str(value))
    except Exception:
        return default


def _as_optional_int(value: object) -> Optional[int]:
    """解析可选整数。"""
    try:
        if value is None:
            return None
        text = str(value).strip()
        if not text:
            return None
        return int(text)
    except Exception:
        return None


def _extract_api_error(payload: Dict[str, object]) -> str:
    """提取接口错误码与错误文案。"""
    if not isinstance(payload, dict):
        return ""
    code = _get_json_value(payload, "res_code", "resCode", "code", "errorCode")
    message = _get_json_value(
        payload,
        "res_message",
        "resMessage",
        "msg",
        "message",
        "errorMsg",
        "errorMessage",
        "desc",
        "description",
    )
    if code and message:
        return f"code={code}, msg={message}"
    if message:
        return message
    if code:
        return f"code={code}"
    return ""


def _short_text(text: str, limit: int = 280) -> str:
    """裁剪长文本并转单行，避免日志污染。"""
    raw = str(text or "").replace("\r", "\\r").replace("\n", "\\n")
    if len(raw) <= limit:
        return raw
    return raw[:limit] + "..."


def _normalize_json_payload(data: object) -> Dict[str, object]:
    """把接口返回统一规整为字典结构。"""
    if isinstance(data, dict):
        return data

    if isinstance(data, list):
        if len(data) == 1 and isinstance(data[0], dict):
            return data[0]
        return {"_raw_list": data}

    if isinstance(data, str):
        raw = str(data or "").strip()
        if not raw:
            return {"_raw_text": ""}

        if raw.startswith("<"):
            xml_payload = _try_parse_xml_payload(raw)
            if isinstance(xml_payload, dict):
                return xml_payload

        jsonp_match = _JSONP_RE.match(raw)
        if jsonp_match:
            inner = str(jsonp_match.group("body") or "").strip()
            try:
                return _normalize_json_payload(json.loads(inner))
            except Exception:
                pass

        if raw.startswith("{") or raw.startswith("["):
            try:
                return _normalize_json_payload(json.loads(raw))
            except Exception:
                pass

        return {"message": raw, "_raw_text": raw}

    return {"value": data}


def _find_nested_value(payload: Dict[str, object], *keys: str) -> object:
    """在任意层级查找目标键对应的值。"""
    target_keys = {str(key).strip().lower() for key in keys if str(key).strip()}
    if not target_keys:
        return None

    stack: List[object] = [payload]
    visited_ids = set()
    while stack:
        current = stack.pop()
        obj_id = id(current)
        if obj_id in visited_ids:
            continue
        visited_ids.add(obj_id)

        if isinstance(current, dict):
            for raw_key, raw_value in current.items():
                key_name = str(raw_key).strip().lower()
                if key_name in target_keys:
                    return raw_value
                if isinstance(raw_value, (dict, list)):
                    stack.append(raw_value)
        elif isinstance(current, list):
            for item in current:
                if isinstance(item, (dict, list)):
                    stack.append(item)
    return None


def _extract_share_id_from_text(raw_text: str) -> str:
    """从文本（HTML/URL）中提取 shareId。"""
    text = str(raw_text or "")
    if not text:
        return ""
    for pattern in _SHARE_ID_PATTERNS:
        match = pattern.search(text)
        if not match:
            continue
        share_id = str(match.group("id") or "").strip()
        if share_id:
            return share_id
    return ""


def _append_attempt(
    attempts: List[Dict[str, object]],
    *,
    step: str,
    endpoint: str,
    ok: bool,
    message: str = "",
    share_id: str = "",
    host: str = "",
    method: str = "",
    profile: str = "",
    status: Optional[int] = None,
    body_type: str = "",
    body_preview: str = "",
) -> None:
    """记录 shareId 解析尝试，便于最终诊断。"""
    item: Dict[str, object] = {
        "step": str(step or ""),
        "endpoint": str(endpoint or ""),
        "ok": bool(ok),
    }
    if message:
        item["message"] = _short_text(message, 320)
    if share_id:
        item["share_id"] = str(share_id)
    if host:
        item["host"] = str(host)
    if method:
        item["method"] = str(method).upper()
    if profile:
        item["profile"] = str(profile)
    if status is not None:
        item["status"] = int(status)
    if body_type:
        item["body_type"] = str(body_type)
    if body_preview:
        item["body_preview"] = _short_text(body_preview, 320)
    attempts.append(item)


def _detect_body_type(raw_text: str) -> str:
    """识别响应体类型。"""
    stripped = str(raw_text or "").strip()
    if not stripped:
        return "empty"
    lower = stripped[:128].lower()
    if stripped.startswith("{") or stripped.startswith("["):
        return "json"
    if _JSONP_RE.match(stripped):
        return "jsonp"
    if stripped.startswith("<"):
        if "<!doctype html" in lower or "<html" in lower:
            return "html"
        return "xml"
    return "text"


def _share_browser_headers(
    cookie: str,
    *,
    referer_url: str,
    use_form: bool,
    include_sign_type: bool,
) -> Dict[str, str]:
    """构建分享接口浏览器画像请求头。"""
    headers: Dict[str, str] = {
        "User-Agent": _DEFAULT_BROWSER_UA,
        "Cookie": str(cookie or ""),
        # 与 Gamebox 保持一致，降低服务端返回空体概率。
        "Accept": "application/json;charset=UTF-8",
        "Referer": str(referer_url or "https://cloud.189.cn/"),
    }
    if include_sign_type:
        headers["Sign-Type"] = "1"
    if use_form:
        headers["Content-Type"] = "application/x-www-form-urlencoded; charset=UTF-8"
    return headers


def _build_profile_url(profile: ShareRequestProfile, query_params: Dict[str, str]) -> str:
    """按画像与 query 参数构建 URL。"""
    url = f"https://{profile.host}{profile.endpoint}"
    if query_params:
        url = url + "?" + urlencode(query_params)
    return url


async def _request_share_profile(
    session: aiohttp.ClientSession,
    *,
    cookie: str,
    profile: ShareRequestProfile,
    query_params: Optional[Dict[str, str]] = None,
    form_params: Optional[Dict[str, str]] = None,
    referer_url: str,
    allow_redirects: bool = True,
) -> Tuple[Dict[str, object], Dict[str, object]]:
    """按请求画像请求分享接口并返回 payload + 诊断元信息。"""
    method = str(profile.method or "GET").strip().upper() or "GET"
    query_data = {str(k): str(v) for k, v in (query_params or {}).items() if v is not None}
    form_data = {str(k): str(v) for k, v in (form_params or {}).items() if v is not None}
    url = _build_profile_url(profile, query_data if method == "GET" else {})

    include_sign_type = "listShareDir.action" in str(profile.endpoint or "")
    req_kwargs: Dict[str, object] = {
        "headers": _share_browser_headers(
            cookie,
            referer_url=referer_url,
            use_form=bool(profile.use_form),
            include_sign_type=include_sign_type,
        ),
        "allow_redirects": bool(allow_redirects),
    }
    if method != "GET":
        if profile.use_form:
            req_kwargs["data"] = form_data or query_data
        elif query_data:
            url = _build_profile_url(profile, query_data)
            if form_data:
                req_kwargs["data"] = form_data
        elif form_data:
            req_kwargs["data"] = form_data

    meta: Dict[str, object] = {
        "host": profile.host,
        "method": method,
        "profile": profile.name,
        "endpoint": profile.endpoint,
        "status": 0,
        "body_type": "empty",
        "body_preview": "",
    }

    try:
        async with session.request(method, url, **req_kwargs) as resp:
            raw_text = await resp.text()
            body_type = _detect_body_type(raw_text)
            body_preview = _short_text(raw_text, 320)
            meta.update(
                {
                    "status": int(resp.status),
                    "body_type": body_type,
                    "body_preview": body_preview,
                }
            )

            if resp.status >= 400:
                raise TianyiApiError(
                    f"请求失败 status={resp.status} endpoint={profile.endpoint}",
                    diagnostics=dict(meta),
                )

            if not str(raw_text or "").strip():
                raise TianyiApiError(
                    f"响应体为空 endpoint={profile.endpoint} status={resp.status}",
                    diagnostics=dict(meta),
                )

            payload = _normalize_json_payload(raw_text)
            if not isinstance(payload, dict):
                raise TianyiApiError(
                    f"接口返回格式异常 endpoint={profile.endpoint} type={type(payload).__name__}",
                    diagnostics=dict(meta),
                )
            return payload, meta
    except TianyiApiError:
        raise
    except aiohttp.ClientConnectorCertificateError as exc:
        raise TianyiApiError(f"TLS证书校验失败: {exc}", diagnostics=dict(meta)) from exc
    except aiohttp.ClientSSLError as exc:
        raise TianyiApiError(f"TLS连接失败: {exc}", diagnostics=dict(meta)) from exc
    except aiohttp.ClientError as exc:
        raise TianyiApiError(f"网络请求失败: {exc}", diagnostics=dict(meta)) from exc


async def _fetch_share_id_from_share_page(
    session: aiohttp.ClientSession,
    *,
    share_code: str,
    pwd: str,
    cookie: str,
) -> str:
    """访问分享落地页，尝试从 HTML 中提取 shareId。"""
    params: Dict[str, str] = {}
    if pwd:
        params["pwd"] = pwd
    page_url = f"https://cloud.189.cn/t/{share_code}"
    if params:
        page_url = page_url + "?" + urlencode(params)

    try:
        async with session.get(
            page_url,
            headers=_share_browser_headers(
                cookie,
                referer_url="https://cloud.189.cn/",
                use_form=False,
                include_sign_type=False,
            ),
            allow_redirects=True,
        ) as resp:
            text = await resp.text()
            if resp.status >= 400:
                raise TianyiApiError(
                    f"分享页请求失败 status={resp.status} endpoint={urlparse(page_url).path or page_url}"
                )
            share_id = _extract_share_id_from_text(text)
            if not share_id:
                share_id = _extract_share_id_from_text(str(resp.url))
            if share_id:
                return share_id
            raise TianyiApiError(
                "分享页解析失败：未找到shareId"
                + f" endpoint={urlparse(page_url).path or page_url} body={_short_text(text)}"
            )
    except aiohttp.ClientConnectorCertificateError as exc:
        raise TianyiApiError(f"TLS证书校验失败: {exc}") from exc
    except aiohttp.ClientSSLError as exc:
        raise TianyiApiError(f"TLS连接失败: {exc}") from exc
    except aiohttp.ClientError as exc:
        raise TianyiApiError(f"网络请求失败: {exc}") from exc


def _plugin_root() -> Path:
    """插件根目录：优先 Decky 注入的环境变量，其次按本文件位置推断。"""
    plugin_dir = str(os.environ.get("DECKY_PLUGIN_DIR", "") or "").strip()
    if plugin_dir:
        return Path(plugin_dir)
    # py_modules/tianyi_client.py -> plugin_root
    return Path(__file__).resolve().parents[1]


def _runtime_arch() -> str:
    """把 platform.machine() 归一成运行时目录使用的架构名。"""
    machine = str(platform.machine() or "").strip().lower()
    if machine in {"x86_64", "amd64"}:
        return "x86_64"
    if machine in {"aarch64", "arm64"}:
        return "aarch64"
    return machine


def _resolve_node_binary() -> str:
    """解析 node 可执行文件：内置运行时 > 系统 PATH。

    SteamOS 默认不带 node，因此优先使用 `defaults/runtime/node/<arch>/bin/node`
    （由 scripts/fetch_runtime.sh 下载），失败再回退系统命令。
    """
    env_path = str(os.getenv("FREEDECKCY_NODE_BIN") or "").strip()
    if env_path and os.path.isfile(env_path):
        try:
            if not os.access(env_path, os.X_OK):
                os.chmod(env_path, 0o755)
        except Exception:
            pass
        if os.access(env_path, os.X_OK):
            return env_path

    root = _plugin_root()
    arch = _runtime_arch()
    candidates: List[Path] = []
    for parts in (
        ("runtime", "node", arch, "bin", "node"),
        ("node", arch, "bin", "node"),
        ("node", "bin", "node"),
    ):
        # defaults/ 优先；Store 构建会把 defaults/ 内容铺平到插件根，再回退 root/<rel>。
        candidates.extend(store_paths.defaults_candidates(root, *parts))
    for candidate in candidates:
        try:
            if candidate.is_file():
                if not os.access(str(candidate), os.X_OK):
                    os.chmod(str(candidate), 0o755)
                if os.access(str(candidate), os.X_OK):
                    return str(candidate)
        except Exception:
            continue

    system_path = shutil.which("node")
    if system_path:
        return system_path
    raise TianyiApiError(
        "未找到 node 运行时：请先执行 `make runtime`（或安装 node>=18），"
        "也可用环境变量 FREEDECKCY_NODE_BIN 指定路径"
    )


def _get_js_share_resolver_path() -> str:
    """定位 JS 分享解析器路径。"""
    candidates: List[Path] = []

    plugin_dir = str(os.environ.get("DECKY_PLUGIN_DIR", "") or "").strip()
    if plugin_dir:
        candidates.append(Path(plugin_dir, *_JS_SHARE_RESOLVER_RELATIVE_PATH))

    # py_modules/tianyi_client.py -> plugin_root/py_modules/node_fallback/tianyi_share_resolver.js
    candidates.append(Path(__file__).resolve().parents[1].joinpath(*_JS_SHARE_RESOLVER_RELATIVE_PATH))

    for candidate in candidates:
        try:
            if candidate.is_file():
                if not os.access(str(candidate), os.X_OK):
                    os.chmod(str(candidate), 0o755)
                if os.access(str(candidate), os.X_OK):
                    return str(candidate)
        except Exception:
            continue
    return ""


def _build_resolved_share_from_payload(data: Dict[str, object]) -> ResolvedShare:
    """将 JS 解析器返回值转换为 ResolvedShare。"""
    if not isinstance(data, dict):
        raise TianyiApiError("JS 解析器返回格式异常")

    share_code = str(data.get("share_code", "") or "").strip()
    share_id = str(data.get("share_id", "") or "").strip()
    pwd = str(data.get("pwd", "") or "").strip()
    if not share_code or not share_id:
        raise TianyiApiError("JS 解析器返回缺少 share_code/share_id")

    files_raw = data.get("files")
    files: List[ResolvedFile] = []
    if isinstance(files_raw, list):
        for item in files_raw:
            if not isinstance(item, dict):
                continue
            file_id = str(item.get("file_id", "") or "").strip()
            if not file_id:
                continue
            name = str(item.get("name", "") or "").strip() or f"file-{file_id}"
            size = _parse_int(item.get("size", 0), 0)
            is_folder = bool(item.get("is_folder", False))
            relative_path = str(item.get("path", "") or item.get("relative_path", "") or "").strip()
            folder_path = str(item.get("folder_path", "") or "").strip()
            files.append(
                ResolvedFile(
                    file_id=file_id,
                    name=name,
                    size=max(0, size),
                    is_folder=is_folder,
                    path=relative_path,
                    folder_path=folder_path,
                )
            )

    return ResolvedShare(
        share_code=share_code,
        share_id=share_id,
        pwd=pwd,
        files=files,
    )


async def _resolve_share_via_js(
    share_url: str, cookie: str, *, target_name: str = ""
) -> ResolvedShare:
    """使用 JS 版链路解析分享（复刻 GameBox 顺序）。"""
    script_path = _get_js_share_resolver_path()
    if not script_path:
        raise TianyiApiError("JS 解析器不存在")

    payload_obj: Dict[str, object] = {
        "share_url": str(share_url or "").strip(),
        "cookie": str(cookie or "").strip(),
    }
    if target_name:
        payload_obj["target_name"] = str(target_name)
    payload = json.dumps(payload_obj, ensure_ascii=False).encode("utf-8")

    def _build_node_env() -> Dict[str, str]:
        env: Dict[str, str] = {}
        for key, value in os.environ.items():
            k = str(key or "").strip()
            if not k:
                continue
            env[k] = str(value or "")

        # Decky/打包环境可能注入 _MEI 临时库路径，导致 node 链接到错误 libcrypto。
        ld_orig = str(env.get("LD_LIBRARY_PATH_ORIG", "") or "").strip()
        if ld_orig:
            env["LD_LIBRARY_PATH"] = ld_orig
        else:
            env.pop("LD_LIBRARY_PATH", None)

        env.pop("PYTHONHOME", None)
        env.pop("PYTHONPATH", None)
        env.pop("_MEIPASS2", None)

        if not str(env.get("PATH", "")).strip():
            env["PATH"] = "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"
        return env

    node_env = _build_node_env()
    node_binary = _resolve_node_binary()

    def _run_node() -> subprocess.CompletedProcess[bytes]:
        return subprocess.run(
            [node_binary, script_path],
            input=payload,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=node_env,
            check=False,
            timeout=28.0,
        )

    try:
        completed = await asyncio.to_thread(_run_node)
    except FileNotFoundError as exc:
        raise TianyiApiError(f"node 运行时不可用: {node_binary}") from exc
    except subprocess.TimeoutExpired as exc:
        raise TianyiApiError("JS 解析器执行超时") from exc
    except Exception as exc:
        raise TianyiApiError(f"启动 JS 解析器失败: {exc}") from exc

    raw_out = bytes(completed.stdout or b"").decode("utf-8", errors="ignore").strip()
    raw_err = bytes(completed.stderr or b"").decode("utf-8", errors="ignore").strip()

    if int(completed.returncode or 0) != 0:
        raise TianyiApiError(f"JS 解析器执行失败: {raw_err or f'code={completed.returncode}'}")
    if not raw_out:
        raise TianyiApiError(f"JS 解析器无输出: {raw_err or 'empty_stdout'}")

    try:
        result = json.loads(raw_out)
    except Exception as exc:
        raise TianyiApiError(f"JS 解析器输出非 JSON: {exc}; out={_short_text(raw_out)}") from exc

    if not isinstance(result, dict):
        raise TianyiApiError("JS 解析器输出结构异常")

    ok = bool(result.get("ok", False))
    if not ok:
        error_message = str(result.get("error", "") or "JS 解析失败").strip()
        diagnostics = result.get("diagnostics")
        if isinstance(diagnostics, dict) and diagnostics:
            raise TianyiApiError(error_message, diagnostics=diagnostics)
        raise TianyiApiError(error_message)

    data = result.get("data")
    if not isinstance(data, dict):
        raise TianyiApiError("JS 解析器缺少 data")
    return _build_resolved_share_from_payload(data)


def _headers(cookie: str) -> Dict[str, str]:
    """构建基础请求头。"""
    return {
        "User-Agent": _DEFAULT_BROWSER_UA,
        "Cookie": cookie,
        "Accept": "application/json, text/plain, */*",
    }


def _tls_ca_candidates() -> List[str]:
    """返回按优先级排列的 CA 候选文件（已去重）。"""
    # 内置 CA 优先：部分 Decky 环境会把 SSL_CERT_FILE 指向不完整 CA，
    # 若先读环境变量会导致 GitHub 证书链验证失败。
    candidates: List[str] = [str(Path(__file__).resolve().with_name("cacert.pem"))]
    for env_var in ("FREEDECKCY_TLS_CA_FILE", "SSL_CERT_FILE"):
        env_cert_file = str(os.environ.get(env_var, "") or "").strip()
        if env_cert_file:
            candidates.append(env_cert_file)
    candidates.extend(list(TLS_CA_CANDIDATE_FILES))
    try:
        import certifi  # type: ignore

        certifi_path = str(certifi.where() or "").strip()
        if certifi_path:
            candidates.append(certifi_path)
    except Exception:
        pass
    dedup: List[str] = []
    seen = set()
    for raw in candidates:
        path = os.path.realpath(os.path.expanduser(str(raw).strip()))
        if not path or path in seen:
            continue
        seen.add(path)
        dedup.append(path)
    return dedup


def describe_tls_context() -> Dict[str, Any]:
    """返回当前 TLS CA 选择与校验状态，供自检/诊断使用。"""
    candidates = _tls_ca_candidates()
    selected = next((path for path in candidates if os.path.isfile(path)), "")
    context = _build_tls_context()
    verify_mode = str(getattr(getattr(context, "verify_mode", None), "name", "") or "")
    return {
        "selected_ca_file": selected or "system_default",
        "candidates": candidates,
        "bundled_ca": str(Path(__file__).resolve().with_name("cacert.pem")),
        "ca_count": len(context.get_ca_certs()),
        "verify_mode": verify_mode,
        "insecure": verify_mode == "CERT_NONE",
    }


def _build_tls_context() -> ssl.SSLContext:
    """构建统一 TLS 上下文，兼容 SteamOS 证书链差异。"""
    candidates = _tls_ca_candidates()

    dedup: List[str] = []
    seen = set()
    for raw in candidates:
        path = os.path.realpath(os.path.expanduser(str(raw).strip()))
        if not path or path in seen:
            continue
        seen.add(path)
        dedup.append(path)

    for path in dedup:
        if not os.path.isfile(path):
            continue
        try:
            return ssl.create_default_context(cafile=path)
        except Exception:
            continue

    context = ssl.create_default_context()

    # 仅用于紧急排障，默认保持证书校验开启。
    insecure_flag = str(os.environ.get("FREEDECKCY_QR_INSECURE_TLS", "") or "").strip().lower()
    if insecure_flag in {"1", "true", "yes"}:
        context.check_hostname = False
        context.verify_mode = ssl.CERT_NONE
    return context


def build_tls_context() -> ssl.SSLContext:
    """公开的 TLS 上下文入口，诊断与下载共用同一 CA 选择逻辑。"""
    return _build_tls_context()


def make_aiohttp_connector() -> Optional[aiohttp.TCPConnector]:
    """优先构建带内置 CA 的 aiohttp 连接器；测试/受限环境回退 None。"""
    try:
        return aiohttp.TCPConnector(ssl=build_tls_context())
    except Exception:
        return None


def _create_session(*, timeout: aiohttp.ClientTimeout) -> aiohttp.ClientSession:
    """创建带 TLS 修复的会话。"""
    connector = aiohttp.TCPConnector(ssl=_build_tls_context())
    return aiohttp.ClientSession(timeout=timeout, connector=connector)


def _strip_xml_tag(tag: str) -> str:
    """去掉 XML 标签命名空间前缀。"""
    text = str(tag or "")
    if "}" in text:
        return text.split("}", 1)[1]
    return text


def _xml_node_to_value(node: ET.Element) -> object:
    """递归把 XML 节点转换为字典/文本。"""
    children = list(node)
    if not children:
        return (node.text or "").strip()

    payload: Dict[str, object] = {}
    for child in children:
        key = _strip_xml_tag(child.tag)
        value = _xml_node_to_value(child)
        if key in payload:
            current = payload[key]
            if isinstance(current, list):
                current.append(value)
            else:
                payload[key] = [current, value]
        else:
            payload[key] = value
    return payload


def _merge_xml_value(payload: Dict[str, object], key: str, value: object) -> None:
    """合并重复 XML 节点。"""
    if key in payload:
        current = payload[key]
        if isinstance(current, list):
            current.append(value)
        else:
            payload[key] = [current, value]
        return
    payload[key] = value


def _try_parse_xml_payload_fallback(text: str) -> Optional[Dict[str, object]]:
    """在缺少 xml.etree 时，使用轻量规则解析 XML。"""
    raw = str(text or "").strip()
    if not raw.startswith("<"):
        return None

    def _parse_fragment(fragment: str) -> Optional[Dict[str, object]]:
        matches = list(_XML_TOKEN_RE.finditer(fragment))
        if not matches:
            return None

        payload: Dict[str, object] = {}
        for match in matches:
            tag = _strip_xml_tag(match.group("tag"))
            body = str(match.group("body") or "").strip()
            nested = _parse_fragment(body)
            value: object = nested if isinstance(nested, dict) and nested else html.unescape(body)
            _merge_xml_value(payload, tag, value)
        return payload

    parsed = _parse_fragment(raw)
    if not parsed:
        return None
    if len(parsed) == 1:
        only_key = next(iter(parsed.keys()))
        only_value = parsed[only_key]
        if isinstance(only_value, dict):
            return only_value
    return parsed


def _try_parse_xml_payload(text: str) -> Optional[Dict[str, object]]:
    """尝试解析 XML 文本为字典。"""
    raw = str(text or "").strip()
    if not raw.startswith("<"):
        return None
    if ET is None:
        return _try_parse_xml_payload_fallback(raw)
    try:
        root = ET.fromstring(raw)
    except Exception:
        return _try_parse_xml_payload_fallback(raw)

    value = _xml_node_to_value(root)
    if isinstance(value, dict):
        return value
    return {_strip_xml_tag(root.tag): value}


async def _json_get(
    session: aiohttp.ClientSession,
    url: str,
    cookie: str,
    *,
    allow_redirects: bool = False,
) -> Dict[str, object]:
    """执行 GET 并返回 JSON。"""
    try:
        async with session.get(
            url,
            headers=_headers(cookie),
            allow_redirects=allow_redirects,
        ) as resp:
            raw_text = await resp.text()
            if resp.status >= 400:
                raise TianyiApiError(
                    f"请求失败 status={resp.status} endpoint={urlparse(url).path or url} body={_short_text(raw_text)}"
                )
            if not str(raw_text or "").strip():
                raise TianyiApiError(
                    f"响应体为空 endpoint={urlparse(url).path or url} status={resp.status}"
                )
            try:
                data = json.loads(raw_text)
            except Exception as exc:
                xml_payload = _try_parse_xml_payload(raw_text)
                if isinstance(xml_payload, dict):
                    return xml_payload
                raise TianyiApiError(
                    "响应解析失败（JSON/XML均不可用）"
                    + f" endpoint={urlparse(url).path or url} status={resp.status}: {exc}; body={_short_text(raw_text)}"
                ) from exc

            if not isinstance(data, dict):
                _LOGGER.warning(
                    "天翼接口返回非对象JSON: endpoint=%s type=%s body=%s",
                    urlparse(url).path or url,
                    type(data).__name__,
                    _short_text(raw_text),
                )
            payload = _normalize_json_payload(data)
            if not isinstance(payload, dict):
                raise TianyiApiError(
                    f"接口返回格式异常 endpoint={urlparse(url).path or url} type={type(data).__name__}"
                )
            return payload
    except aiohttp.ClientConnectorCertificateError as exc:
        raise TianyiApiError(f"TLS证书校验失败: {exc}") from exc
    except aiohttp.ClientSSLError as exc:
        raise TianyiApiError(f"TLS连接失败: {exc}") from exc
    except aiohttp.ClientError as exc:
        raise TianyiApiError(f"网络请求失败: {exc}") from exc


def _is_success(payload: Dict[str, object]) -> bool:
    """兼容多种成功标识。"""
    status = _get_json_value(payload, "res_code", "resCode", "status", "result")
    if status in {"0", "SUCCESS", "success", "200"}:
        return True
    if payload.get("success") is True:
        return True
    success_text = _get_json_value(payload, "success")
    if success_text.lower() == "true":
        return True
    code = _get_json_value(payload, "code")
    if code in {"0", "200"}:
        return True
    # 部分接口成功时仅返回数据，不含 code。
    if _get_json_value(
        payload, "shareId", "shareID", "shareid", "userAccount", "userName", "name", "nickName", "loginName"
    ):
        return True
    stack: List[object] = [payload]
    visited_ids = set()
    while stack:
        current = stack.pop()
        obj_id = id(current)
        if obj_id in visited_ids:
            continue
        visited_ids.add(obj_id)
        if isinstance(current, dict):
            for raw_key, raw_value in current.items():
                if str(raw_key).strip().lower() == "filelistao":
                    return True
                if isinstance(raw_value, (dict, list)):
                    stack.append(raw_value)
        elif isinstance(current, list):
            for item in current:
                if isinstance(item, (dict, list)):
                    stack.append(item)
    return False


async def get_user_account(cookie: str) -> Optional[str]:
    """校验登录态并返回账号标识。

    只在服务端明确判定登录态失效时返回 None；网络/TLS/超时/5xx/未知响应会抛出异常，
    调用方必须保留本地登录态，不能把“暂时无法验证”当成“未登录”去清 Cookie。
    """
    cookie = (cookie or "").strip()
    if not cookie:
        return None

    brief_url = f"https://cloud.189.cn/api/portal/v2/getUserBriefInfo.action?noCache={_now_ms()}"
    portal_url = f"https://cloud.189.cn/api/open/user/getUserInfoForPortal.action?noCache={_now_ms()}"
    timeout = aiohttp.ClientTimeout(total=12)
    async with _create_session(timeout=timeout) as session:
        try:
            payload = await _json_get(session, brief_url, cookie, allow_redirects=False)
        except TianyiApiError as exc:
            if is_login_rejected_error(str(exc)):
                return None
            raise
        brief_has_session = bool(_get_json_value(payload, "sessionKey", "session_key"))
        if _is_success(payload) or brief_has_session:
            account = _get_json_value(
                payload, "userAccount", "userName", "name", "nickName", "loginName"
            )
            if account:
                return account
        elif not payload or is_login_rejected_error(json.dumps(payload, ensure_ascii=False)):
            return None
        else:
            raise TianyiApiError("登录态校验返回未知响应，暂无法确认登录状态")

        # 现网 brief info 可能只回 sessionKey；账号名在门户用户信息接口里。
        try:
            info = await _json_get(session, portal_url, cookie, allow_redirects=False)
        except TianyiApiError as exc:
            if is_login_rejected_error(str(exc)):
                return None
            raise
        account = _get_json_value(
            info, "userAccount", "userName", "loginName", "name", "nickName"
        )
        if account:
            return account
        if info and is_login_rejected_error(json.dumps(info, ensure_ascii=False)):
            return None
    raise TianyiApiError("门户用户信息缺少账号字段，暂无法确认登录状态")


async def _resolve_share_via_python(
    share_url: str, cookie: str, *, target_name: str = ""
) -> ResolvedShare:
    """Resolve a share with the pure-Python resolver."""
    from tianyi_share_resolver import resolve_share_result  # lazy import

    result = await resolve_share_result(share_url, cookie, target_name=str(target_name or ""))
    if not isinstance(result, dict) or not result.get("ok"):
        message = str((result or {}).get("message") or (result or {}).get("error") or "分享解析失败")
        diagnostics = (result or {}).get("diagnostics")
        raise TianyiApiError(
            message,
            diagnostics=diagnostics if isinstance(diagnostics, dict) else {},
        )
    return _build_resolved_share_from_payload(result.get("data"))


async def _resolve_share_fallback(
    share_url: str, cookie: str, *, target_name: str = ""
) -> ResolvedShare:
    """Dispatch share resolution according to FREEDECKCY_CLOUD_IMPL.

    auto: Python first, Node only when Python is unavailable or fails (read-only
    fallback). python: never touch Node. node: legacy path.
    """
    impl = resolve_cloud_impl()
    if impl == "node":
        if target_name:
            return await _resolve_share_via_js(share_url, cookie, target_name=target_name)
        return await _resolve_share_via_js(share_url, cookie)
    if impl == "python":
        if target_name:
            return await _resolve_share_via_python(share_url, cookie, target_name=target_name)
        return await _resolve_share_via_python(share_url, cookie)
    try:
        if target_name:
            return await _resolve_share_via_python(share_url, cookie, target_name=target_name)
        return await _resolve_share_via_python(share_url, cookie)
    except (ImportError, ModuleNotFoundError) as exc:
        _LOGGER.warning("纯 Python 分享解析不可用，回退 Node: %s", exc)
        if target_name:
            return await _resolve_share_via_js(share_url, cookie, target_name=target_name)
        return await _resolve_share_via_js(share_url, cookie)
    except TianyiApiError as exc:
        _LOGGER.info("纯 Python 分享解析失败，尝试 Node 只读兜底: %s", exc)
        if target_name:
            return await _resolve_share_via_js(share_url, cookie, target_name=target_name)
        return await _resolve_share_via_js(share_url, cookie)

async def resolve_share(
    share_url: str,
    cookie: str,
    *,
    target_name: str = "",
    max_pages: int = 40,
) -> ResolvedShare:
    """解析分享链接，返回分享文件清单。

    target_name 非空时会逐页向后查找该文件（模拟器资源一个分享可能含上千个 ROM），
    找到即停止；找不到则返回已扫描的文件，由调用方给出明确错误。
    """
    share_code, pwd = parse_share_url(share_url)
    timeout = aiohttp.ClientTimeout(total=20)
    no_cache = str(_now_ms())
    attempts: List[Dict[str, object]] = []
    referer_url = f"https://cloud.189.cn/t/{share_code}"
    if pwd:
        referer_url = referer_url + "?" + urlencode({"pwd": pwd})

    async with _create_session(timeout=timeout) as session:
        share_id = ""
        root_file_id = ""
        is_folder = False
        info_payload: Dict[str, object] = {}
        check_payload: Dict[str, object] = {}
        last_share_error = ""

        def _apply_info_payload(payload: Dict[str, object]) -> str:
            """把分享信息 payload 提取到上下文。"""
            nonlocal share_id, root_file_id, is_folder, info_payload
            if not isinstance(payload, dict):
                return ""

            if not info_payload:
                info_payload = payload

            payload_share_id = _get_json_value(payload, "shareId", "shareID", "shareid")
            if payload_share_id:
                share_id = payload_share_id

            payload_file_id = _get_json_value(payload, "fileId", "fileID", "fileid")
            if payload_file_id and not root_file_id:
                root_file_id = payload_file_id

            folder_value = _get_json_value(payload, "isFolder")
            if folder_value:
                is_folder = str(folder_value).lower() in {"1", "true"}

            return payload_share_id

        # 0) 先对齐 Gamebox：优先 checkAccessCode，再走 getShareInfoByCodeV2。
        if pwd and not share_id:
            check_params_primary = {"noCache": no_cache, "shareCode": share_code, "accessCode": pwd}
            for profile in _SHARE_CHECK_PROFILES:
                try:
                    payload, meta = await _request_share_profile(
                        session,
                        cookie=cookie,
                        profile=profile,
                        query_params=check_params_primary,
                        form_params=check_params_primary if profile.use_form else None,
                        referer_url=referer_url,
                        allow_redirects=True,
                    )
                    check_payload = payload
                    checked_share_id = _get_json_value(payload, "shareId", "shareID", "shareid")
                    if checked_share_id:
                        share_id = checked_share_id
                    detail = _extract_api_error(payload)
                    ok = bool(checked_share_id)
                    _append_attempt(
                        attempts,
                        step="check_access_code_primary",
                        endpoint=profile.endpoint,
                        ok=ok,
                        message=detail or ("未返回shareId" if not ok else ""),
                        share_id=checked_share_id,
                        host=str(meta.get("host", "")),
                        method=str(meta.get("method", "")),
                        profile=str(meta.get("profile", "")),
                        status=_as_optional_int(meta.get("status")),
                        body_type=str(meta.get("body_type", "")),
                        body_preview=str(meta.get("body_preview", "")),
                    )
                    if ok:
                        break
                    last_share_error = detail or "未返回shareId"
                except TianyiApiError as exc:
                    diag = exc.diagnostics if isinstance(exc.diagnostics, dict) else {}
                    _append_attempt(
                        attempts,
                        step="check_access_code_primary",
                        endpoint=str(diag.get("endpoint", profile.endpoint)),
                        ok=False,
                        message=str(exc),
                        host=str(diag.get("host", profile.host)),
                        method=str(diag.get("method", profile.method)),
                        profile=str(diag.get("profile", profile.name)),
                        status=_as_optional_int(diag.get("status")),
                        body_type=str(diag.get("body_type", "")),
                        body_preview=str(diag.get("body_preview", "")),
                    )
                    last_share_error = str(exc)

                if share_id:
                    break

        # 1) 主链路：按请求画像获取 getShareInfoByCodeV2。
        info_param_sets: List[Tuple[str, Dict[str, str]]] = []
        if pwd:
            info_param_sets.append(
                (
                    "info_with_access_code",
                    {"noCache": no_cache, "shareCode": share_code, "accessCode": pwd},
                )
            )
        info_param_sets.append(
            (
                "info_without_access_code",
                {"noCache": no_cache, "shareCode": share_code},
            )
        )

        for step_name, req_params in info_param_sets:
            if share_id and root_file_id:
                break
            for profile in _SHARE_INFO_PROFILES:
                try:
                    payload, meta = await _request_share_profile(
                        session,
                        cookie=cookie,
                        profile=profile,
                        query_params=req_params,
                        form_params=req_params if profile.use_form else None,
                        referer_url=referer_url,
                        allow_redirects=True,
                    )
                    payload_share_id = _apply_info_payload(payload)
                    detail = _extract_api_error(payload)
                    ok = bool(payload_share_id)
                    _append_attempt(
                        attempts,
                        step=step_name,
                        endpoint=profile.endpoint,
                        ok=ok,
                        message=detail or ("未返回shareId" if not ok else ""),
                        share_id=payload_share_id,
                        host=str(meta.get("host", "")),
                        method=str(meta.get("method", "")),
                        profile=str(meta.get("profile", "")),
                        status=_as_optional_int(meta.get("status")),
                        body_type=str(meta.get("body_type", "")),
                        body_preview=str(meta.get("body_preview", "")),
                    )
                    if ok:
                        break
                    last_share_error = detail or "未返回shareId"
                except TianyiApiError as exc:
                    diag = exc.diagnostics if isinstance(exc.diagnostics, dict) else {}
                    _append_attempt(
                        attempts,
                        step=step_name,
                        endpoint=str(diag.get("endpoint", profile.endpoint)),
                        ok=False,
                        message=str(exc),
                        host=str(diag.get("host", profile.host)),
                        method=str(diag.get("method", profile.method)),
                        profile=str(diag.get("profile", profile.name)),
                        status=_as_optional_int(diag.get("status")),
                        body_type=str(diag.get("body_type", "")),
                        body_preview=str(diag.get("body_preview", "")),
                    )
                    last_share_error = str(exc)

                if share_id:
                    break

        # 2) HTML 兜底：从分享落地页提取 shareId。
        if not share_id:
            try:
                html_share_id = await _fetch_share_id_from_share_page(
                    session,
                    share_code=share_code,
                    pwd=pwd,
                    cookie=cookie,
                )
                share_id = html_share_id
                if not root_file_id:
                    root_file_id = html_share_id
                if not info_payload:
                    is_folder = True
                _append_attempt(
                    attempts,
                    step="share_page_html",
                    endpoint=f"/t/{share_code}",
                    ok=True,
                    share_id=html_share_id,
                    host="cloud.189.cn",
                    method="GET",
                    profile="share_page_html",
                )
            except TianyiApiError as exc:
                _append_attempt(
                    attempts,
                    step="share_page_html",
                    endpoint=f"/t/{share_code}",
                    ok=False,
                    message=str(exc),
                    host="cloud.189.cn",
                    method="GET",
                    profile="share_page_html",
                )
                last_share_error = str(exc)

        # 3) checkAccessCode 辅助链路：按请求画像重试。
        if not share_id:
            check_params = {"noCache": no_cache, "shareCode": share_code, "accessCode": pwd}
            for profile in _SHARE_CHECK_PROFILES:
                try:
                    payload, meta = await _request_share_profile(
                        session,
                        cookie=cookie,
                        profile=profile,
                        query_params=check_params,
                        form_params=check_params if profile.use_form else None,
                        referer_url=referer_url,
                        allow_redirects=True,
                    )
                    check_payload = payload
                    checked_share_id = _get_json_value(payload, "shareId", "shareID", "shareid")
                    if checked_share_id:
                        share_id = checked_share_id
                    detail = _extract_api_error(payload)
                    ok = bool(checked_share_id)
                    _append_attempt(
                        attempts,
                        step="check_access_code_aux",
                        endpoint=profile.endpoint,
                        ok=ok,
                        message=detail or ("未返回shareId" if not ok else ""),
                        share_id=checked_share_id,
                        host=str(meta.get("host", "")),
                        method=str(meta.get("method", "")),
                        profile=str(meta.get("profile", "")),
                        status=_as_optional_int(meta.get("status")),
                        body_type=str(meta.get("body_type", "")),
                        body_preview=str(meta.get("body_preview", "")),
                    )
                    if ok:
                        break
                    last_share_error = detail or "未返回shareId"
                except TianyiApiError as exc:
                    diag = exc.diagnostics if isinstance(exc.diagnostics, dict) else {}
                    _append_attempt(
                        attempts,
                        step="check_access_code_aux",
                        endpoint=str(diag.get("endpoint", profile.endpoint)),
                        ok=False,
                        message=str(exc),
                        host=str(diag.get("host", profile.host)),
                        method=str(diag.get("method", profile.method)),
                        profile=str(diag.get("profile", profile.name)),
                        status=_as_optional_int(diag.get("status")),
                        body_type=str(diag.get("body_type", "")),
                        body_preview=str(diag.get("body_preview", "")),
                    )
                    last_share_error = str(exc)

        if not share_id:
            js_error = ""
            try:
                js_resolved = await _resolve_share_fallback(
                    share_url, cookie, target_name=target_name
                )
                _append_attempt(
                    attempts,
                    step="local_fallback",
                    endpoint="local_fallback",
                    ok=True,
                    share_id=js_resolved.share_id,
                    host="local_js_resolver",
                    method="LOCAL_FALLBACK",
                    profile="gamebox_like_js",
                )
                js_resolved.diagnostics = {"fallback": True, "reason": last_share_error}
                return js_resolved
            except TianyiApiError as exc:
                js_error = str(exc)
                _append_attempt(
                    attempts,
                    step="local_fallback",
                    endpoint="local_fallback",
                    ok=False,
                    message=js_error,
                    host="local_js_resolver",
                    method="LOCAL_FALLBACK",
                    profile="gamebox_like_js",
                )

            detail = _extract_api_error(check_payload) or _extract_api_error(info_payload)
            message = "分享解析失败：未获取shareId"
            need_access_code = str(
                _get_json_value(info_payload, "needAccessCode", "needAccesscode") or ""
            ).strip().lower() in {"1", "true"}
            check_rejected = isinstance(check_payload, dict) and check_payload.get("success") is False
            if need_access_code or check_rejected:
                # 现网 needAccessCode=1 的分享在不带/带错提取码时仍返回 res_code=0，
                # 只是没有 shareId/checkAccessCode success=false；给出可操作提示。
                if pwd:
                    message = "解析失败：提取码错误或分享已失效，请检查 ?pwd= 后重试"
                else:
                    message = "解析失败：该分享需要提取码，请补充 ?pwd= 后重试"
            elif detail and detail != "code=0, msg=成功":
                message = f"{message}（{detail}）"
            elif last_share_error:
                message = f"{message}（{last_share_error}）"
            elif js_error:
                message = f"{message}（本地兜底失败: {js_error}）"
            raise TianyiApiError(
                message,
                diagnostics={
                    "share_code": share_code,
                    "share_url": share_url,
                    "attempts": attempts,
                },
            )

        if not root_file_id:
            root_file_id = share_id
        if not info_payload and share_id:
            is_folder = True

        params = {
            "noCache": str(no_cache),
            "shareId": share_id,
            "shareMode": "1",
            "iconOption": "5",
            "pageNum": "1",
            "pageSize": "60",
        }
        if is_folder:
            params.update(
                {
                    "fileId": root_file_id or share_id,
                    "shareDirFileId": root_file_id or share_id,
                    "isFolder": "true",
                    "orderBy": "lastOpTime",
                    "descending": "true",
                }
            )
        else:
            params.update({"fileId": root_file_id, "isFolder": "false"})

        # 无提取码分享也保留 accessCode 参数，兼容部分接口行为。
        params["accessCode"] = pwd

        async def _request_list_payload(list_params: Dict[str, str], *, step_name: str) -> Dict[str, object]:
            last_error: Optional[TianyiApiError] = None
            last_message = "listShareDir 请求失败"
            for profile in _SHARE_LIST_PROFILES:
                try:
                    payload, meta = await _request_share_profile(
                        session,
                        cookie=cookie,
                        profile=profile,
                        query_params=list_params,
                        form_params=list_params if profile.use_form else None,
                        referer_url=referer_url,
                        allow_redirects=True,
                    )
                    detail = _extract_api_error(payload)
                    ok = _is_success(payload)
                    _append_attempt(
                        attempts,
                        step=step_name,
                        endpoint=profile.endpoint,
                        ok=ok,
                        message=detail or ("响应未标记成功" if not ok else ""),
                        share_id=share_id,
                        host=str(meta.get("host", "")),
                        method=str(meta.get("method", "")),
                        profile=str(meta.get("profile", "")),
                        status=_as_optional_int(meta.get("status")),
                        body_type=str(meta.get("body_type", "")),
                        body_preview=str(meta.get("body_preview", "")),
                    )
                    if ok:
                        return payload
                    last_message = detail or "响应未标记成功"
                except TianyiApiError as exc:
                    diag = exc.diagnostics if isinstance(exc.diagnostics, dict) else {}
                    _append_attempt(
                        attempts,
                        step=step_name,
                        endpoint=str(diag.get("endpoint", profile.endpoint)),
                        ok=False,
                        message=str(exc),
                        share_id=share_id,
                        host=str(diag.get("host", profile.host)),
                        method=str(diag.get("method", profile.method)),
                        profile=str(diag.get("profile", profile.name)),
                        status=_as_optional_int(diag.get("status")),
                        body_type=str(diag.get("body_type", "")),
                        body_preview=str(diag.get("body_preview", "")),
                    )
                    last_error = exc
                    last_message = str(exc)

            if last_error is not None:
                raise TianyiApiError(last_message, diagnostics={"attempts": attempts}) from last_error
            raise TianyiApiError(last_message, diagnostics={"attempts": attempts})

        js_list_error = ""
        try:
            list_payload = await _request_list_payload(params, step_name="list_share_dir")
        except TianyiApiError as first_error:
            # 文件夹场景下，部分分享需要使用 root_file_id 作为目录参数重试。
            if is_folder and root_file_id and root_file_id != params.get("fileId"):
                retry_params = dict(params)
                retry_params["fileId"] = root_file_id
                retry_params["shareDirFileId"] = root_file_id
                try:
                    list_payload = await _request_list_payload(retry_params, step_name="list_share_dir_retry_root")
                except TianyiApiError as second_error:
                    try:
                        js_resolved = await _resolve_share_fallback(
                            share_url, cookie, target_name=target_name
                        )
                        _append_attempt(
                            attempts,
                            step="local_fallback_on_list_error",
                            endpoint="local_fallback",
                            ok=True,
                            share_id=js_resolved.share_id,
                            host="local_js_resolver",
                            method="LOCAL_FALLBACK",
                            profile="gamebox_like_js",
                            message=f"python_list_failed: {second_error}",
                        )
                        js_resolved.diagnostics = {"fallback": True, "reason": f"python_list_failed: {second_error}"}
                        return js_resolved
                    except TianyiApiError as js_exc:
                        js_list_error = str(js_exc)
                        _append_attempt(
                            attempts,
                            step="local_fallback_on_list_error",
                            endpoint="local_fallback",
                            ok=False,
                            host="local_js_resolver",
                            method="LOCAL_FALLBACK",
                            profile="gamebox_like_js",
                            message=js_list_error,
                        )

                    if not pwd:
                        raise TianyiApiError(
                            "解析失败：该分享可能需要提取码，请补充 ?pwd= 后重试"
                            + f"（{first_error}; {second_error}"
                            + (f"; 本地兜底失败: {js_list_error}" if js_list_error else "")
                            + "）",
                            diagnostics={"share_code": share_code, "share_url": share_url, "attempts": attempts},
                        ) from second_error
                    raise TianyiApiError(
                        str(second_error) + (f"（本地兜底失败: {js_list_error}）" if js_list_error else ""),
                        diagnostics={"share_code": share_code, "share_url": share_url, "attempts": attempts},
                    ) from second_error
            else:
                try:
                    js_resolved = await _resolve_share_fallback(
                        share_url, cookie, target_name=target_name
                    )
                    _append_attempt(
                        attempts,
                        step="local_fallback_on_list_error",
                        endpoint="local_fallback",
                        ok=True,
                        share_id=js_resolved.share_id,
                        host="local_js_resolver",
                        method="LOCAL_FALLBACK",
                        profile="gamebox_like_js",
                        message=f"python_list_failed: {first_error}",
                    )
                    js_resolved.diagnostics = {"fallback": True, "reason": f"python_list_failed: {first_error}", "attempts": (getattr(first_error, "diagnostics", {}) or {}).get("attempts", []), "root_file_id": root_file_id, "share_id": share_id, "info_keys": list(info_payload.keys())[:40], "info_preview": json.dumps(info_payload, ensure_ascii=False)[:800]}
                    return js_resolved
                except TianyiApiError as js_exc:
                    js_list_error = str(js_exc)
                    _append_attempt(
                        attempts,
                        step="local_fallback_on_list_error",
                        endpoint="local_fallback",
                        ok=False,
                        host="local_js_resolver",
                        method="LOCAL_FALLBACK",
                        profile="gamebox_like_js",
                        message=js_list_error,
                    )

                if not pwd:
                    raise TianyiApiError(
                        "解析失败：该分享可能需要提取码，请补充 ?pwd= 后重试"
                        + f"（{first_error}"
                        + (f"; 本地兜底失败: {js_list_error}" if js_list_error else "")
                        + "）",
                        diagnostics={"share_code": share_code, "share_url": share_url, "attempts": attempts},
                    ) from first_error
                raise TianyiApiError(
                    str(first_error) + (f"（本地兜底失败: {js_list_error}）" if js_list_error else ""),
                    diagnostics={"share_code": share_code, "share_url": share_url, "attempts": attempts},
                ) from first_error

        def _relative_path(parent: str, name: str) -> str:
            """拼出相对分享根目录的展示路径（无前导 /，不引入 ..）。"""
            parent_clean = str(parent or "").replace("\\", "/").strip("/")
            name_clean = str(name or "").replace("\\", "/").strip("/")
            if not parent_clean:
                return name_clean
            if not name_clean:
                return parent_clean
            return f"{parent_clean}/{name_clean}"

        def _parse_files(payload: Dict[str, object], folder_path: str = "") -> List[ResolvedFile]:
            """解析 listShareDir 响应：fileList 是文件、folderList 才是子目录。

            现网实测 folderList 行的字段只有 id/name/...（没有 isFolder），且与 fileList
            分列两个数组；旧实现只读 fileList 会漏掉所有子目录。这里两者都收：
            - 文件：is_folder=False，path/folder_path 记录相对路径；
            - 目录：is_folder=True，size=0，保留条目供调用方按目录目标收集后代。
            """
            file_list_ao = _find_nested_value(payload, "fileListAO")
            file_rows: object = file_list_ao.get("fileList") if isinstance(file_list_ao, dict) else None
            folder_rows: object = file_list_ao.get("folderList") if isinstance(file_list_ao, dict) else None
            if not isinstance(file_rows, list):
                file_rows = _find_nested_value(payload, "fileList", "files", "rows", "list")
            if not isinstance(folder_rows, list):
                folder_rows = _find_nested_value(payload, "folderList")
            parsed: List[ResolvedFile] = []
            if isinstance(file_rows, list):
                for row in file_rows:
                    if not isinstance(row, dict):
                        continue
                    file_id = _get_json_value(row, "id", "fileId")
                    if not file_id:
                        continue
                    name = _get_json_value(row, "name", "fileName") or f"file-{file_id}"
                    size = _parse_int(row.get("size", row.get("fileSize", 0)), 0)
                    folder = str(row.get("isFolder", "")).lower() in {"1", "true"}
                    parsed.append(
                        ResolvedFile(
                            file_id=file_id,
                            name=name,
                            size=size,
                            is_folder=folder,
                            path=_relative_path(folder_path, name),
                            folder_path=folder_path,
                        )
                    )
            if isinstance(folder_rows, list):
                for row in folder_rows:
                    if not isinstance(row, dict):
                        continue
                    folder_id = _get_json_value(row, "id", "fileId", "folderId")
                    if not folder_id:
                        continue
                    name = _get_json_value(row, "name", "fileName") or f"folder-{folder_id}"
                    parsed.append(
                        ResolvedFile(
                            file_id=folder_id,
                            name=name,
                            size=0,
                            is_folder=True,
                            path=_relative_path(folder_path, name),
                            folder_path=folder_path,
                        )
                    )
            return parsed

        root_items = _parse_files(list_payload)
        wanted_name = os.path.basename(str(target_name or "").replace("\\", "/")).strip().lower()
        files: List[ResolvedFile] = []
        seen_ids: set = set()
        visited_folders: set = set()
        pending_folders: List[ResolvedFile] = []
        folder_errors: List[str] = []
        listed_dirs = 0
        found_target = False
        subtree_folder: Optional[ResolvedFile] = None
        subtree_mode = False
        page_limit = max(1, int(max_pages))

        def _looks_like_folder(file_item: ResolvedFile) -> bool:
            if file_item.is_folder:
                return True
            # 兼容旧响应：目录混在 fileList 里且没有 isFolder 标记。
            name = str(file_item.name or "")
            return int(file_item.size or 0) <= 0 and not os.path.splitext(name)[1]

        def _matches_target(file_item: ResolvedFile) -> bool:
            if not wanted_name:
                return False
            return os.path.basename(str(file_item.name or "")).lower() == wanted_name

        def _register(items: List[ResolvedFile], *, allow_target: bool) -> None:
            """登记一批目录项，并把新目录排进 BFS 队列。"""
            nonlocal found_target, subtree_folder
            for item in items:
                if item.file_id in seen_ids:
                    continue
                seen_ids.add(item.file_id)
                files.append(item)
                is_dir = _looks_like_folder(item)
                if allow_target and _matches_target(item) and not found_target:
                    found_target = True
                    if is_dir:
                        # 目标本身是目录（如 PS3 openpath=CH097）：只展开该目录子树。
                        subtree_folder = item
                        continue
                if is_dir:
                    pending_folders.append(item)

        _register(root_items, allow_target=True)
        if subtree_folder is not None:
            subtree_mode = True
            pending_folders.clear()
            pending_folders.append(subtree_folder)

        # 根目录分页：fileList 与 folderList 都按页返回；无 target（PC 全量）时也要翻完。
        # 第 1 页不足 60 条时无需再发第 2 页请求（单文件/小分享不增加额外 RTT）。
        if not found_target and len(root_items) >= 60:
            page_num = 2
            while page_num <= page_limit:
                page_params = dict(params)
                page_params["pageNum"] = str(page_num)
                try:
                    page_payload = await _request_list_payload(
                        page_params,
                        step_name=f"list_share_dir_page_{page_num}",
                    )
                except TianyiApiError:
                    break
                page_items = _parse_files(page_payload)
                if not page_items:
                    break
                before = len(seen_ids)
                _register(page_items, allow_target=True)
                if subtree_folder is not None and not subtree_mode:
                    subtree_mode = True
                    pending_folders.clear()
                    pending_folders.append(subtree_folder)
                    break
                if found_target and subtree_folder is None:
                    break
                if len(seen_ids) == before or len(page_items) < 60:
                    break
                page_num += 1

        # 递归展开子目录：listShareDir 的 fileId/shareDirFileId 必须用目录自身 id
        # （根目录用 root_file_id）；误用 shareId 会得到 400 FileNotFound。
        while pending_folders and listed_dirs < 120:
            if found_target and subtree_folder is None:
                break
            folder = pending_folders.pop(0)
            if folder.file_id in visited_folders:
                continue
            visited_folders.add(folder.file_id)
            listed_dirs += 1
            page_num = 1
            while page_num <= page_limit:
                folder_params = dict(params)
                folder_params.update(
                    {
                        "fileId": folder.file_id,
                        "shareDirFileId": folder.file_id,
                        "isFolder": "true",
                        "pageNum": str(page_num),
                        "pageSize": "60",
                        "orderBy": "lastOpTime",
                        "descending": "true",
                    }
                )
                try:
                    folder_payload = await _request_list_payload(
                        folder_params,
                        step_name=f"list_folder_{listed_dirs}_page_{page_num}",
                    )
                except TianyiApiError as folder_error:
                    folder_errors.append(f"{folder.name}: {folder_error}")
                    break
                children = _parse_files(folder_payload, folder.path)
                if not children:
                    break
                before = len(seen_ids)
                _register(children, allow_target=not subtree_mode)
                if subtree_folder is not None and not subtree_mode:
                    subtree_mode = True
                    pending_folders.clear()
                    pending_folders.append(subtree_folder)
                    break
                if found_target and subtree_folder is None:
                    break
                if len(seen_ids) == before or len(children) < 60:
                    break
                page_num += 1

        leaf_count = sum(1 for item in files if not _looks_like_folder(item))
        folders_truncated = bool(pending_folders) and listed_dirs >= 120

        if not files and root_file_id and not is_folder:
            root_name = _get_json_value(info_payload, "name", "fileName") or "single-file"
            files.append(
                ResolvedFile(
                    file_id=root_file_id,
                    name=root_name,
                    size=_parse_int(info_payload.get("size", info_payload.get("fileSize", 0)), 0),
                    is_folder=False,
                    path=root_name,
                    folder_path="",
                )
            )

    return ResolvedShare(
        share_code=share_code,
        share_id=share_id,
        pwd=pwd,
        files=files,
        diagnostics={
            "listed_dirs": listed_dirs,
            "pending_folders": len(pending_folders),
            "wanted": wanted_name,
            "folder_errors": folder_errors[:5],
            "folder_files": leaf_count,
            "folders_truncated": folders_truncated,
        },
    )


async def fetch_access_token(cookie: str) -> str:
    """通过 ssoH5 跳转链获取 accessToken。"""
    timeout = aiohttp.ClientTimeout(total=20)
    current = "https://api.cloud.189.cn/open/oauth2/ssoH5.action"
    headers = _headers(cookie)
    headers["Referer"] = "https://cloud.189.cn/"

    async with _create_session(timeout=timeout) as session:
        for _ in range(12):
            try:
                async with session.get(
                    current,
                    headers=headers,
                    allow_redirects=False,
                ) as resp:
                    final_url = str(resp.url)
                    token = _extract_access_token(final_url)
                    if token:
                        return token
                    if resp.status in {301, 302, 303, 307, 308}:
                        location = resp.headers.get("Location", "").strip()
                        if not location:
                            raise TianyiApiError("ssoH5 跳转缺少 Location")
                        current = urljoin(final_url, location)
                        token = _extract_access_token(current)
                        if token:
                            return token
                        continue
                    break
            except aiohttp.ClientConnectorCertificateError as exc:
                raise TianyiApiError(f"TLS证书校验失败: {exc}") from exc
            except aiohttp.ClientSSLError as exc:
                raise TianyiApiError(f"TLS连接失败: {exc}") from exc
            except aiohttp.ClientError as exc:
                raise TianyiApiError(f"网络请求失败: {exc}") from exc

    raise TianyiApiError("获取 accessToken 失败，请重新登录后重试")


def _extract_access_token(url: str) -> str:
    """从 URL 查询参数（或 hash 片段）提取 accessToken。"""
    parsed = urlparse(url)
    token = (parse_qs(parsed.query or "").get("accessToken", [""])[0] or "").strip()
    if token:
        return token
    fragment = str(parsed.fragment or "")
    if "accessToken=" in fragment:
        fragment_query = fragment.split("?", 1)[-1]
        return (parse_qs(fragment_query).get("accessToken", [""])[0] or "").strip()
    return ""


async def fetch_download_url(
    cookie: str,
    access_token: str,
    share_id: str,
    file_id: str,
) -> str:
    """获取官方文件下载直链。"""
    timestamp = str(_now_ms())
    sign_source = (
        f"AccessToken={access_token}&Timestamp={timestamp}&dt=1&fileId={file_id}&shareId={share_id}"
    )
    signature = hashlib.md5(sign_source.encode("utf-8")).hexdigest()
    url = (
        "https://api.cloud.189.cn/open/file/getFileDownloadUrl.action?"
        + urlencode({"fileId": file_id, "dt": "1", "shareId": share_id})
    )

    timeout = aiohttp.ClientTimeout(total=20)
    headers = _headers(cookie)
    headers.update(
        {
            "Accesstoken": access_token,
            "Signature": signature,
            "Timestamp": timestamp,
            "Sign-Type": "1",
            "Accept": "application/json;charset=UTF-8",
        }
    )

    async with _create_session(timeout=timeout) as session:
        try:
            async with session.get(url, headers=headers, allow_redirects=False) as resp:
                if resp.status >= 400:
                    text = (await resp.text())[:280]
                    if is_login_rejected_error(text):
                        raise TianyiApiError(
                            "天翼下载直链请求被拒绝：登录状态可能已失效，请重新扫码登录天翼云盘后重试",
                            diagnostics={"status": int(resp.status), "body_preview": text[:200]},
                        )
                    raise TianyiApiError(f"直链请求失败 status={resp.status} body={text}")
                try:
                    payload = await resp.json(content_type=None)
                except Exception as exc:
                    text = (await resp.text())[:280]
                    raise TianyiApiError(f"直链响应解析失败: {exc}; body={text}") from exc
        except aiohttp.ClientConnectorCertificateError as exc:
            raise TianyiApiError(f"TLS证书校验失败: {exc}") from exc
        except aiohttp.ClientSSLError as exc:
            raise TianyiApiError(f"TLS连接失败: {exc}") from exc
        except aiohttp.ClientError as exc:
            raise TianyiApiError(f"网络请求失败: {exc}") from exc

    if not isinstance(payload, dict):
        raise TianyiApiError("直链响应格式异常")

    direct_url = _get_json_value(payload, "fileDownloadUrl", "downloadUrl", "url")
    if not direct_url:
        # 一些场景字段嵌套在 data 节点。
        data = payload.get("data")
        if isinstance(data, dict):
            direct_url = _get_json_value(data, "fileDownloadUrl", "downloadUrl", "url")

    if not direct_url:
        preview = _short_text(json.dumps(payload, ensure_ascii=False), 280)
        api_error = _extract_api_error(payload)
        if is_login_rejected_error(preview) or is_login_rejected_error(api_error):
            raise TianyiApiError(
                "天翼下载直链请求被拒绝：登录状态可能已失效，请重新扫码登录天翼云盘后重试",
                diagnostics={"body_preview": preview[:200]},
            )
        if api_error == "code=0":
            api_error = ""
        message = "未获取到可用直链，请检查登录态或分享权限"
        if api_error:
            message = f"{message}（{api_error}）"
        raise TianyiApiError(message)
    return direct_url


async def probe_resume_support(
    direct_url: str,
    headers: Optional[Dict[str, str]] = None,
    *,
    timeout_seconds: float = 10.0,
) -> Tuple[bool, str]:
    """探测下载直链是否支持 Range 续传。

    发送 `Range: bytes=0-0`，只看响应头，不读取响应体：
    - 206 / Content-Range / Accept-Ranges: bytes → 支持；
    - 200 且没有任何 Range 头 → 不支持；
    - 其它状态或网络异常 → 保守认为支持，避免误判导致重下。
    """
    url = str(direct_url or "").strip()
    if not url.lower().startswith(("http://", "https://")):
        return True, "invalid url (assume resumable)"
    request_headers: Dict[str, str] = {
        "User-Agent": _DEFAULT_BROWSER_UA,
        "Range": "bytes=0-0",
    }
    if isinstance(headers, dict):
        for key, value in headers.items():
            text_key = str(key or "").strip()
            text_value = str(value or "").strip()
            if text_key and text_value:
                request_headers[text_key] = text_value
    timeout = aiohttp.ClientTimeout(total=max(3.0, float(timeout_seconds)))
    try:
        async with _create_session(timeout=timeout) as session:
            async with session.get(url, headers=request_headers, allow_redirects=True) as resp:
                status = int(resp.status)
                content_range = str(resp.headers.get("Content-Range", "") or "").strip()
                accept_ranges = str(resp.headers.get("Accept-Ranges", "") or "").strip().lower()
                if status == 206:
                    return True, "http 206"
                if content_range:
                    return True, f"content-range {content_range[:80]}"
                if "bytes" in accept_ranges:
                    return True, "accept-ranges: bytes"
                if status == 200:
                    return False, "http 200 without range headers"
                return True, f"http {status} (assume resumable)"
    except Exception as exc:
        return True, f"probe error: {type(exc).__name__}: {exc}"


def _get_js_cloud_upload_path() -> str:
    """定位 JS 云上传脚本路径。"""
    candidates: List[Path] = []

    plugin_dir = str(os.environ.get("DECKY_PLUGIN_DIR", "") or "").strip()
    if plugin_dir:
        for relative_path in _JS_CLOUD_UPLOAD_RELATIVE_PATHS:
            candidates.append(Path(plugin_dir, *relative_path))

    base_dir = Path(__file__).resolve().parents[1]
    for relative_path in _JS_CLOUD_UPLOAD_RELATIVE_PATHS:
        candidates.append(base_dir.joinpath(*relative_path))

    for candidate in candidates:
        try:
            if candidate.is_file():
                if not os.access(str(candidate), os.X_OK):
                    os.chmod(str(candidate), 0o755)
                if os.access(str(candidate), os.X_OK):
                    return str(candidate)
        except Exception:
            continue
    return ""


async def fetch_session_key(cookie: str, access_token: str = "") -> str:
    """获取 sessionKey。

    优先走网页端同款接口：
    - GET /api/portal/v2/getUserBriefInfo.action
    若该链路未返回 sessionKey，再回退到 getSessionForPC。
    """

    def _extract_session_key(payload: Dict[str, object]) -> str:
        session_key = _get_json_value(payload, "sessionKey", "session_key")
        if not session_key:
            nested = _find_nested_value(payload, "sessionKey", "session_key")
            if nested is not None:
                session_key = str(nested or "").strip()
        return session_key

    attempts: List[Dict[str, object]] = []
    user_brief_url = f"https://cloud.189.cn/api/portal/v2/getUserBriefInfo.action?noCache={_now_ms()}"

    # 1) 官方网页同款：直接从 getUserBriefInfo 返回体取 sessionKey。
    try:
        timeout = aiohttp.ClientTimeout(total=15)
        async with _create_session(timeout=timeout) as session:
            payload = await _json_get(session, user_brief_url, cookie, allow_redirects=False)
        if not _is_success(payload):
            message = _extract_api_error(payload) or _short_text(json.dumps(payload, ensure_ascii=False), 320)
            raise TianyiApiError(f"getUserBriefInfo 校验失败: {message}")
        session_key = _extract_session_key(payload)
        if session_key:
            return session_key
        message = _extract_api_error(payload) or _short_text(json.dumps(payload, ensure_ascii=False), 320)
        raise TianyiApiError(f"getUserBriefInfo 未返回 sessionKey: {message}")
    except TianyiApiError as exc:
        attempts.append(
            {
                "source": "portal_v2_getUserBriefInfo",
                "ok": False,
                "message": str(exc),
            }
        )

    # 2) 回退链路：兼容旧流程与参数组合差异。
    token = str(access_token or "").strip()
    if not token:
        try:
            token = await fetch_access_token(cookie)
        except Exception as exc:
            attempts.append(
                {
                    "source": "fetch_access_token",
                    "ok": False,
                    "message": str(exc),
                }
            )
            raise TianyiApiError("获取 sessionKey 失败：accessToken 获取失败", diagnostics={"attempts": attempts}) from exc

    request_profiles: Tuple[Dict[str, str], ...] = (
        {
            "name": "getSessionForPC_app9317140619",
            "appId": "9317140619",
            "clientType": "TELEPC",
            "version": "7.2.4.0",
            "channelId": "web_cloud.189.cn",
            "returnType": "JSON",
        },
        {
            "name": "getSessionForPC_app600100422",
            "appId": "600100422",
            "clientType": "TELEPC",
            "version": "6.2",
            "channelId": "web_cloud.189.cn",
        },
        {
            "name": "getSessionForPC_app8025431004",
            "appId": "8025431004",
            "clientType": "TELEPC",
            "version": "6.2",
            "channelId": "web_cloud.189.cn",
        },
    )
    methods: Tuple[str, ...] = ("GET", "POST")
    url = "https://api.cloud.189.cn/getSessionForPC.action"

    timeout = aiohttp.ClientTimeout(total=20)
    try:
        async with _create_session(timeout=timeout) as session:
            for profile in request_profiles:
                for method in methods:
                    params = {
                        "appId": profile["appId"],
                        "clientType": profile["clientType"],
                        "version": profile["version"],
                        "channelId": profile["channelId"],
                        "rand": str(_now_ms()),
                        "accessToken": token,
                    }
                    if profile.get("returnType"):
                        params["returnType"] = profile["returnType"]
                    try:
                        if method == "GET":
                            async with session.get(
                                url,
                                params=params,
                                headers=_headers(cookie),
                                allow_redirects=True,
                            ) as resp:
                                text = await resp.text()
                        else:
                            async with session.post(
                                url,
                                params=params,
                                headers=_headers(cookie),
                                allow_redirects=True,
                            ) as resp:
                                text = await resp.text()
                        status = int(resp.status)
                    except aiohttp.ClientConnectorCertificateError as exc:
                        attempts.append(
                            {
                                "source": profile["name"],
                                "method": method,
                                "ok": False,
                                "message": f"TLS证书校验失败: {exc}",
                            }
                        )
                        continue
                    except aiohttp.ClientSSLError as exc:
                        attempts.append(
                            {
                                "source": profile["name"],
                                "method": method,
                                "ok": False,
                                "message": f"TLS连接失败: {exc}",
                            }
                        )
                        continue
                    except aiohttp.ClientError as exc:
                        attempts.append(
                            {
                                "source": profile["name"],
                                "method": method,
                                "ok": False,
                                "message": f"网络请求失败: {exc}",
                            }
                        )
                        continue

                    if status >= 400:
                        attempts.append(
                            {
                                "source": profile["name"],
                                "method": method,
                                "ok": False,
                                "status": status,
                                "message": _short_text(text, 320),
                            }
                        )
                        continue

                    payload = _normalize_json_payload(text)
                    if not isinstance(payload, dict):
                        attempts.append(
                            {
                                "source": profile["name"],
                                "method": method,
                                "ok": False,
                                "status": status,
                                "message": "响应格式异常",
                            }
                        )
                        continue

                    session_key = _extract_session_key(payload)
                    if session_key:
                        return session_key

                    message = _extract_api_error(payload) or _short_text(json.dumps(payload, ensure_ascii=False), 320)
                    attempts.append(
                        {
                            "source": profile["name"],
                            "method": method,
                            "ok": False,
                            "status": status,
                            "message": message,
                        }
                    )
    except aiohttp.ClientConnectorCertificateError as exc:
        raise TianyiApiError(f"TLS证书校验失败: {exc}", diagnostics={"attempts": attempts}) from exc
    except aiohttp.ClientSSLError as exc:
        raise TianyiApiError(f"TLS连接失败: {exc}", diagnostics={"attempts": attempts}) from exc
    except aiohttp.ClientError as exc:
        raise TianyiApiError(f"网络请求失败: {exc}", diagnostics={"attempts": attempts}) from exc

    raise TianyiApiError("未获取到 sessionKey，请重新登录后重试", diagnostics={"attempts": attempts})



def _parse_cloud_helper_envelope(result: object, *, source: str) -> Dict[str, object]:
    """Parse the JS-compatible {ok,data|error,diagnostics} envelope."""
    if not isinstance(result, dict):
        raise TianyiApiError(f"云端操作输出结构异常（{source}）")
    if not bool(result.get("ok", False)):
        error_message = str(result.get("error", "") or f"云端操作失败（{source}）").strip()
        diagnostics = result.get("diagnostics")
        if isinstance(diagnostics, dict) and diagnostics:
            raise TianyiApiError(error_message, diagnostics=diagnostics)
        raise TianyiApiError(error_message)
    data = result.get("data")
    if not isinstance(data, dict):
        raise TianyiApiError(f"云端操作结果缺少 data（{source}）")
    return dict(data)


async def _invoke_cloud_helper_via_js(
    *,
    action: str,
    payload: Dict[str, object],
    timeout_seconds: float = 360.0,
) -> Dict[str, object]:
    """调用 JS 云盘脚本执行指定动作。"""
    script_path = _get_js_cloud_upload_path()
    if not script_path:
        raise TianyiApiError("JS 云上传脚本不存在")

    normalized_payload: Dict[str, object] = {
        "action": str(action or "").strip().lower() or "upload",
    }
    for key, value in dict(payload or {}).items():
        normalized_payload[str(key)] = value

    raw_payload = json.dumps(normalized_payload, ensure_ascii=False).encode("utf-8")

    def _build_node_env() -> Dict[str, str]:
        env: Dict[str, str] = {}
        for key, value in os.environ.items():
            k = str(key or "").strip()
            if not k:
                continue
            env[k] = str(value or "")

        ld_orig = str(env.get("LD_LIBRARY_PATH_ORIG", "") or "").strip()
        if ld_orig:
            env["LD_LIBRARY_PATH"] = ld_orig
        else:
            env.pop("LD_LIBRARY_PATH", None)

        env.pop("PYTHONHOME", None)
        env.pop("PYTHONPATH", None)
        env.pop("_MEIPASS2", None)

        if not str(env.get("PATH", "")).strip():
            env["PATH"] = "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"
        return env

    node_env = _build_node_env()
    node_binary = _resolve_node_binary()

    def _run_node() -> subprocess.CompletedProcess[bytes]:
        return subprocess.run(
            [node_binary, script_path],
            input=raw_payload,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=node_env,
            check=False,
            timeout=max(30.0, float(timeout_seconds or 360.0)),
        )

    try:
        completed = await asyncio.to_thread(_run_node)
    except FileNotFoundError as exc:
        raise TianyiApiError(f"node 运行时不可用，无法执行云上传: {node_binary}") from exc
    except subprocess.TimeoutExpired as exc:
        raise TianyiApiError("云上传执行超时") from exc
    except Exception as exc:
        raise TianyiApiError(f"启动云上传脚本失败: {exc}") from exc

    raw_out = bytes(completed.stdout or b"").decode("utf-8", errors="ignore").strip()
    raw_err = bytes(completed.stderr or b"").decode("utf-8", errors="ignore").strip()

    if int(completed.returncode or 0) != 0 and not raw_out:
        raise TianyiApiError(
            f"云上传脚本执行失败: script={script_path} err={raw_err or f'code={completed.returncode}'}"
        )

    if not raw_out:
        raise TianyiApiError(f"云上传脚本无输出: script={script_path} err={raw_err or 'empty_stdout'}")

    try:
        result = json.loads(raw_out)
    except Exception as exc:
        raise TianyiApiError(
            f"云上传脚本输出非 JSON: script={script_path} {exc}; out={_short_text(raw_out)}"
        ) from exc

    if not isinstance(result, dict):
        raise TianyiApiError("云上传脚本输出结构异常")

    return _parse_cloud_helper_envelope(result, source=f"node:{os.path.basename(script_path)}")

async def _invoke_cloud_helper_via_python(
    *,
    action: str,
    payload: Dict[str, object],
    timeout_seconds: float = 360.0,
) -> Dict[str, object]:
    """Run one cloud action through the pure-Python implementation."""
    from tianyi_cloud_upload import run_action  # lazy: keep node-only installs working

    normalized_action = str(action or "").strip().lower() or "upload"
    normalized_payload: Dict[str, object] = {"action": normalized_action}
    for key, value in dict(payload or {}).items():
        normalized_payload[str(key)] = value
    result = await run_action(normalized_payload, timeout_seconds=max(30.0, float(timeout_seconds or 360.0)))
    return _parse_cloud_helper_envelope(result, source="python")


async def _invoke_cloud_helper(
    *,
    action: str,
    payload: Dict[str, object],
    timeout_seconds: float = 360.0,
) -> Dict[str, object]:
    """Dispatch a cloud action according to FREEDECKCY_CLOUD_IMPL."""
    impl = resolve_cloud_impl()
    if impl == "node":
        return await _invoke_cloud_helper_via_js(
            action=action, payload=payload, timeout_seconds=timeout_seconds
        )
    if impl == "python":
        return await _invoke_cloud_helper_via_python(
            action=action, payload=payload, timeout_seconds=timeout_seconds
        )
    try:
        return await _invoke_cloud_helper_via_python(
            action=action, payload=payload, timeout_seconds=timeout_seconds
        )
    except (ImportError, ModuleNotFoundError) as exc:
        _LOGGER.warning("纯 Python 云端实现不可用，回退 Node: %s", exc)
        return await _invoke_cloud_helper_via_js(
            action=action, payload=payload, timeout_seconds=timeout_seconds
        )


async def _upload_archive_via_impl(
    *,
    cookie: str,
    access_token: str,
    session_key: str,
    local_file_path: str,
    remote_folder_parts: Sequence[str],
    remote_name: str,
) -> Dict[str, object]:
    return await _invoke_cloud_helper(
        action="upload",
        payload={
            "cookie": str(cookie or "").strip(),
            "access_token": str(access_token or "").strip(),
            "session_key": str(session_key or "").strip(),
            "local_file_path": str(local_file_path or "").strip(),
            "remote_folder_parts": [
                str(item or "").strip()
                for item in list(remote_folder_parts or [])
                if str(item or "").strip()
            ],
            "remote_name": str(remote_name or "").strip(),
        },
        timeout_seconds=360.0,
    )

async def _upload_archive_via_js(
    *,
    cookie: str,
    access_token: str,
    session_key: str,
    local_file_path: str,
    remote_folder_parts: Sequence[str],
    remote_name: str,
) -> Dict[str, object]:
    """调用 JS 上传脚本执行目录确保与分片上传。"""
    return await _invoke_cloud_helper_via_js(
        action="upload",
        payload={
            "cookie": str(cookie or "").strip(),
            "access_token": str(access_token or "").strip(),
            "session_key": str(session_key or "").strip(),
            "local_file_path": str(local_file_path or "").strip(),
            "remote_folder_parts": [
                str(item or "").strip()
                for item in list(remote_folder_parts or [])
                if str(item or "").strip()
            ],
            "remote_name": str(remote_name or "").strip(),
        },
        timeout_seconds=360.0,
    )


async def upload_archive_to_cloud(
    *,
    cookie: str,
    local_file_path: str,
    remote_folder_parts: Sequence[str],
    remote_name: str,
) -> Dict[str, object]:
    """上传本地压缩包到天翼云盘指定目录。"""
    normalized_cookie = str(cookie or "").strip()
    if not normalized_cookie:
        raise TianyiApiError("未登录，缺少 cookie")

    local_path = os.path.realpath(os.path.expanduser(str(local_file_path or "").strip()))
    if not local_path or not os.path.isfile(local_path):
        raise TianyiApiError("待上传压缩包不存在")

    remote_file_name = str(remote_name or "").strip() or os.path.basename(local_path)
    remote_parts = [str(item or "").strip() for item in list(remote_folder_parts or []) if str(item or "").strip()]

    access_token = await fetch_access_token(normalized_cookie)
    session_key = await fetch_session_key(normalized_cookie, access_token)

    data = await _upload_archive_via_impl(
        cookie=normalized_cookie,
        access_token=access_token,
        session_key=session_key,
        local_file_path=local_path,
        remote_folder_parts=remote_parts,
        remote_name=remote_file_name,
    )

    result: Dict[str, object] = dict(data)
    result.setdefault("remote_name", remote_file_name)
    result.setdefault("remote_folder_parts", remote_parts)
    return result


async def list_cloud_archives(
    *,
    cookie: str,
    remote_folder_parts: Sequence[str],
) -> Dict[str, object]:
    """列出云端目录下的存档版本文件。"""
    normalized_cookie = str(cookie or "").strip()
    if not normalized_cookie:
        raise TianyiApiError("未登录，缺少 cookie")

    remote_parts = [
        str(item or "").strip()
        for item in list(remote_folder_parts or [])
        if str(item or "").strip()
    ]

    access_token = await fetch_access_token(normalized_cookie)
    session_key = await fetch_session_key(normalized_cookie, access_token)

    data = await _invoke_cloud_helper(
        action="list_versions",
        payload={
            "cookie": normalized_cookie,
            "access_token": access_token,
            "session_key": session_key,
            "remote_folder_parts": remote_parts,
        },
        timeout_seconds=180.0,
    )

    result: Dict[str, object] = dict(data)
    files_raw = result.get("files")
    if not isinstance(files_raw, list):
        files_raw = []
    files: List[Dict[str, object]] = []
    for item in files_raw:
        if not isinstance(item, dict):
            continue
        files.append(
            {
                "file_id": str(item.get("file_id", "") or ""),
                "name": str(item.get("name", "") or ""),
                "size": max(0, int(item.get("size", 0) or 0)),
                "last_op_time": str(item.get("last_op_time", "") or ""),
            }
        )
    result["files"] = files
    result["remote_folder_parts"] = remote_parts
    return result


async def download_cloud_archive(
    *,
    cookie: str,
    file_id: str,
    local_file_path: str,
) -> Dict[str, object]:
    """按 file_id 下载云端文件到本地路径。"""
    normalized_cookie = str(cookie or "").strip()
    normalized_file_id = str(file_id or "").strip()
    target_path = os.path.realpath(os.path.expanduser(str(local_file_path or "").strip()))

    if not normalized_cookie:
        raise TianyiApiError("未登录，缺少 cookie")
    if not normalized_file_id:
        raise TianyiApiError("缺少 file_id")
    if not target_path:
        raise TianyiApiError("下载路径无效")

    access_token = await fetch_access_token(normalized_cookie)
    session_key = await fetch_session_key(normalized_cookie, access_token)

    data = await _invoke_cloud_helper(
        action="download_file",
        payload={
            "cookie": normalized_cookie,
            "access_token": access_token,
            "session_key": session_key,
            "file_id": normalized_file_id,
            "local_file_path": target_path,
        },
        timeout_seconds=600.0,
    )

    result: Dict[str, object] = dict(data)
    result["file_id"] = normalized_file_id
    result["local_file_path"] = str(result.get("local_file_path", "") or target_path)
    result["file_size"] = max(0, int(result.get("file_size", 0) or 0))
    return result
