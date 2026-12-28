# quark_client.py - 夸克网盘分享解析与下载客户端
#
# 该模块只依赖标准库 + aiohttp，纯异步实现夸克网盘分享解析、转存、直链获取与清理，
# 供后续插件安装链路（自定义源导入）复用。
#
# 设计要点：
# - 所有 HTTP 请求统一走 `_request_json`，错误统一映射为 QuarkApiError(code/stage/diagnostics)，
#   测试可 monkeypatch 该函数或 `_http_json_once`，完全不联网；
# - 分享解析复用 tianyi_client 的 ResolvedShare / ResolvedFile，便于安装链路统一处理；
# - 转存链路：确保固定目录 /freedeckCY -> sharepage/save -> 轮询 /task -> /file/download 取直链；
# - Cookie 中的 __puus 等字段可能被服务端轮换，这里做尽力捕获与回写（见 _CookieState）。

from __future__ import annotations

import asyncio
import json
import logging
import re
import ssl
import time
from typing import Any, Dict, List, Mapping, Optional, Tuple
from urllib.parse import parse_qs, unquote, urlparse

import aiohttp

from tianyi_client import ResolvedFile, ResolvedShare

_LOGGER = logging.getLogger("freedeckcy")

QUARK_CLIENT_REV = "2026-12-11.1"

# ---------------------------------------------------------------------------
# 公开常量
# ---------------------------------------------------------------------------

# 分享页 Referer，夸克接口对 Referer/Origin 有校验。
QUARK_REFERER = "https://pan.quark.cn/"
# 夸克 PC 客户端 UA：`file/download` 会按 UA 分档——网页浏览器 UA 会被当游客档，
# 大文件（约 >50MB）恒回 23018「download file size limit」，登录后也拿不到直链。
# 官方 PC 客户端 UA（LinkSwift / kownload / ym-pan 同口径）实测可取 96MB 文件直链。
QUARK_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) quark-cloud-drive/3.20.0 Chrome/112.0.5615.165 "
    "Electron/24.1.3.8 Safari/537.36 Channel/pckk_other_ch"
)

# 夸克网盘域名：
# - web：网页/账号/会员接口；
# - drive：PC 端主 API（文件列表、转存、任务、直链）；
# - share：分享接口（token/detail 在 drive-h 上更稳定）。
QUARK_WEB_HOST = "https://pan.quark.cn"
QUARK_DRIVE_HOST = "https://drive-pc.quark.cn"
QUARK_SHARE_HOST = "https://drive-h.quark.cn"
QUARK_FALLBACK_SHARE_HOST = "https://drive.quark.cn"
QUARK_HOSTS: Dict[str, str] = {
    "web": QUARK_WEB_HOST,
    "drive": QUARK_DRIVE_HOST,
    "share": QUARK_SHARE_HOST,
    "share_fallback": QUARK_FALLBACK_SHARE_HOST,
}

# 固定转存目录（插件多次安装复用同一个目录，避免根目录堆积垃圾）。
QUARK_SAVE_DIR_NAME = "freedeckCY"
QUARK_SAVE_DIR_PATH = "/freedeckCY"

# 接口路径（相对 <host>/1/clouddrive）。
_SHARE_TOKEN_PATH = "/share/sharepage/token"
_SHARE_DETAIL_PATH = "/share/sharepage/detail"
_SHARE_SAVE_PATH = "/share/sharepage/save"
_TASK_PATH = "/task"
_FILE_DOWNLOAD_PATH = "/file/download"
_FILE_CREATE_PATH = "/file"
_FILE_SORT_PATH = "/file/sort"
_FILE_DELETE_PATH = "/file/delete"
_MEMBER_PATH = "/member"
_ACCOUNT_INFO_URL = "https://pan.quark.cn/account/info"

# 请求策略：保守的请求间隔 + 有限重试，避免触发风控。
_REQUEST_TIMEOUT = 20.0
_REQUEST_RETRIES = 2
_RETRY_BACKOFF = 0.4
_MIN_REQUEST_INTERVAL = 0.25
_RETRYABLE_HTTP_STATUS = frozenset({408, 425, 429, 500, 502, 503, 504})
# 健康检查：这些接口层失败说明“暂时查不了”，不等于登录 Cookie 失效。
_HEALTH_UNAVAILABLE_HTTP = frozenset({405, 408, 425, 429})
_HEALTH_405_COOLDOWN_SECONDS = 30.0
_HEALTH_405_COOLDOWN_UNTIL = 0.0

# 分享列表分页与任务轮询参数。
_SHARE_PAGE_SIZE = 50
_SHARE_MAX_PAGES = 20
_TASK_MAX_POLLS = 40
_TASK_POLL_INTERVAL = 0.4

# 响应中会轮换的 Cookie 名称（__puus 最关键）。
_ROTATING_COOKIE_NAMES = frozenset(
    {"__puus", "__pus", "__uid", "__kps", "__ktd", "__ft", "__kp", "ctoken"}
)
_COOKIE_UPDATE_KEY = "_cookie_updates"

# 分享接口 host 兜底：仅在接口不存在/网络不可达时换域名，业务错误不重试。
_SHARE_HOST_FALLBACK_CODES = frozenset({404, 405})

_QUARK_SHARE_HOSTS = (
    "pan.quark.cn",
    "www.pan.quark.cn",
    "quark.cn",
    "www.quark.cn",
)
# 分享 token/detail 沿用 drive-h 优先的既有顺序；转存（save）按多数实测实现
# （quark-auto-save / ym-pan）走 drive-pc 优先，失败再回退其它域。
_SHARE_API_HOST_ORDER: Tuple[str, ...] = (QUARK_SHARE_HOST, QUARK_FALLBACK_SHARE_HOST, QUARK_DRIVE_HOST)
_SAVE_API_HOST_ORDER: Tuple[str, ...] = (QUARK_DRIVE_HOST, QUARK_SHARE_HOST, QUARK_FALLBACK_SHARE_HOST)
_PWD_ID_RE = re.compile(r"^[A-Za-z0-9]{4,64}$")
_PASSCODE_RE = re.compile(r"^[A-Za-z0-9]{1,16}$")

_QUARK_ERROR_HINTS: Dict[int, str] = {
    41007: "提取码错误",
    41008: "分享需要提取码，请在链接后追加 ?pwd=xxxx",
    41009: "提取码错误",
    41010: "分享内容违规，已被屏蔽",
    41012: "分享已被取消",
    24000: "提取码不正确",
    24001: "分享链接已失效",
    20002: "账号登录已失效，请更新 Cookie",
    31001: "登录已失效，请更新 Cookie",
    41043: "该分享没有转存记录",
}

_STAGE_RULES: Tuple[Tuple[str, str], ...] = (
    (_SHARE_TOKEN_PATH, "share_token"),
    (_SHARE_DETAIL_PATH, "share_detail"),
    (_SHARE_SAVE_PATH, "save"),
    (_FILE_DOWNLOAD_PATH, "download"),
    (_FILE_DELETE_PATH, "delete"),
    (_FILE_SORT_PATH, "list"),
    (_TASK_PATH, "task"),
    (_MEMBER_PATH, "member"),
    ("/account/info", "account"),
    (_FILE_CREATE_PATH, "mkdir"),
)

_SSL_CONTEXT: Optional[ssl.SSLContext] = None
_last_request_at = 0.0


# ---------------------------------------------------------------------------
# 异常与通用小工具
# ---------------------------------------------------------------------------


class QuarkApiError(RuntimeError):
    """夸克网盘接口异常（与 BaiduApiError 风格一致）。

    属性：
    - message：可读错误文案；
    - code：服务端业务码或 HTTP 状态码（可能为 None）；
    - stage：出错阶段（share_token/share_detail/save/task/download/auth/...）；
    - diagnostics：排障用上下文（不包含 Cookie/提取码等敏感信息）。
    """

    def __init__(
        self,
        message: str,
        *,
        code: Optional[Any] = None,
        stage: str = "",
        diagnostics: Optional[Dict[str, Any]] = None,
    ):
        text = str(message or "夸克网盘请求失败")
        super().__init__(text)
        self.message = text
        self.code = code
        self.diagnostics: Dict[str, Any] = dict(diagnostics or {})
        self.stage = str(stage or self.diagnostics.get("stage") or "").strip()
        if self.stage:
            self.diagnostics.setdefault("stage", self.stage)

    def to_dict(self) -> Dict[str, Any]:
        """转字典，方便日志/前端展示。"""
        return {
            "message": self.message,
            "code": self.code,
            "stage": self.stage,
            "diagnostics": self.diagnostics,
        }


def is_quark_auth_error(exc: BaseException) -> bool:
    """判断异常是否为登录态失效（供插件安装链路决定是否提示重新登录）。"""
    if not isinstance(exc, QuarkApiError):
        return False
    code = _coerce_code(exc.code)
    if code in (401, 403):
        return True
    if exc.stage == "auth":
        return True
    detail = " ".join(
        [
            str(exc.diagnostics.get("message") or ""),
            str(exc.diagnostics.get("status") or ""),
            str(exc),
        ]
    ).lower()
    return any(token in detail for token in ("login", "auth", "unauthorized", "登录已失效", "未登录"))


def _coerce_code(value: Any) -> Optional[int]:
    """把业务码/状态码尽量转成 int。"""
    if value is None or isinstance(value, bool):
        return None
    try:
        return int(str(value).strip())
    except Exception:
        return None


def _as_int(value: Any, default: int = 0) -> int:
    """宽松解析整数。"""
    if value is None or isinstance(value, bool):
        return default
    try:
        return int(str(value).strip())
    except Exception:
        return default


def _as_dict(value: Any) -> Dict[str, Any]:
    """把接口 data 字段规整成字典。"""
    return dict(value) if isinstance(value, Mapping) else {}


def _as_list(value: Any) -> List[Any]:
    """把接口字段规整成列表。"""
    if isinstance(value, list):
        return value
    if isinstance(value, tuple):
        return list(value)
    return []


def _short_text(value: Any, limit: int = 200) -> str:
    """裁剪文本并转单行，避免日志/诊断污染。"""
    raw = str(value or "").replace("\r", "\\r").replace("\n", "\\n")
    return raw if len(raw) <= limit else raw[:limit] + "..."


def _url_path(url: str) -> str:
    """只取 URL path，诊断里不要带 query（可能含 stoken/passcode）。"""
    try:
        return urlparse(str(url or "")).path or ""
    except Exception:
        return ""


def _stage_from_url(url: str) -> str:
    """按接口 path 推断失败阶段。"""
    path = _url_path(url)
    for suffix, stage in _STAGE_RULES:
        if path == suffix or path.endswith(suffix):
            return stage
    return "api"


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
# URL / Header / Cookie
# ---------------------------------------------------------------------------


def parse_quark_share_url(share_url: str) -> Tuple[str, str]:
    """解析夸克分享链接，返回 (pwd_id, passcode)。

    支持：
    - https://pan.quark.cn/s/<pwd_id>
    - https://pan.quark.cn/s/<pwd_id>?pwd=xxxx
    - https://pan.quark.cn/s/<pwd_id>#/list/share
    - https://pan.quark.cn/s/<pwd_id>?pwd=xxxx#/list/share
    - 省略 scheme 的 pan.quark.cn/s/<pwd_id>
    - 片段内携带提取码：#pwd=xxxx / #/list/share?pwd=xxxx

    非法链接抛 QuarkApiError（stage=parse_share_url）。
    """
    raw = str(share_url or "").strip()
    if not raw:
        raise QuarkApiError("分享链接为空", stage="parse_share_url")

    candidate = raw
    if "://" not in candidate:
        candidate = "https://" + candidate.lstrip("/")

    parsed = urlparse(candidate)
    host = (parsed.netloc or "").split("@")[-1].split(":")[0].strip().lower()
    if host not in _QUARK_SHARE_HOSTS:
        raise QuarkApiError(
            f"链接格式无效，仅支持 pan.quark.cn 分享链接（当前 host={host or '空'}）",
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

    pwd_id = ""
    if len(path_parts) >= 2 and path_parts[0].lower() == "s":
        pwd_id = str(path_parts[1]).strip()
    if not pwd_id and fragment:
        # 兼容 #/s/<pwd_id> 这类前端路由片段。
        frag_parts = [unquote(part) for part in frag_path.split("/") if part.strip()]
        for index, part in enumerate(frag_parts):
            if part.lower() == "s" and index + 1 < len(frag_parts):
                pwd_id = str(frag_parts[index + 1]).strip()
                break

    if not pwd_id:
        raise QuarkApiError("链接格式无效，缺少分享 ID（应为 /s/<pwd_id>）", stage="parse_share_url")
    if not _PWD_ID_RE.match(pwd_id):
        raise QuarkApiError(f"链接格式无效，分享 ID 非法: {pwd_id}", stage="parse_share_url")

    passcode = ""
    for source in (query, frag_query):
        for key in ("pwd", "passcode", "pwd_code"):
            values = source.get(key) or []
            if values and str(values[0]).strip():
                passcode = str(values[0]).strip()
                break
        if passcode:
            break
    if not passcode and fragment and "=" in fragment and not frag_path.startswith("/"):
        # 裸片段：#pwd=xxxx
        bare_query = parse_qs(fragment, keep_blank_values=True)
        for key in ("pwd", "passcode"):
            values = bare_query.get(key) or []
            if values and str(values[0]).strip():
                passcode = str(values[0]).strip()
                break

    if passcode and not _PASSCODE_RE.match(passcode):
        raise QuarkApiError(f"提取码格式无效: {passcode}", stage="parse_share_url")
    return pwd_id, passcode


def quark_headers(cookie: str) -> Dict[str, str]:
    """构建夸克接口请求头（Cookie/Referer/User-Agent 必带）。"""
    return {
        "Cookie": str(cookie or "").strip(),
        "Referer": QUARK_REFERER,
        "User-Agent": QUARK_UA,
        "Accept": "application/json, text/plain, */*",
        "Accept-Language": "zh-CN,zh;q=0.9",
        "Origin": QUARK_WEB_HOST,
    }


def _merge_cookie_pairs(cookie: str, updates: Mapping[str, Any]) -> str:
    """把轮换后的 Cookie 字段合并回原始 Cookie 字符串（保持原有顺序）。"""
    pairs: List[str] = []
    index: Dict[str, int] = {}
    for raw in str(cookie or "").split(";"):
        pair = raw.strip()
        if not pair:
            continue
        if "=" not in pair:
            pairs.append(pair)
            continue
        name = pair.split("=", 1)[0].strip()
        if name in index:
            pairs[index[name]] = pair
        else:
            index[name] = len(pairs)
            pairs.append(pair)

    for raw_name, raw_value in updates.items():
        name = str(raw_name or "").strip()
        value = str(raw_value or "").strip()
        if not name or not value:
            continue
        pair = f"{name}={value}"
        if name in index:
            pairs[index[name]] = pair
        else:
            index[name] = len(pairs)
            pairs.append(pair)
    return "; ".join(pairs)


class _CookieState:
    """保存当前 Cookie，并吸收服务端轮换的 __puus 等字段。"""

    __slots__ = ("text",)

    def __init__(self, cookie: str = ""):
        self.text = str(cookie or "").strip()

    def absorb(self, payload: Mapping[str, Any]) -> None:
        updates = payload.get(_COOKIE_UPDATE_KEY) if isinstance(payload, Mapping) else None
        if isinstance(updates, Mapping) and updates:
            self.text = _merge_cookie_pairs(self.text, updates)


# ---------------------------------------------------------------------------
# 网络层：_http_json_once -> _request_json -> _call_api
# ---------------------------------------------------------------------------


def _api_url(host: str, path: str) -> str:
    """拼接 <host>/1/clouddrive/<path>。"""
    base = str(host or "").strip().rstrip("/")
    suffix = "/" + str(path or "").strip().lstrip("/")
    return f"{base}/1/clouddrive{suffix}"


def _build_query_params(params: Optional[Mapping[str, Any]]) -> Dict[str, str]:
    """合并夸克接口默认 query 参数。"""
    merged: Dict[str, str] = {"pr": "ucpro", "fr": "pc", "uc_param_str": ""}
    for key, value in (params or {}).items():
        if value is None:
            continue
        merged[str(key)] = str(value)
    merged["__t"] = str(int(time.time() * 1000))
    merged["__dt"] = "1000"
    return merged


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


def _extract_cookie_updates(response: Any) -> Dict[str, str]:
    """从 aiohttp 响应及重定向历史里抓取需要轮换的 Cookie 字段。

    ``pan.quark.cn/account/info`` 等接口可能先 302 并在 302 上下发 ``__puus``；
    aiohttp 会自动跟随重定向，但 ``response.cookies`` 只含最终响应，必须把
    ``response.history`` 一并合并（后出现的同名值覆盖先出现的）。
    """
    updates: Dict[str, str] = {}
    responses: List[Any] = []
    try:
        history = getattr(response, "history", None) or ()
        responses.extend(list(history))
    except Exception:
        pass
    responses.append(response)
    for item in responses:
        try:
            cookies = getattr(item, "cookies", None)
            items = cookies.items() if hasattr(cookies, "items") else []
        except Exception:
            items = []
        for raw_name, raw_value in items:
            name = str(raw_name or "").strip()
            if name not in _ROTATING_COOKIE_NAMES:
                continue
            value = getattr(raw_value, "value", raw_value)
            text = str(value or "").strip()
            if text:
                updates[name] = text
    return updates


async def _http_json_once(
    method: str,
    url: str,
    *,
    headers: Mapping[str, str],
    params: Optional[Mapping[str, str]],
    json_body: Optional[Mapping[str, Any]],
    timeout: Optional[float],
) -> Tuple[int, str, Dict[str, str]]:
    """真正发起一次 aiohttp 请求，返回 (status, text, cookie_updates)。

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
            return int(response.status), text, _extract_cookie_updates(response)


def _parse_json_text(raw_text: str) -> Any:
    """解析 JSON 文本（独立函数，避免 _request_json 的 json 参数遮蔽标准库 json）。"""
    return json.loads(raw_text)


def _extract_error_message(payload: Mapping[str, Any]) -> str:
    """提取服务端错误文案。"""
    if not isinstance(payload, Mapping):
        return ""
    for key in ("message", "msg", "error_info", "error", "error_msg", "description"):
        value = payload.get(key)
        if value is not None and str(value).strip():
            return str(value).strip()
    data = payload.get("data")
    if isinstance(data, Mapping):
        for key in ("message", "msg", "error_info", "error", "description"):
            value = data.get(key)
            if value is not None and str(value).strip():
                return str(value).strip()
    return ""


def _payload_error_code(payload: Mapping[str, Any]) -> Optional[Any]:
    """从响应体里取业务错误码：优先 code，其次 status。"""
    if not isinstance(payload, Mapping):
        return None
    code = payload.get("code")
    if code is not None:
        code_text = str(code).strip().lower()
        if code_text not in {"", "0", "200"}:
            return _coerce_code(code) if _coerce_code(code) is not None else code
    status = payload.get("status")
    if status is not None:
        status_text = str(status).strip().lower()
        if status_text not in {"", "0", "200", "ok", "success"}:
            return _coerce_code(status) if _coerce_code(status) is not None else status
    return None


def _payload_ok(payload: Mapping[str, Any]) -> bool:
    """判断接口响应是否为成功（兼容 code/status 两种风格）。"""
    if not isinstance(payload, Mapping):
        return False
    code = payload.get("code")
    if code is not None and str(code).strip().lower() not in {"", "0", "200"}:
        return False
    status = payload.get("status")
    if status is None:
        return True
    return str(status).strip().lower() in {"200", "0", "ok", "success"}


def _describe_quark_error(code: Any, message: str) -> str:
    """错误码 -> 可读错误文案。"""
    base = str(message or "").strip() or "夸克网盘接口调用失败"
    numeric = _coerce_code(code)
    hint = _QUARK_ERROR_HINTS.get(numeric) if numeric is not None else None
    if hint:
        return f"{base}（{hint}）"
    lowered = base.lower()
    if any(token in lowered for token in ("capacity limit", "space limit", "容量不足", "空间不足")):
        return f"{base}（网盘容量不足，请清理空间后重试）"
    return base


async def _throttle() -> None:
    """保守的全局请求间隔，降低触发风控概率。"""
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
    cookie: str = "",
    params: Optional[Mapping[str, Any]] = None,
    json: Optional[Mapping[str, Any]] = None,
    timeout: Optional[float] = None,
) -> Dict[str, Any]:
    """夸克接口统一请求入口。

    - 自动补充 pr/fr/uc_param_str/__t/__dt 等 query 参数；
    - 处理 HTTP 401/403、>=400、空响应、非 JSON、业务 code/status 错误，统一抛 QuarkApiError；
    - 对网络错误与 5xx/429 做有限重试（保守退避）；
    - 返回解析后的 JSON 字典；若服务端轮换了 Cookie，会在返回字典里附带内部键
      `_cookie_updates`（由 _call_api 吸收，不应被业务代码依赖）。
    """
    request_url = str(url or "").strip()
    if not request_url:
        raise QuarkApiError("请求 URL 为空", stage="request")

    stage = _stage_from_url(request_url)
    headers = quark_headers(cookie)
    query_params = _build_query_params(params)
    body: Optional[Dict[str, Any]] = dict(json) if isinstance(json, Mapping) else None
    attempts = max(1, int(_REQUEST_RETRIES) + 1)

    http_status = 0
    body_text = ""
    cookie_updates: Dict[str, str] = {}
    for attempt in range(attempts):
        await _throttle()
        try:
            http_status, body_text, cookie_updates = await _http_json_once(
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
            raise QuarkApiError(
                f"夸克网盘网络请求失败: {exc}",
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
    if status_code in (401, 403):
        raise QuarkApiError(
            "夸克网盘登录已失效或访问被拒绝（Cookie 可能已过期）",
            code=status_code,
            stage="auth",
            diagnostics={
                "stage": "auth",
                "status": status_code,
                "url": _url_path(request_url),
                "message_head": _short_text(_extract_error_message(_parse_json_text_safe(body_text))),
            },
        )
    if status_code >= 400:
        raise QuarkApiError(
            f"夸克网盘请求失败 status={status_code}",
            code=status_code,
            stage="http",
            diagnostics={
                "stage": "http",
                "status": status_code,
                "url": _url_path(request_url),
                "body_head": _short_text(body_text),
            },
        )

    raw_text = str(body_text or "").strip()
    if not raw_text:
        raise QuarkApiError(
            "夸克网盘响应体为空",
            stage="empty_response",
            diagnostics={"stage": "empty_response", "status": status_code, "url": _url_path(request_url)},
        )
    try:
        payload = _parse_json_text(raw_text)
    except Exception as exc:
        raise QuarkApiError(
            "夸克网盘响应解析失败（非 JSON）",
            stage="parse",
            diagnostics={
                "stage": "parse",
                "status": status_code,
                "url": _url_path(request_url),
                "body_head": _short_text(raw_text),
            },
        ) from exc
    if not isinstance(payload, dict):
        raise QuarkApiError(
            f"夸克网盘接口返回格式异常 type={type(payload).__name__}",
            stage="parse",
            diagnostics={
                "stage": "parse",
                "status": status_code,
                "url": _url_path(request_url),
                "body_head": _short_text(raw_text),
            },
        )

    if not _payload_ok(payload):
        error_code = _payload_error_code(payload)
        error_message = _extract_error_message(payload)
        raise QuarkApiError(
            _describe_quark_error(error_code, error_message),
            code=error_code,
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

    if cookie_updates:
        payload = dict(payload)
        payload[_COOKIE_UPDATE_KEY] = dict(cookie_updates)
    return payload


def _parse_json_text_safe(raw_text: str) -> Any:
    """尽量解析 JSON，失败返回空字典（仅用于诊断文案提取）。"""
    try:
        return _parse_json_text(raw_text)
    except Exception:
        return {}


async def _call_api(
    method: str,
    url: str,
    *,
    cookie_state: _CookieState,
    params: Optional[Mapping[str, Any]] = None,
    json: Optional[Mapping[str, Any]] = None,
    timeout: Optional[float] = None,
) -> Dict[str, Any]:
    """包装 _request_json：吸收 Cookie 轮换并剥离内部键。"""
    payload = await _request_json(
        method,
        url,
        cookie=cookie_state.text,
        params=params,
        json=json,
        timeout=timeout,
    )
    if isinstance(payload, dict) and _COOKIE_UPDATE_KEY in payload:
        cookie_state.absorb(payload)
        payload = {key: value for key, value in payload.items() if key != _COOKIE_UPDATE_KEY}
    return payload


def _is_share_host_fallback_error(exc: QuarkApiError) -> bool:
    """分享接口是否需要切换域名重试。"""
    if exc.stage == "network":
        return True
    return _coerce_code(exc.code) in _SHARE_HOST_FALLBACK_CODES


async def _request_share_api(
    method: str,
    path: str,
    *,
    cookie_state: _CookieState,
    params: Optional[Mapping[str, Any]] = None,
    json: Optional[Mapping[str, Any]] = None,
    timeout: Optional[float] = None,
    hosts: Optional[Tuple[str, ...]] = None,
) -> Dict[str, Any]:
    """分享接口请求：drive-h 优先，接口不存在时回退 drive.quark.cn / drive-pc。"""
    last_error: Optional[QuarkApiError] = None
    for host in tuple(hosts or _SHARE_API_HOST_ORDER):
        url = _api_url(host, path)
        try:
            return await _call_api(
                method,
                url,
                cookie_state=cookie_state,
                params=params,
                json=json,
                timeout=timeout,
            )
        except QuarkApiError as exc:
            last_error = exc
            if not _is_share_host_fallback_error(exc):
                raise
            _LOGGER.info("夸克分享接口 host 回退: host=%s stage=%s code=%s", host, exc.stage, exc.code)
    raise last_error or QuarkApiError("夸克分享接口不可用", stage="share_api")


# ---------------------------------------------------------------------------
# 分享解析
# ---------------------------------------------------------------------------


async def _fetch_share_token(cookie_state: _CookieState, pwd_id: str, passcode: str) -> Dict[str, Any]:
    """获取分享访问令牌（stoken）与标题。"""
    payload = await _request_share_api(
        "POST",
        _SHARE_TOKEN_PATH,
        cookie_state=cookie_state,
        json={
            "pwd_id": pwd_id,
            "passcode": passcode,
            "support_visit_limit_private_share": True,
        },
    )
    data = _as_dict(payload.get("data"))
    stoken = str(data.get("stoken") or "").strip()
    if not stoken:
        raise QuarkApiError(
            "获取分享访问令牌失败（stoken 为空，分享可能已失效或需要提取码）",
            stage="share_token",
            diagnostics={
                "stage": "share_token",
                "pwd_id": pwd_id,
                "data_keys": sorted(str(key) for key in data.keys())[:12],
            },
        )
    return data


async def _fetch_share_detail_page(
    cookie_state: _CookieState,
    *,
    pwd_id: str,
    stoken: str,
    page: int,
    page_size: int,
    pdir_fid: str = "0",
) -> Tuple[List[Dict[str, Any]], Dict[str, Any]]:
    """获取分享详情的一页文件列表；pdir_fid 支持递归进入子文件夹。"""
    payload = await _request_share_api(
        "GET",
        _SHARE_DETAIL_PATH,
        cookie_state=cookie_state,
        params={
            "ver": "2",
            "pwd_id": pwd_id,
            "stoken": stoken,
            "pdir_fid": str(pdir_fid or "0"),
            "force": "0",
            "_page": str(page),
            "_size": str(page_size),
            "_fetch_total": "1",
            "_sort": "file_type:asc,file_name:asc",
        },
    )
    data = _as_dict(payload.get("data"))
    entries = [dict(item) for item in _as_list(data.get("list")) if isinstance(item, Mapping)]
    metadata = _as_dict(payload.get("metadata")) or _as_dict(data.get("metadata"))
    return entries, metadata


def _is_folder_entry(item: Mapping[str, Any]) -> bool:
    """判断分享/网盘条目是否为文件夹。"""
    if not isinstance(item, Mapping):
        return False
    value = item.get("dir")
    if isinstance(value, bool):
        return value
    if value is not None:
        text = str(value).strip().lower()
        if text in {"1", "true", "yes"}:
            return True
        if text in {"0", "false", "no"}:
            return False
    # 分享详情里 file_type: '0' 为文件夹、'1' 为文件。
    if str(item.get("file_type") or "").strip() == "0":
        return True
    return bool(item.get("is_folder", False))


def _normalize_share_file(item: Mapping[str, Any]) -> Dict[str, Any]:
    """把分享详情条目规整成内部结构（同时用于 ResolvedFile 与 share_ctx）。"""
    fid = str(item.get("fid") or "").strip()
    name = str(item.get("file_name") or item.get("filename") or "").strip() or f"file-{fid}"
    return {
        "fid": fid,
        "file_name": name,
        "size": max(0, _as_int(item.get("size"), 0)),
        "is_folder": _is_folder_entry(item),
        "share_fid_token": str(item.get("share_fid_token") or "").strip(),
        "pdir_fid": str(item.get("pdir_fid") or "").strip(),
        "obj_category": str(item.get("obj_category") or "").strip(),
        "updated_at": _as_int(item.get("updated_at"), 0),
    }


async def list_quark_share_dir(
    cookie: str,
    share_ctx: Mapping[str, Any],
    pdir_fid: str = "0",
    *,
    page_size: int = 100,
    max_pages: int = 20,
) -> List[Dict[str, Any]]:
    """列出夸克分享内指定文件夹；返回规范化条目（含 fid/file_name/is_folder）。"""
    if not isinstance(share_ctx, Mapping):
        raise QuarkApiError("夸克分享上下文无效", stage="share_detail")
    pwd_id = str(share_ctx.get("pwd_id") or "").strip()
    stoken = str(share_ctx.get("stoken") or "").strip()
    if not pwd_id or not stoken:
        raise QuarkApiError("夸克分享上下文不完整", stage="share_detail")
    cookie_state = _CookieState(cookie)
    effective_page_size = max(1, min(_as_int(page_size, 100), 200))
    page_limit = max(1, _as_int(max_pages, 20))
    collected: List[Dict[str, Any]] = []
    total = 0
    for page in range(1, page_limit + 1):
        entries, metadata = await _fetch_share_detail_page(
            cookie_state,
            pwd_id=pwd_id,
            stoken=stoken,
            page=page,
            page_size=effective_page_size,
            pdir_fid=str(pdir_fid or "0"),
        )
        total = _as_int(metadata.get("_total"), total)
        if not entries:
            break
        collected.extend(_normalize_share_file(item) for item in entries)
        if total > 0 and len(collected) >= total:
            break
        if len(entries) < effective_page_size and total <= 0:
            break
    return [item for item in collected if item.get("fid")]


async def walk_quark_share_files(
    cookie: str,
    share_ctx: Mapping[str, Any],
    *,
    max_depth: int = 8,
    max_files: int = 1000,
) -> List[Dict[str, Any]]:
    """递归遍历分享文件夹，返回扁平文件列表（relative_path 为分享内相对路径）。"""
    depth_limit = max(0, _as_int(max_depth, 8))
    file_limit = max(1, _as_int(max_files, 1000))
    result: List[Dict[str, Any]] = []
    queue: List[Tuple[str, str, int]] = [("0", "", 0)]
    visited = set()
    while queue and len(result) < file_limit:
        pdir_fid, prefix, depth = queue.pop(0)
        if pdir_fid in visited:
            continue
        visited.add(pdir_fid)
        entries = await list_quark_share_dir(cookie, share_ctx, pdir_fid)
        for entry in entries:
            name = str(entry.get("file_name") or "").strip()
            fid = str(entry.get("fid") or "").strip()
            if not fid or not name:
                continue
            relative = f"{prefix}{name}"
            if bool(entry.get("is_folder")):
                if depth < depth_limit:
                    queue.append((fid, relative + "/", depth + 1))
                continue
            item = dict(entry)
            item["relative_path"] = relative
            item["depth"] = depth
            result.append(item)
            if len(result) >= file_limit:
                break
    return result


async def _fetch_share_detail_all(
    cookie_state: _CookieState,
    *,
    pwd_id: str,
    stoken: str,
    pdir_fid: str,
    page_size: int,
    page_limit: int,
) -> Tuple[List[Dict[str, Any]], int, int]:
    """拉完指定分享目录的全部页，返回 (原始条目, _total, 请求页数)。"""
    raw: List[Dict[str, Any]] = []
    total = 0
    pages = 0
    while pages < page_limit:
        page = pages + 1
        entries, metadata = await _fetch_share_detail_page(
            cookie_state,
            pwd_id=pwd_id,
            stoken=stoken,
            page=page,
            page_size=page_size,
            pdir_fid=str(pdir_fid or "0"),
        )
        pages += 1
        total = _as_int(metadata.get("_total"), total)
        if not entries:
            break
        raw.extend(entries)
        if total > 0 and len(raw) >= total:
            break
        if len(entries) < page_size and total <= 0:
            break
    return raw, total, pages


async def resolve_quark_share(
    share_url: str,
    cookie: str = "",
    *,
    max_pages: int = _SHARE_MAX_PAGES,
    page_size: int = _SHARE_PAGE_SIZE,
    max_depth: int = 8,
    max_files: int = 1000,
) -> Tuple[ResolvedShare, Dict[str, Any]]:
    """解析夸克分享链接，返回 (ResolvedShare, share_ctx)。

    - 先取分享 token（stoken），再按页拉取 sharepage/detail，直到达到 total 或空页；
    - **递归展开文件夹**：很多人分享的是「根目录一个文件夹」，只列根目录会导致
      install_flow 找不到非 folder 文件、下载必报「不支持直接下载文件夹」。
      展开后的 `resolved.files` 同时保留 folder 条目和后代 file 条目（对齐 Xunlei），
      每条带 `path`（相对路径）与 `folder_path`（父目录），`share_ctx["files"]` 里
      另有 `relative_path`；
    - share_ctx 供 fetch_quark_download_url/cleanup_quark_transfer 复用，
      包含 provider/pwd_id/passcode/stoken/save_dir_fid/files/saved_fids。
    """
    pwd_id, passcode = parse_quark_share_url(share_url)
    cookie_state = _CookieState(cookie)
    token_data = await _fetch_share_token(cookie_state, pwd_id, passcode)
    stoken = str(token_data.get("stoken") or "").strip()
    title = str(token_data.get("title") or "").strip()

    effective_page_size = max(1, min(_as_int(page_size, _SHARE_PAGE_SIZE), 200))
    page_limit = max(1, _as_int(max_pages, _SHARE_MAX_PAGES))
    depth_limit = max(0, _as_int(max_depth, 8))
    entry_limit = max(1, _as_int(max_files, 1000))

    raw_files, root_total, pages = await _fetch_share_detail_all(
        cookie_state,
        pwd_id=pwd_id,
        stoken=stoken,
        pdir_fid="0",
        page_size=effective_page_size,
        page_limit=page_limit,
    )

    if not raw_files:
        raise QuarkApiError(
            "分享文件列表为空（链接可能已失效、被取消或没有文件）",
            stage="share_detail",
            diagnostics={"stage": "share_detail", "pwd_id": pwd_id, "pages": pages, "total": root_total},
        )

    root_entries = [_normalize_share_file(item) for item in raw_files]
    root_entries = [item for item in root_entries if item["fid"]]
    if not root_entries:
        raise QuarkApiError(
            "分享文件列表解析失败（缺少有效 fid）",
            stage="share_detail",
            diagnostics={"stage": "share_detail", "pwd_id": pwd_id, "pages": pages, "raw_count": len(raw_files)},
        )
    for item in root_entries:
        item["path"] = item["file_name"]
        item["folder_path"] = ""
        item["depth"] = 0

    all_entries: List[Dict[str, Any]] = list(root_entries)
    truncated = False
    seen_folders = {item["fid"] for item in root_entries if item["is_folder"]}
    visited_dirs: set = set()
    queue: List[Tuple[str, str, int]] = [
        (item["fid"], f"{item['file_name']}/", 1)
        for item in root_entries
        if item["is_folder"] and depth_limit > 0
    ]
    while queue and len(all_entries) < entry_limit:
        pdir_fid, folder_path, depth = queue.pop(0)
        if pdir_fid in visited_dirs:
            continue
        visited_dirs.add(pdir_fid)
        children_raw, _child_total, child_pages = await _fetch_share_detail_all(
            cookie_state,
            pwd_id=pwd_id,
            stoken=stoken,
            pdir_fid=pdir_fid,
            page_size=effective_page_size,
            page_limit=page_limit,
        )
        pages += child_pages
        for raw in children_raw:
            child = _normalize_share_file(raw)
            if not child["fid"]:
                continue
            child["path"] = f"{folder_path}{child['file_name']}"
            child["folder_path"] = folder_path
            child["depth"] = depth
            all_entries.append(child)
            if len(all_entries) >= entry_limit:
                truncated = True
                break
            if child["is_folder"] and depth < depth_limit:
                if child["fid"] not in seen_folders:
                    seen_folders.add(child["fid"])
                    queue.append((child["fid"], f"{folder_path}{child['file_name']}/", depth + 1))
    if queue and len(all_entries) >= entry_limit:
        truncated = True

    resolved_files = [
        ResolvedFile(
            file_id=item["fid"],
            name=item["file_name"],
            size=item["size"],
            is_folder=item["is_folder"],
            path=str(item.get("path") or item["file_name"]),
            folder_path=str(item.get("folder_path") or ""),
        )
        for item in all_entries
    ]
    file_count = sum(1 for item in all_entries if not item["is_folder"])
    folder_count = len(all_entries) - file_count
    diagnostics = {
        "provider": "quark",
        "pwd_id": pwd_id,
        "title": title,
        "pages": pages,
        "total": root_total or len(all_entries),
        "entries": len(all_entries),
        "files": file_count,
        "folders": folder_count,
        "recursive": True,
        "max_depth": depth_limit,
        "max_files": entry_limit,
        "truncated": truncated,
        "cookie_rotated": bool(cookie) and cookie_state.text != str(cookie or "").strip(),
    }
    resolved = ResolvedShare(
        share_code=pwd_id,
        share_id=pwd_id,
        pwd=passcode,
        files=resolved_files,
        diagnostics=diagnostics,
    )
    share_ctx: Dict[str, Any] = {
        "provider": "quark",
        "pwd_id": pwd_id,
        "passcode": passcode,
        "stoken": stoken,
        "save_dir_fid": "",
        "save_dir_name": QUARK_SAVE_DIR_NAME,
        "share_url": str(share_url or "").strip(),
        "title": title,
        "total": len(all_entries),
        "files": all_entries,
        "saved_fids": {},
    }
    if cookie_state.text and cookie_state.text != str(cookie or "").strip():
        # 只留在内存 ctx（任务持久化时 `_` 前缀键会被 _compact_share_ctx 丢弃）；
        # 下一次 fetch_quark_download_url 优先用轮换后的新 Cookie。
        share_ctx["_cookie"] = cookie_state.text
        share_ctx["_credentials_updated"] = {"cookie": cookie_state.text}
    if truncated:
        share_ctx["truncated"] = True
    return resolved, share_ctx


# ---------------------------------------------------------------------------
# 转存 + 任务轮询 + 直链
# ---------------------------------------------------------------------------


async def _list_quark_dir(
    cookie_state: _CookieState,
    pdir_fid: str = "0",
    *,
    page_size: int = 100,
) -> List[Dict[str, Any]]:
    """列出网盘目录内容（只取第一页，用于目录复用与转存结果兜底）。"""
    payload = await _call_api(
        "GET",
        _api_url(QUARK_DRIVE_HOST, _FILE_SORT_PATH),
        cookie_state=cookie_state,
        params={
            "pdir_fid": str(pdir_fid or "0"),
            "_page": "1",
            "_size": str(max(1, _as_int(page_size, 100))),
            "_fetch_total": "1",
            "_sort": "file_type:asc,updated_at:desc",
        },
    )
    data = _as_dict(payload.get("data"))
    return [dict(item) for item in _as_list(data.get("list")) if isinstance(item, Mapping)]


async def _find_quark_dir(cookie_state: _CookieState, dir_name: str) -> str:
    """在根目录查找指定名称的文件夹，返回 fid（找不到返回空串）。"""
    target = str(dir_name or "").strip()
    if not target:
        return ""
    entries = await _list_quark_dir(cookie_state, "0")
    for item in entries:
        if _is_folder_entry(item) and str(item.get("file_name") or "").strip() == target:
            return str(item.get("fid") or "").strip()
    return ""


async def _ensure_quark_save_dir(cookie_state: _CookieState, share_ctx: Dict[str, Any]) -> str:
    """确保固定转存目录 /freedeckCY 存在，返回目录 fid。"""
    existing = str(share_ctx.get("save_dir_fid") or "").strip()
    if existing:
        return existing
    dir_name = str(share_ctx.get("save_dir_name") or QUARK_SAVE_DIR_NAME).strip() or QUARK_SAVE_DIR_NAME

    found = await _find_quark_dir(cookie_state, dir_name)
    if found:
        share_ctx["save_dir_fid"] = found
        return found

    try:
        payload = await _call_api(
            "POST",
            _api_url(QUARK_DRIVE_HOST, _FILE_CREATE_PATH),
            cookie_state=cookie_state,
            json={
                "pdir_fid": "0",
                "file_name": dir_name,
                "dir_path": f"/{dir_name}",
                "dir_init_lock": False,
            },
        )
    except QuarkApiError:
        # 并发创建时服务端可能返回“已存在”，再查一次避免直接失败。
        found = await _find_quark_dir(cookie_state, dir_name)
        if found:
            share_ctx["save_dir_fid"] = found
            return found
        raise

    data = _as_dict(payload.get("data"))
    fid = str(data.get("fid") or "").strip()
    if not fid:
        found = await _find_quark_dir(cookie_state, dir_name)
        if found:
            share_ctx["save_dir_fid"] = found
            return found
        raise QuarkApiError(
            f"创建转存目录失败：未返回目录 fid（目录 {dir_name}）",
            stage="mkdir",
            diagnostics={
                "stage": "mkdir",
                "dir_name": dir_name,
                "data_keys": sorted(str(key) for key in data.keys())[:12],
            },
        )
    share_ctx["save_dir_fid"] = fid
    _LOGGER.info("夸克转存目录已就绪: name=%s fid=%s", dir_name, fid)
    return fid


async def _poll_quark_task(cookie_state: _CookieState, task_id: str, *, stage: str = "task") -> Dict[str, Any]:
    """轮询 /task 直到任务完成，返回任务 data；失败/超时抛 QuarkApiError。"""
    task = str(task_id or "").strip()
    if not task:
        raise QuarkApiError("转存任务 ID 为空", stage=stage)
    max_polls = max(1, _as_int(_TASK_MAX_POLLS, 40))
    last_status = -1
    last_message = ""
    for index in range(max_polls):
        payload = await _call_api(
            "GET",
            _api_url(QUARK_DRIVE_HOST, _TASK_PATH),
            cookie_state=cookie_state,
            params={"task_id": task, "retry_index": str(index)},
        )
        data = _as_dict(payload.get("data"))
        status = _as_int(data.get("status"), -1)
        last_status = status
        last_message = str(data.get("message") or data.get("msg") or "").strip()
        if status == 2:
            return data
        if status == 3:
            failure_code = _coerce_code(data.get("code"))
            if failure_code in (None, 0):
                failure_code = _coerce_code(data.get("errno"))
            raise QuarkApiError(
                f"夸克网盘任务执行失败: {last_message or '任务失败'}",
                code=failure_code,
                stage=stage,
                diagnostics={
                    "stage": stage,
                    "task_id": task,
                    "status": status,
                    "retry_index": index,
                    "message": _short_text(last_message),
                },
            )
        if index + 1 < max_polls:
            await _sleep(_TASK_POLL_INTERVAL)
    raise QuarkApiError(
        f"夸克网盘任务轮询超时（task_id={task} status={last_status}）",
        stage=stage,
        diagnostics={
            "stage": stage,
            "task_id": task,
            "status": last_status,
            "polls": max_polls,
            "message": _short_text(last_message),
        },
    )


def _extract_saved_fid(task_data: Mapping[str, Any]) -> str:
    """从 task 完成结果里提取转存后的文件 fid。"""
    if not isinstance(task_data, Mapping):
        return ""
    candidates: List[Any] = []
    save_as = task_data.get("save_as")
    if isinstance(save_as, Mapping):
        for key in ("save_as_top_fids", "save_as_fids", "fid_list", "fids"):
            candidates.append(save_as.get(key))
    for key in ("save_as_top_fids", "save_as_fids", "fid_list", "fids", "to_fids"):
        candidates.append(task_data.get(key))
    for value in candidates:
        if isinstance(value, str) and value.strip():
            return value.strip()
        if isinstance(value, (list, tuple)):
            for item in value:
                if isinstance(item, str) and item.strip():
                    return item.strip()
                if isinstance(item, Mapping):
                    fid = str(item.get("fid") or item.get("file_id") or "").strip()
                    if fid:
                        return fid
    return ""


async def _find_saved_file_fid(cookie_state: _CookieState, save_dir_fid: str, file_name: str) -> str:
    """任务结果缺少 save_as 时，到转存目录按文件名兜底查找 fid。"""
    target = str(file_name or "").strip()
    if not target:
        return ""
    try:
        entries = await _list_quark_dir(cookie_state, save_dir_fid)
    except QuarkApiError as exc:
        _LOGGER.info("夸克转存后目录查询失败（忽略兜底）: %s", exc)
        return ""
    for item in entries:
        if _is_folder_entry(item):
            continue
        if str(item.get("file_name") or "").strip() == target:
            fid = str(item.get("fid") or "").strip()
            if fid:
                return fid
    return ""


async def _save_quark_share_file(
    cookie_state: _CookieState,
    share_ctx: Dict[str, Any],
    entry: Mapping[str, Any],
    save_dir_fid: str,
    display_name: str,
) -> str:
    """提交分享转存任务并等待完成，返回转存后的文件 fid。"""
    file_id = str(entry.get("fid") or "").strip()
    share_fid_token = str(entry.get("share_fid_token") or "").strip()
    if not share_fid_token:
        raise QuarkApiError(
            "分享文件缺少 share_fid_token，无法转存",
            stage="save",
            diagnostics={"stage": "save", "file_id": file_id, "file_name": display_name},
        )

    payload = await _request_share_api(
        "POST",
        _SHARE_SAVE_PATH,
        cookie_state=cookie_state,
        hosts=_SAVE_API_HOST_ORDER,
        json={
            "fid_list": [file_id],
            "fid_token_list": [share_fid_token],
            "to_pdir_fid": save_dir_fid,
            "pwd_id": str(share_ctx.get("pwd_id") or "").strip(),
            "stoken": str(share_ctx.get("stoken") or "").strip(),
            "pdir_fid": "0",
            "pdir_save_all": False,
            "exclude_fids": [],
            "scene": "link",
        },
    )
    data = _as_dict(payload.get("data"))
    task_id = str(data.get("task_id") or "").strip()
    if not task_id:
        raise QuarkApiError(
            "转存任务提交失败：未返回 task_id",
            stage="save",
            diagnostics={
                "stage": "save",
                "file_id": file_id,
                "file_name": display_name,
                "data_keys": sorted(str(key) for key in data.keys())[:12],
            },
        )
    share_ctx["save_task_id"] = task_id

    task_data = await _poll_quark_task(cookie_state, task_id, stage="save")
    saved_fid = _extract_saved_fid(task_data)
    if not saved_fid:
        saved_fid = await _find_saved_file_fid(cookie_state, save_dir_fid, display_name or file_id)
    if not saved_fid:
        raise QuarkApiError(
            "转存任务完成但未取得转存文件 fid",
            stage="save",
            diagnostics={
                "stage": "save",
                "file_id": file_id,
                "file_name": display_name,
                "task_id": task_id,
                "task_keys": sorted(str(key) for key in task_data.keys())[:12],
            },
        )
    return saved_fid


async def _fetch_quark_download_url(
    cookie_state: _CookieState,
    saved_fid: str,
    file_name: str,
    share_ctx: Dict[str, Any],
) -> str:
    """对已转存文件调用 /file/download 获取直链。"""
    payload = await _call_api(
        "POST",
        _api_url(QUARK_DRIVE_HOST, _FILE_DOWNLOAD_PATH),
        cookie_state=cookie_state,
        json={"fids": [str(saved_fid or "").strip()]},
    )
    raw_data = payload.get("data")
    if isinstance(raw_data, list):
        entries = [item for item in raw_data if isinstance(item, Mapping)]
    elif isinstance(raw_data, Mapping):
        entries = [raw_data]
    else:
        entries = []

    download_url = ""
    fallback_url = ""
    for item in entries:
        url_text = str(item.get("download_url") or item.get("url") or "").strip()
        if not url_text:
            continue
        if not fallback_url:
            fallback_url = url_text
        item_fid = str(item.get("fid") or "").strip()
        if not item_fid or item_fid == str(saved_fid):
            download_url = url_text
            break
    download_url = download_url or fallback_url
    if not download_url:
        raise QuarkApiError(
            "获取下载直链失败：接口未返回 download_url",
            stage="download",
            diagnostics={
                "stage": "download",
                "saved_fid": str(saved_fid or ""),
                "file_name": str(file_name or ""),
                "data_type": type(raw_data).__name__,
            },
        )
    if not download_url.lower().startswith(("http://", "https://")):
        raise QuarkApiError(
            "获取下载直链失败：download_url 格式异常",
            stage="download",
            diagnostics={
                "stage": "download",
                "saved_fid": str(saved_fid or ""),
                "file_name": str(file_name or ""),
                "url_head": _short_text(download_url, 80),
            },
        )
    return download_url


async def fetch_quark_download_url(
    cookie: str,
    share_ctx: Dict[str, Any],
    file_id: str,
    file_name: str = "",
) -> str:
    """获取分享内单文件的可下载直链。

    流程：校验上下文 -> 确保 /freedeckCY 目录 -> （按需）转存 -> 轮询任务 -> /file/download。
    成功后 share_ctx 会更新 save_dir_fid 与 saved_fids（源 fid -> 转存 fid）。
    """
    if not isinstance(share_ctx, dict):
        raise QuarkApiError("夸克网盘下载上下文无效", stage="download")

    provider = str(share_ctx.get("provider") or "quark").strip().lower()
    if provider and provider != "quark":
        raise QuarkApiError(
            f"下载上下文 provider 不匹配: {provider}",
            stage="download",
            diagnostics={"stage": "download", "provider": provider},
        )

    pwd_id = str(share_ctx.get("pwd_id") or "").strip()
    stoken = str(share_ctx.get("stoken") or "").strip()
    if not pwd_id or not stoken:
        raise QuarkApiError(
            "夸克网盘下载上下文不完整（缺少 pwd_id/stoken）",
            stage="download",
            diagnostics={"stage": "download", "pwd_id": pwd_id, "has_stoken": bool(stoken)},
        )

    target = str(file_id or "").strip()
    if not target:
        raise QuarkApiError("file_id 无效", stage="download")

    files = [item for item in _as_list(share_ctx.get("files")) if isinstance(item, Mapping)]
    entry = next((item for item in files if str(item.get("fid") or "").strip() == target), None)
    if entry is None:
        raise QuarkApiError(
            f"分享中未找到文件 file_id={target}",
            stage="download",
            diagnostics={"stage": "download", "file_id": target, "file_count": len(files)},
        )
    display_name = str(file_name or entry.get("file_name") or "").strip() or target
    if _is_folder_entry(entry):
        raise QuarkApiError(
            f"不支持直接下载文件夹: {display_name}",
            stage="download",
            diagnostics={"stage": "download", "file_id": target, "file_name": display_name},
        )

    # 解析阶段若已轮换过 __puus，优先用内存里较新的 Cookie（`_` 前缀键不会落盘）。
    effective_cookie = str(share_ctx.get("_cookie") or cookie or "").strip()
    cookie_state = _CookieState(effective_cookie)
    original_cookie = cookie_state.text
    try:
        save_dir_fid = await _ensure_quark_save_dir(cookie_state, share_ctx)

        saved_fids = share_ctx.get("saved_fids")
        if not isinstance(saved_fids, dict):
            saved_fids = {}
            share_ctx["saved_fids"] = saved_fids
        saved_fid = str(saved_fids.get(target) or "").strip()
        if not saved_fid:
            saved_fid = await _save_quark_share_file(
                cookie_state, share_ctx, entry, save_dir_fid, display_name
            )
            saved_fids[target] = saved_fid
            share_ctx["saved_fids"] = saved_fids

        return await _fetch_quark_download_url(cookie_state, saved_fid, display_name, share_ctx)
    finally:
        if cookie_state.text and cookie_state.text != original_cookie:
            # 供 install_flow 回写 store（login_flow 保存的 Cookie 会被服务端轮换）。
            share_ctx["_cookie"] = cookie_state.text
            share_ctx["_credentials_updated"] = {"cookie": cookie_state.text}


# ---------------------------------------------------------------------------
# 清理与健康检查
# ---------------------------------------------------------------------------


def _collect_saved_fids(share_ctx: Mapping[str, Any]) -> List[str]:
    """收集本组已转存文件 fid（去重、保序）。"""
    raw = share_ctx.get("saved_fids") if isinstance(share_ctx, Mapping) else None
    values: List[Any] = []
    if isinstance(raw, Mapping):
        values = list(raw.values())
    elif isinstance(raw, (list, tuple, set)):
        values = list(raw)
    ordered: List[str] = []
    seen = set()
    for item in values:
        fid = str(item or "").strip()
        if not fid or fid in seen:
            continue
        seen.add(fid)
        ordered.append(fid)
    return ordered


async def cleanup_quark_transfer(cookie: str, share_ctx: Dict[str, Any]) -> Dict[str, Any]:
    """删除本组转存到网盘的文件（失败不抛异常）。

    返回 {"ok": bool, "deleted": int, "error": str}；ok=False 时保留 saved_fids，
    便于调用方稍后重试清理。
    """
    result: Dict[str, Any] = {"ok": True, "deleted": 0, "error": ""}
    try:
        if not isinstance(share_ctx, dict):
            raise QuarkApiError("夸克网盘转存上下文无效", stage="cleanup")
        fids = _collect_saved_fids(share_ctx)
        if not fids:
            return result
        cookie_state = _CookieState(str(share_ctx.get("_cookie") or cookie or ""))
        payload = await _call_api(
            "POST",
            _api_url(QUARK_DRIVE_HOST, _FILE_DELETE_PATH),
            cookie_state=cookie_state,
            json={"action_type": 2, "filelist": fids, "exclude_fids": []},
        )
        data = _as_dict(payload.get("data"))
        task_id = str(data.get("task_id") or "").strip()
        if task_id:
            await _poll_quark_task(cookie_state, task_id, stage="delete")
        share_ctx["saved_fids"] = {}
        result["deleted"] = len(fids)
        if cookie_state.text and cookie_state.text != str(cookie or "").strip():
            share_ctx["_cookie"] = cookie_state.text
            share_ctx["_credentials_updated"] = {"cookie": cookie_state.text}
    except Exception as exc:  # noqa: BLE001 - 清理失败不能影响主安装流程
        result["ok"] = False
        result["error"] = str(exc) or type(exc).__name__
        _LOGGER.warning("夸克网盘转存清理失败: %s", result["error"])
    return result


async def _fetch_quark_nickname(cookie_state: _CookieState) -> str:
    """尽力获取昵称（失败返回空串，不影响健康检查结论）。"""
    try:
        payload = await _call_api(
            "GET",
            _ACCOUNT_INFO_URL,
            cookie_state=cookie_state,
            params={"fr": "pc", "platform": "pc"},
        )
    except Exception:  # noqa: BLE001 - 昵称只是附加信息，任何失败都降级为空
        return ""
    data = _as_dict(payload.get("data"))
    return str(data.get("nickname") or data.get("user_name") or data.get("userName") or "").strip()


def _quark_error_statuses(exc: QuarkApiError) -> set[int]:
    """异常里可能来自 HTTP 状态码的数值（code 与 diagnostics.status）。"""
    statuses: set[int] = set()
    for value in (exc.code, exc.diagnostics.get("status")):
        numeric = _coerce_code(value)
        if numeric is not None:
            statuses.add(numeric)
    return statuses


def _is_quark_405_error(exc: Any) -> bool:
    """异常（QuarkApiError 或任意带 code/diagnostics 的异常）是否来自 HTTP 405。"""
    if isinstance(exc, QuarkApiError):
        return 405 in _quark_error_statuses(exc)
    statuses: set[int] = set()
    for value in (getattr(exc, "code", None),):
        numeric = _coerce_code(value)
        if numeric is not None:
            statuses.add(numeric)
    diagnostics = getattr(exc, "diagnostics", None)
    if isinstance(diagnostics, Mapping):
        numeric = _coerce_code(diagnostics.get("status"))
        if numeric is not None:
            statuses.add(numeric)
    return 405 in statuses


def _is_quark_unavailable_error(exc: QuarkApiError) -> bool:
    """405/5xx/429/HTML/网络等接口层错误：不能判成 Cookie 登录失效。"""
    statuses = _quark_error_statuses(exc)
    # HTTP 5xx/405/408/425/429 优先判 unavailable，即使响应体碰巧带 auth 字样。
    if any(status >= 500 or status in _HEALTH_UNAVAILABLE_HTTP for status in statuses):
        return True
    if is_quark_auth_error(exc):
        return False
    return exc.stage in {"network", "parse", "empty_response", "http"}


def _mark_quark_health_405_cooldown() -> None:
    global _HEALTH_405_COOLDOWN_UNTIL
    _HEALTH_405_COOLDOWN_UNTIL = time.monotonic() + _HEALTH_405_COOLDOWN_SECONDS


def _health_unavailable(error: str = "") -> Dict[str, Any]:
    """健康检查接口层不可用：保持登录态，不误报 login_invalid。"""
    return {
        "ok": False,
        "stage": "unavailable",
        "message": "夸克网盘接口暂时不可用，登录态已保留，请稍后重试",
        "error": str(error or "夸克网盘接口暂时不可用，登录态已保留"),
        "user": "",
        "member_type": "",
        "total_capacity": 0,
        "use_capacity": 0,
    }


def _health_failure(exc: QuarkApiError) -> Dict[str, Any]:
    """把登录校验异常转成稳定的返回结构。"""
    if _is_quark_unavailable_error(exc):
        if 405 in _quark_error_statuses(exc):
            _mark_quark_health_405_cooldown()
        return _health_unavailable(str(exc))
    if is_quark_auth_error(exc):
        stage = "login_invalid"
        message = "夸克网盘登录已失效，请重新获取 Cookie"
    else:
        stage = exc.stage or "error"
        message = f"夸克网盘登录校验失败：{exc}"
    return {
        "ok": False,
        "stage": stage,
        "message": message,
        "error": str(exc) or message,
        "user": "",
        "member_type": "",
        "total_capacity": 0,
        "use_capacity": 0,
    }


async def check_quark_health(cookie: str) -> Dict[str, Any]:
    """校验夸克网盘登录态。

    优先 /1/clouddrive/member，失败再尝试 /account/info；任何失败都返回
    {"ok": False, ...}，不向调用方抛未处理异常（401/403 同样被吞掉）。
    """
    cookie_text = str(cookie or "").strip()
    if not cookie_text:
        return {
            "ok": False,
            "stage": "login",
            "message": "未登录夸克网盘（Cookie 为空）",
            "error": "未登录夸克网盘（Cookie 为空）",
            "user": "",
            "member_type": "",
            "total_capacity": 0,
            "use_capacity": 0,
        }

    if time.monotonic() < _HEALTH_405_COOLDOWN_UNTIL:
        return _health_unavailable("夸克网盘接口暂时不可用（405 冷却中）")

    cookie_state = _CookieState(cookie_text)
    try:
        payload = await _call_api(
            "GET",
            _api_url(QUARK_WEB_HOST, _MEMBER_PATH),
            cookie_state=cookie_state,
        )
    except Exception as member_exc:  # noqa: BLE001 - /member 失败时降级到 /account/info 再判断
        member_405 = _is_quark_405_error(member_exc)
        try:
            account = await _call_api(
                "GET",
                _ACCOUNT_INFO_URL,
                cookie_state=cookie_state,
                params={"fr": "pc", "platform": "pc"},
            )
        except QuarkApiError as exc:
            result = _health_failure(exc)
            # 首次 /member 405 也要记住：兜底也失败（且非明确登录失效）时置冷却，
            # 避免每次 health 都先敲一遍已 405 的 /member。
            if member_405 and result.get("stage") == "unavailable":
                _mark_quark_health_405_cooldown()
            return result
        except Exception as exc:  # noqa: BLE001 - 健康检查对调用方永不抛异常
            if member_405:
                _mark_quark_health_405_cooldown()
                return _health_unavailable(f"夸克网盘登录校验失败：{exc}")
            return _health_failure(QuarkApiError(f"夸克网盘登录校验失败：{exc}", stage="error"))
        account_data = _as_dict(account.get("data"))
        user = str(account_data.get("nickname") or account_data.get("user_name") or "").strip()
        result = {
            "ok": True,
            "stage": "ok",
            "message": "夸克网盘登录正常",
            "error": "",
            "user": user,
            "member_type": "",
            "total_capacity": 0,
            "use_capacity": 0,
        }
        if cookie_state.text != cookie_text:
            result["_credentials_updated"] = {"cookie": cookie_state.text}
        return result

    data = _as_dict(payload.get("data"))
    user = await _fetch_quark_nickname(cookie_state)
    result = {
        "ok": True,
        "stage": "ok",
        "message": "夸克网盘登录正常",
        "error": "",
        "user": user,
        "member_type": str(data.get("member_type") or "").strip(),
        "total_capacity": max(0, _as_int(data.get("total_capacity"), 0)),
        "use_capacity": max(0, _as_int(data.get("use_capacity"), 0)),
    }
    # 健康检查期间的 Cookie 轮换（__puus 等）由 login_flow 消费并写回 store；
    # 键名带下划线，前端只拿 login_flow 白名单里的字段，不会透传。
    if cookie_state.text != cookie_text:
        result["_credentials_updated"] = {"cookie": cookie_state.text}
    return result


__all__ = [
    "QUARK_REFERER",
    "QUARK_UA",
    "QUARK_HOSTS",
    "QUARK_WEB_HOST",
    "QUARK_DRIVE_HOST",
    "QUARK_SHARE_HOST",
    "QUARK_FALLBACK_SHARE_HOST",
    "QUARK_SAVE_DIR_NAME",
    "QUARK_SAVE_DIR_PATH",
    "QUARK_CLIENT_REV",
    "QuarkApiError",
    "is_quark_auth_error",
    "parse_quark_share_url",
    "quark_headers",
    "resolve_quark_share",
    "fetch_quark_download_url",
    "cleanup_quark_transfer",
    "check_quark_health",
]
