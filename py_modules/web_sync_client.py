"""freedeckCY Web 账号与游戏级云存档（Save Vault）客户端。

服务端接口（Web 1.64.0 起，默认从内置目录地址推导）::

    POST   /api/account/login            JSON {username, password}
         -> {ok, token, username, expires_at}
    GET    /api/account/me               Header: Authorization: Bearer <token>
         -> {ok, username, user_id}
    POST   /api/save-vault/upload        ?game_id=&platform=&device_name=
         multipart/form-data 字段 file（zip 字节）
         -> {ok, id, game_id, platform, device_name, size, sha256, created_at}
    GET    /api/save-vault/list          ?game_id=
         -> 裸数组 [{id, game_id, platform, device_name, size, sha256, created_at}]
    GET    /api/save-vault/download/{save_id}
         -> zip 字节（Content-Type: application/zip）
    DELETE /api/save-vault/{save_id}     -> {ok, id, deleted}

服务端约束（客户端做同样的本地校验，尽量不发无效请求）：

- ``game_id``：``[A-Za-z0-9._-]{1,64}``，拒绝 ``.`` / ``..``；
- ``save_id``：``[A-Za-z0-9_-]{8,64}``（服务端白名单，同时是路径穿越防线）；
- ``platform``：``[A-Za-z0-9._-]{1,32}``，空值按 ``pc`` 处理；
- ``device_name``：去控制字符/折叠空白后最多 80 字符；
- 单个 zip ≤ 64MB；每个游戏服务端只保留最近 10 份存档（超出自动淘汰最旧）。

设计约束：

- **纯内存会话**：token / username / expires_at 只保存在实例字段中；本模块
  不读写任何文件（显式给定的下载目标文件除外）、不导入 Decky/config、
  不修改插件状态。需要持久化时由调用方把 :attr:`WebSyncClient.token` /
  :attr:`WebSyncClient.username` 写入自己的 store，下次启动用
  :meth:`WebSyncClient.set_token` 恢复（是否校验 token 由调用方决定）。
- 所有失败统一抛 :class:`WebSyncError`，带 ``status``（HTTP 状态码；0 表示
  未拿到 HTTP 响应：参数/本地文件/网络层错误）与 ``code``（稳定错误码，
  见 ``CODE_*`` 常量），便于服务层区分「未登录 / token 失效 / 文件过大 /
  网络不可用」等分支。
- 每次请求单独建 ``aiohttp.ClientSession``（与仓库其它 HTTP 客户端一致），
  请求结束即释放连接；实例不绑定事件循环，但同一实例不要跨线程/跨事件
  循环共享（token 是普通字段，读写在单线程事件循环内完成）。
- :meth:`WebSyncClient.download_save` 只写调用方给定的 ``target_path``，该
  路径的合法性与「不要写到存档目录之外」由调用方保证；本模块仍会校验
  ``save_id`` 白名单并原子落盘（先写同目录临时文件，成功后 ``os.replace``，
  失败/取消时清理临时文件），不会留下半截 zip。
"""

from __future__ import annotations

import asyncio
import hashlib
import math
import os
import re
import tempfile
import time
from typing import Any, Dict, List, Union
from urllib.parse import quote, urlsplit

import aiohttp

from tianyi_client import build_tls_context


def _tls_connector():
    """构建带内置 CA 的连接器；测试假 aiohttp 无 TCPConnector 时回退为 None。"""
    try:
        return aiohttp.TCPConnector(ssl=build_tls_context())
    except Exception:
        return None

# ---------------------------------------------------------------------------
# 公共常量
# ---------------------------------------------------------------------------

def _default_base_url() -> str:
    """默认 Web 服务地址：优先环境变量，否则从内置目录 URL 推导，不在仓库写死。"""
    override = str(os.environ.get("FREEDECKCY_WEB_BASE", "") or "").strip()
    if override:
        return override.rstrip("/")
    try:
        import config

        parsed = urlsplit(str(getattr(config, "DEFAULT_CATALOG_CSV_URL", "") or ""))
        if parsed.scheme in {"http", "https"} and parsed.netloc:
            return f"{parsed.scheme}://{parsed.netloc}"
    except Exception:
        pass
    return ""


DEFAULT_BASE_URL = _default_base_url()
DEFAULT_TIMEOUT = 30.0
DEFAULT_DEVICE_NAME = "Steam Deck"
DEFAULT_PLATFORM = "pc"

# 服务端单文件上限（SAVE_VAULT_MAX_BYTES），客户端在发请求前先拦截。
MAX_SAVE_BYTES = 64 * 1024 * 1024
# 下载分块大小：兼顾内存占用（Steam Deck 内存有限）与 syscall 次数。
DOWNLOAD_CHUNK_BYTES = 64 * 1024

MAX_TOKEN_LENGTH = 4096
MAX_GAME_ID_LENGTH = 64
MAX_SAVE_ID_LENGTH = 64
MIN_SAVE_ID_LENGTH = 8
MAX_PLATFORM_LENGTH = 32
MAX_DEVICE_NAME_LENGTH = 80
MAX_USERNAME_LENGTH = 64
MAX_PASSWORD_LENGTH = 256
MAX_UPLOAD_FILENAME_LENGTH = 100

GAME_ID_PATTERN = re.compile(r"^[A-Za-z0-9._-]{1,64}$")
SAVE_ID_PATTERN = re.compile(r"^[A-Za-z0-9_-]{8,64}$")
PLATFORM_PATTERN = re.compile(r"^[A-Za-z0-9._-]{1,32}$")
_CONTROL_CHARS_RE = re.compile(r"[\x00-\x1f\x7f]")

# API 路径（测试与后续服务层可直接引用，避免字符串散落）。
LOGIN_PATH = "/api/account/login"
ACCOUNT_ME_PATH = "/api/account/me"
SAVE_VAULT_LIST_PATH = "/api/save-vault/list"
SAVE_VAULT_UPLOAD_PATH = "/api/save-vault/upload"
SAVE_VAULT_DOWNLOAD_PATH = "/api/save-vault/download/{save_id}"
SAVE_VAULT_ITEM_PATH = "/api/save-vault/{save_id}"

# ---------------------------------------------------------------------------
# 错误码（WebSyncError.code）
# ---------------------------------------------------------------------------

CODE_INVALID_ARGUMENT = "invalid_argument"
CODE_INVALID_BASE_URL = "invalid_base_url"
CODE_INVALID_GAME_ID = "invalid_game_id"
CODE_INVALID_SAVE_ID = "invalid_save_id"
CODE_INVALID_PLATFORM = "invalid_platform"
CODE_INVALID_TOKEN = "invalid_token"
CODE_INVALID_RESPONSE = "invalid_response"
CODE_INVALID_TARGET = "invalid_target"
CODE_NOT_LOGGED_IN = "not_logged_in"
CODE_AUTH_FAILED = "auth_failed"
CODE_UNAUTHORIZED = "unauthorized"
CODE_FORBIDDEN = "forbidden"
CODE_BAD_REQUEST = "bad_request"
CODE_NOT_FOUND = "not_found"
CODE_TOO_LARGE = "too_large"
CODE_RATE_LIMITED = "rate_limited"
CODE_SERVER_ERROR = "server_error"
CODE_HTTP_ERROR = "http_error"
CODE_NETWORK_ERROR = "network_error"
CODE_TIMEOUT = "timeout"
CODE_FILE_NOT_FOUND = "file_not_found"
CODE_EMPTY_FILE = "empty_file"
CODE_WRITE_FAILED = "write_failed"


class WebSyncError(RuntimeError):
    """freedeckCY Web 同步接口错误。

    :param message: 面向用户/日志的可读错误信息（保证非空）
    :param status: HTTP 状态码；0 表示未拿到 HTTP 响应
                   （本地参数/文件校验失败、网络层错误、超时）
    :param code: 稳定的机器可读错误码，见模块级 ``CODE_*`` 常量
    """

    def __init__(self, message: str, status: int = 0, code: str = "") -> None:
        text = str(message or "").strip() or "Web 云存档请求失败"
        super().__init__(text)
        self.message = text
        self.status = max(0, int(status or 0))
        self.code = str(code or "").strip() or CODE_HTTP_ERROR


# ---------------------------------------------------------------------------
# 本地校验 / 归一化工具（纯函数，方便单测）
# ---------------------------------------------------------------------------


def _clean_text(value: Any) -> str:
    """去掉 NUL 与控制字符（只用于展示/元数据字段，不用于密码原文）。"""
    text = str(value if value is not None else "").replace("\x00", "")
    return _CONTROL_CHARS_RE.sub("", text)


def _normalize_base_url(value: Any) -> str:
    """校验并归一化 base_url（去掉末尾 ``/``，拒绝 query/fragment）。"""
    text = str(value if value is not None else "").strip()
    if not text:
        raise WebSyncError("base_url 不能为空", code=CODE_INVALID_BASE_URL)
    try:
        parsed = urlsplit(text)
    except ValueError as exc:
        raise WebSyncError(f"base_url 不合法：{text[:200]}", code=CODE_INVALID_BASE_URL) from exc
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        raise WebSyncError(
            f"base_url 不合法（需要 http(s)://host[:port]）：{text[:200]}",
            code=CODE_INVALID_BASE_URL,
        )
    if parsed.query or parsed.fragment:
        raise WebSyncError("base_url 不能带 query/fragment", code=CODE_INVALID_BASE_URL)
    return text.rstrip("/")


def _normalize_timeout(value: Any) -> float:
    """校验请求超时（秒），返回 float。"""
    try:
        timeout = float(value)
    except (TypeError, ValueError) as exc:
        raise WebSyncError("timeout 必须是正数（秒）", code=CODE_INVALID_ARGUMENT) from exc
    if not math.isfinite(timeout) or timeout <= 0:
        raise WebSyncError("timeout 必须是正数（秒）", code=CODE_INVALID_ARGUMENT)
    return timeout


def _normalize_game_id(value: Any) -> str:
    """校验 game_id；非法时抛 ``CODE_INVALID_GAME_ID``。"""
    game_id = str(value if value is not None else "").strip()
    if not game_id:
        raise WebSyncError("缺少 game_id", code=CODE_INVALID_GAME_ID)
    if (
        len(game_id) > MAX_GAME_ID_LENGTH
        or game_id in {".", ".."}
        or not GAME_ID_PATTERN.fullmatch(game_id)
    ):
        raise WebSyncError(
            f"game_id 不合法（1-{MAX_GAME_ID_LENGTH} 位，仅限字母、数字、. _ -）："
            f"{_clean_text(game_id)[:80]}",
            code=CODE_INVALID_GAME_ID,
        )
    return game_id


def _normalize_save_id(value: Any) -> str:
    """校验 save_id；非法时抛 ``CODE_INVALID_SAVE_ID``（同时挡住路径穿越）。"""
    save_id = str(value if value is not None else "").strip()
    if not save_id:
        raise WebSyncError("缺少 save_id", code=CODE_INVALID_SAVE_ID)
    if (
        len(save_id) < MIN_SAVE_ID_LENGTH
        or len(save_id) > MAX_SAVE_ID_LENGTH
        or not SAVE_ID_PATTERN.fullmatch(save_id)
    ):
        raise WebSyncError(
            f"save_id 不合法（{MIN_SAVE_ID_LENGTH}-{MAX_SAVE_ID_LENGTH} 位，仅限字母、数字、_ -）："
            f"{_clean_text(save_id)[:80]}",
            code=CODE_INVALID_SAVE_ID,
        )
    return save_id


def _normalize_platform(value: Any) -> str:
    """校验 platform；空值归一化为 ``pc``。"""
    platform = str(value if value is not None else "").strip()
    if not platform:
        return DEFAULT_PLATFORM
    if len(platform) > MAX_PLATFORM_LENGTH or not PLATFORM_PATTERN.fullmatch(platform):
        raise WebSyncError(
            f"platform 不合法（1-{MAX_PLATFORM_LENGTH} 位，仅限字母、数字、. _ -）："
            f"{_clean_text(platform)[:80]}",
            code=CODE_INVALID_PLATFORM,
        )
    return platform


def _clean_device_name(value: Any) -> str:
    """去控制字符、折叠空白并截断到 80 字符。"""
    text = " ".join(_clean_text(value).split())
    return text[:MAX_DEVICE_NAME_LENGTH]


def _normalize_token(value: Any) -> str:
    """归一化外部注入的 token；空串表示清除。"""
    token = str(value if value is not None else "").strip()
    if not token:
        return ""
    if token.lower().startswith("bearer "):
        # 兼容调用方误传入完整 Authorization 头的情况。
        token = token[7:].strip()
    if not token or len(token) > MAX_TOKEN_LENGTH or any(ch.isspace() for ch in token):
        raise WebSyncError("token 不合法", code=CODE_INVALID_TOKEN)
    return token


def _safe_upload_filename(path: Any) -> str:
    """把本地 zip 路径压成 multipart 里安全的文件名。

    服务端不持久化文件名（id 由服务端生成），这里只保证：
    去掉目录部分与控制字符、只保留 ``[A-Za-z0-9._-]``、不以 ``.``/``_``
    开头结尾、长度受控，避免 multipart 头注入与跨平台路径分隔符差异。
    """
    raw = str(path if path is not None else "")
    name = os.path.basename(raw.replace("\\", "/"))
    name = _CONTROL_CHARS_RE.sub("", name).strip()
    name = re.sub(r"[^A-Za-z0-9._-]+", "_", name).strip("._")
    if not name:
        name = "save.zip"
    if len(name) > MAX_UPLOAD_FILENAME_LENGTH:
        stem, dot, suffix = name.rpartition(".")
        if dot and 0 < len(suffix) <= 10:
            name = f"{stem[: MAX_UPLOAD_FILENAME_LENGTH - len(suffix) - 1]}.{suffix}"
        else:
            name = name[:MAX_UPLOAD_FILENAME_LENGTH]
    return name or "save.zip"


def _payload_message(payload: Any) -> str:
    """从服务端错误 JSON 里提取可读 message（兼容 FastAPI ``detail``）。"""
    if isinstance(payload, dict):
        for key in ("message", "detail", "error", "msg"):
            value = payload.get(key)
            if isinstance(value, str):
                text = _clean_text(value).strip()
                if text:
                    return text
            elif isinstance(value, dict):
                inner = _payload_message(value)
                if inner:
                    return inner
    return ""


def _http_error_code(status: int, unauthorized_code: str = CODE_UNAUTHORIZED) -> str:
    """HTTP 状态码 -> 稳定错误码。"""
    if status == 400:
        return CODE_BAD_REQUEST
    if status == 401:
        return unauthorized_code
    if status == 403:
        return CODE_FORBIDDEN
    if status == 404:
        return CODE_NOT_FOUND
    if status == 413:
        return CODE_TOO_LARGE
    if status == 429:
        return CODE_RATE_LIMITED
    if 500 <= status < 600:
        return CODE_SERVER_ERROR
    return CODE_HTTP_ERROR


# ---------------------------------------------------------------------------
# 客户端
# ---------------------------------------------------------------------------


class WebSyncClient:
    """freedeckCY Web 账号 + Save Vault 云存档客户端（asyncio / aiohttp）。

    典型用法::

        client = WebSyncClient(device_name="Steam Deck OLED")
        await client.login("user", "password")          # token 仅存内存
        saves = await client.list_saves("game-1")
        await client.upload_save("game-1", "pc", "/tmp/save.zip")
        await client.download_save(saves[0]["id"], "/tmp/restore.zip")
        await client.delete_save(saves[-1]["id"])
        await client.logout()

    登录态恢复（由调用方从插件 store 读取）::

        client.set_token(stored_token, stored_username)
        if await client.status() is False:              # token 过期/失效
            await client.login(...)
    """

    def __init__(
        self,
        base_url: str = DEFAULT_BASE_URL,
        device_name: str = DEFAULT_DEVICE_NAME,
        timeout: float = DEFAULT_TIMEOUT,
    ) -> None:
        self._base_url = _normalize_base_url(base_url)
        self._device_name = _clean_device_name(device_name)
        self._timeout = _normalize_timeout(timeout)
        self._token = ""
        self._username = ""
        self._user_id = ""
        self._expires_at = 0

    def __repr__(self) -> str:
        # 不输出 token，避免日志/异常链泄露凭证。
        return f"<WebSyncClient base_url={self._base_url!r} logged_in={self.logged_in}>"

    # -- 会话状态（只读属性 + token 可写） --------------------------------

    @property
    def base_url(self) -> str:
        """服务端根地址（已去掉末尾 ``/``）。"""
        return self._base_url

    @property
    def device_name(self) -> str:
        """本机设备名（上传时写入存档元数据）。"""
        return self._device_name

    @device_name.setter
    def device_name(self, value: str) -> None:
        self._device_name = _clean_device_name(value)

    @property
    def timeout(self) -> float:
        """单次请求超时（秒）。"""
        return self._timeout

    @property
    def username(self) -> str:
        """当前登录用户名；未登录时为空串。"""
        return self._username

    @property
    def user_id(self) -> str:
        """服务端账号 ID（仅 ``status()`` 联网校验后可得）；未知时为空串。"""
        return self._user_id

    @property
    def expires_at(self) -> int:
        """token 过期时间戳（秒）；``0`` 表示未知（``set_token`` 注入时）。"""
        return self._expires_at

    @property
    def logged_in(self) -> bool:
        """本实例是否持有 token（不联网，不校验有效性）。"""
        return bool(self._token)

    @property
    def token(self) -> str:
        """当前 Bearer token；未登录时为空串。"""
        return self._token

    @token.setter
    def token(self, value: str) -> None:
        # 等价于 set_token(value)：会清空 username（因为无法确认归属）。
        self.set_token(value)

    def set_token(self, token: str, username: str = "") -> None:
        """离线恢复/注入会话（不联网、不校验签名，是否失效由服务端判定）。

        :param token: Bearer token；传空串等价于 logout（清空整个会话）
        :param username: 已知用户名，仅用于本地展示；空串表示未知
        :raises WebSyncError: token 含空白/超长时 ``CODE_INVALID_TOKEN``
        """
        value = _normalize_token(token)
        if not value:
            self._reset_session()
            return
        self._token = value
        self._username = _clean_text(username).strip()[:MAX_USERNAME_LENGTH]
        self._user_id = ""
        self._expires_at = 0

    def _reset_session(self) -> None:
        self._token = ""
        self._username = ""
        self._user_id = ""
        self._expires_at = 0

    def _require_login(self) -> None:
        if not self._token:
            raise WebSyncError("尚未登录 Web 账号", code=CODE_NOT_LOGGED_IN)

    # -- 账号接口 ---------------------------------------------------------

    async def login(self, username: str, password: str) -> Dict[str, Any]:
        """登录并保存 token/username/expires_at（只存内存）。

        本地先做与服务器一致的轻量校验（非空、长度上限），成功后才替换
        当前会话；登录失败不会清掉已有 token。

        :return: 服务端响应 ``{ok, token, username, expires_at}``
        :raises WebSyncError: ``CODE_AUTH_FAILED``（401 用户名/密码错误）、
            ``CODE_INVALID_ARGUMENT``（本地参数非法）、
            ``CODE_TIMEOUT`` / ``CODE_NETWORK_ERROR`` / ``CODE_INVALID_RESPONSE``
        """
        name = _clean_text(username).strip()
        secret = str(password if password is not None else "")
        if not name or not secret:
            raise WebSyncError("登录失败：请输入用户名和密码", code=CODE_INVALID_ARGUMENT)
        if len(name) > MAX_USERNAME_LENGTH or len(secret) > MAX_PASSWORD_LENGTH:
            raise WebSyncError("登录失败：用户名或密码过长", code=CODE_INVALID_ARGUMENT)

        payload = await self._request_json(
            "POST",
            LOGIN_PATH,
            json_body={"username": name, "password": secret},
            auth=False,
            what="登录失败",
            unauthorized_code=CODE_AUTH_FAILED,
        )
        if not isinstance(payload, dict) or payload.get("ok") is not True:
            raise WebSyncError("登录失败：服务端响应格式异常", code=CODE_INVALID_RESPONSE)
        token = str(payload.get("token") or "").strip()
        if not token or len(token) > MAX_TOKEN_LENGTH:
            raise WebSyncError("登录失败：服务端返回的 token 不合法", code=CODE_INVALID_RESPONSE)

        self._token = token
        self._user_id = ""
        self._username = (
            _clean_text(payload.get("username") or "").strip()[:MAX_USERNAME_LENGTH] or name
        )
        expires_raw = payload.get("expires_at")
        try:
            self._expires_at = max(0, int(expires_raw)) if expires_raw is not None else 0
        except (TypeError, ValueError):
            self._expires_at = 0
        return dict(payload)

    async def status(self, verify: bool = True) -> Union[bool, Dict[str, Any]]:
        """查询当前登录态。

        - 未持有 token（或本地已知过期）：返回 ``False``，不联网；
        - ``verify=False``：不联网，直接返回已保存的会话视图 dict；
        - ``verify=True``：``GET /api/account/me`` 校验；成功返回::

              {ok: True, logged_in: True, username, user_id,
               expires_at, device_name}

          token 失效（401/403）时清空内存会话并返回 ``False``；其它失败
          （网络/超时/服务端 5xx）抛 ``WebSyncError``，不会误清登录态。

        :return: ``False`` 或会话信息 dict（不含 token 本身）
        """
        if not self._token:
            return False
        if self._expires_at and int(time.time()) >= self._expires_at:
            self._reset_session()
            return False
        if not verify:
            return self._session_view()

        try:
            payload = await self._request_json(
                "GET",
                ACCOUNT_ME_PATH,
                what="读取账号信息失败",
            )
        except WebSyncError as exc:
            if exc.status in (401, 403):
                self._reset_session()
                return False
            raise
        if not isinstance(payload, dict) or payload.get("ok") is not True:
            raise WebSyncError(
                "读取账号信息失败：服务端响应缺少账号信息",
                code=CODE_INVALID_RESPONSE,
            )
        username = _clean_text(payload.get("username") or "").strip()[:MAX_USERNAME_LENGTH]
        if username:
            self._username = username
        self._user_id = _clean_text(payload.get("user_id") or "").strip()
        return self._session_view()

    async def logout(self) -> Dict[str, Any]:
        """清除内存中的 token/用户名（不联网，服务端 token 到期自然失效）。

        :return: ``{ok: True, logged_in: False}``
        """
        self._reset_session()
        return {"ok": True, "logged_in": False}

    def _session_view(self) -> Dict[str, Any]:
        return {
            "ok": True,
            "logged_in": True,
            "username": self._username,
            "user_id": self._user_id,
            "expires_at": self._expires_at,
            "device_name": self._device_name,
        }

    # -- 云存档接口 -------------------------------------------------------

    async def list_saves(self, game_id: str) -> List[Dict[str, Any]]:
        """列出某游戏的云存档（服务端按新到旧排序，裸数组）。

        :raises WebSyncError: 参数非法 / 未登录 / HTTP / 网络 / 响应格式错误
        """
        self._require_login()
        gid = _normalize_game_id(game_id)
        payload = await self._request_json(
            "GET",
            SAVE_VAULT_LIST_PATH,
            params={"game_id": gid},
            what="读取云存档列表失败",
        )
        if not isinstance(payload, list):
            raise WebSyncError(
                "读取云存档列表失败：服务端响应不是数组",
                code=CODE_INVALID_RESPONSE,
            )
        items: List[Dict[str, Any]] = []
        for item in payload:
            if not isinstance(item, dict):
                raise WebSyncError(
                    "读取云存档列表失败：存档条目格式异常",
                    code=CODE_INVALID_RESPONSE,
                )
            items.append(dict(item))
        return items

    async def upload_save(
        self,
        game_id: str,
        platform: str,
        zip_path: str,
        device_name: str = "",
    ) -> Dict[str, Any]:
        """上传一个存档 zip（multipart，单文件 ≤64MB）。

        发请求前在本地校验 game_id/platform、文件存在、非空、大小上限；
        multipart 文件名会去掉目录并清洗成安全字符（服务端不持久化文件名）。
        device_name 取值优先级：参数 > 客户端 ``device_name`` > ``Steam Deck``。

        :return: 服务端响应 ``{ok, id, game_id, platform, device_name,
                 size, sha256, created_at}``
        :raises WebSyncError: ``CODE_TOO_LARGE``（本地/服务端 413）、
            ``CODE_EMPTY_FILE``、``CODE_FILE_NOT_FOUND``、``CODE_INVALID_GAME_ID``、
            ``CODE_INVALID_PLATFORM``、``CODE_NOT_LOGGED_IN`` 等
        """
        self._require_login()
        gid = _normalize_game_id(game_id)
        target_platform = _normalize_platform(platform)
        device = _clean_device_name(device_name) or self._device_name or DEFAULT_DEVICE_NAME

        raw_path = str(zip_path if zip_path is not None else "").strip()
        if not raw_path:
            raise WebSyncError("上传云存档失败：zip_path 不能为空", code=CODE_INVALID_ARGUMENT)
        local_path = os.path.abspath(os.path.expanduser(raw_path))
        if os.path.isdir(local_path):
            raise WebSyncError(
                f"上传云存档失败：zip_path 是目录（{local_path}）",
                code=CODE_INVALID_ARGUMENT,
            )
        if not os.path.isfile(local_path):
            raise WebSyncError(
                f"上传云存档失败：找不到本地文件（{local_path}）",
                code=CODE_FILE_NOT_FOUND,
            )
        try:
            size = os.path.getsize(local_path)
        except OSError as exc:
            raise WebSyncError(
                f"上传云存档失败：无法读取本地文件（{exc}）",
                code=CODE_FILE_NOT_FOUND,
            ) from exc
        if size <= 0:
            raise WebSyncError("上传云存档失败：文件为空", code=CODE_EMPTY_FILE)
        if size > MAX_SAVE_BYTES:
            limit_mb = MAX_SAVE_BYTES // (1024 * 1024)
            raise WebSyncError(
                f"上传云存档失败：存档文件 {size} 字节超过上限 "
                f"{MAX_SAVE_BYTES} 字节（{limit_mb}MB）",
                code=CODE_TOO_LARGE,
            )

        filename = _safe_upload_filename(local_path)
        params = {"game_id": gid, "platform": target_platform, "device_name": device}
        what = "上传云存档失败"
        try:
            handle = open(local_path, "rb")
        except OSError as exc:
            raise WebSyncError(
                f"{what}：无法读取本地文件（{exc}）",
                code=CODE_FILE_NOT_FOUND,
            ) from exc
        with handle:
            form = aiohttp.FormData()
            form.add_field(
                "file",
                handle,
                filename=filename,
                content_type="application/zip",
            )
            payload = await self._request_json(
                "POST",
                SAVE_VAULT_UPLOAD_PATH,
                params=params,
                data=form,
                what=what,
            )
        if not isinstance(payload, dict) or payload.get("ok") is not True or not payload.get("id"):
            raise WebSyncError(
                "上传云存档失败：服务端响应缺少存档信息",
                code=CODE_INVALID_RESPONSE,
            )
        return dict(payload)

    async def download_save(self, save_id: str, target_path: str) -> Dict[str, Any]:
        """下载云存档 zip 并分块写入 ``target_path``。

        先写同目录临时文件（``*.part``），成功后 ``os.replace`` 原子替换目标；
        网络中断/取消/写失败时清理临时文件，不会留下半截 zip。``target_path``
        的目录合法性（是否允许写、是否越界）由调用方保证。

        :return: ``{ok, save_id, path, size, sha256, content_type}``
                 （``sha256`` 为下载内容的实际哈希，可与列表里的 ``sha256`` 对拍）
        :raises WebSyncError: ``CODE_NOT_FOUND``、``CODE_TOO_LARGE`` 等 HTTP 错误、
            ``CODE_NETWORK_ERROR``、``CODE_WRITE_FAILED``、``CODE_INVALID_TARGET``
        """
        self._require_login()
        sid = _normalize_save_id(save_id)

        raw_target = str(target_path if target_path is not None else "").strip()
        if not raw_target:
            raise WebSyncError("下载云存档失败：target_path 不能为空", code=CODE_INVALID_ARGUMENT)
        if "\x00" in raw_target:
            raise WebSyncError("下载云存档失败：target_path 含非法字符", code=CODE_INVALID_ARGUMENT)
        target = os.path.abspath(os.path.expanduser(raw_target))
        if os.path.isdir(target):
            raise WebSyncError(
                f"下载云存档失败：target_path 是目录（{target}）",
                code=CODE_INVALID_TARGET,
            )
        parent = os.path.dirname(target) or os.getcwd()
        try:
            os.makedirs(parent, exist_ok=True)
        except OSError as exc:
            raise WebSyncError(
                f"下载云存档失败：无法创建目录（{exc}）",
                code=CODE_INVALID_TARGET,
            ) from exc

        url = self._url(SAVE_VAULT_DOWNLOAD_PATH.format(save_id=quote(sid, safe="")))
        headers = self._headers(auth=True, accept="application/zip")
        what = "下载云存档失败"
        digest = hashlib.sha256()
        size = 0
        content_type = ""
        temp_path = ""
        try:
            async with aiohttp.ClientSession(timeout=self._timeout_object(), connector=_tls_connector()) as session:
                async with session.request("GET", url, headers=headers) as response:
                    status = int(getattr(response, "status", 0) or 0)
                    if status < 200 or status >= 300:
                        payload = await self._read_error_payload(response)
                        raise self._http_error(status, payload, what)
                    content = getattr(response, "content", None)
                    if content is None or not hasattr(content, "iter_chunked"):
                        raise WebSyncError(
                            f"{what}：服务端响应缺少文件内容",
                            code=CODE_INVALID_RESPONSE,
                        )
                    response_headers = getattr(response, "headers", None) or {}
                    content_type = str(response_headers.get("Content-Type", "") or "")

                    try:
                        fd, temp_path = tempfile.mkstemp(
                            prefix=".freedeckcy-save-",
                            suffix=".part",
                            dir=parent,
                        )
                    except OSError as exc:
                        raise WebSyncError(
                            f"{what}：无法创建临时文件（{exc}）",
                            code=CODE_INVALID_TARGET,
                        ) from exc
                    try:
                        with os.fdopen(fd, "wb") as handle:
                            async for chunk in content.iter_chunked(DOWNLOAD_CHUNK_BYTES):
                                if not chunk:
                                    continue
                                try:
                                    handle.write(chunk)
                                except OSError as exc:
                                    raise WebSyncError(
                                        f"{what}：写入本地文件失败（{exc}）",
                                        code=CODE_WRITE_FAILED,
                                    ) from exc
                                digest.update(chunk)
                                size += len(chunk)
                            try:
                                handle.flush()
                                os.fsync(handle.fileno())
                            except OSError as exc:
                                raise WebSyncError(
                                    f"{what}：写入本地文件失败（{exc}）",
                                    code=CODE_WRITE_FAILED,
                                ) from exc
                        try:
                            os.replace(temp_path, target)
                        except OSError as exc:
                            raise WebSyncError(
                                f"{what}：写入本地文件失败（{exc}）",
                                code=CODE_WRITE_FAILED,
                            ) from exc
                        temp_path = ""
                    finally:
                        if temp_path:
                            try:
                                os.unlink(temp_path)
                            except OSError:
                                pass
        except asyncio.CancelledError:
            raise
        except WebSyncError:
            raise
        except asyncio.TimeoutError as exc:
            raise WebSyncError(
                f"{what}：请求超时（{self._timeout:g} 秒）",
                code=CODE_TIMEOUT,
            ) from exc
        except Exception as exc:
            detail = _clean_text(exc).strip()
            raise WebSyncError(
                f"{what}：网络请求失败（{detail}）" if detail else f"{what}：网络请求失败",
                code=CODE_NETWORK_ERROR,
            ) from exc

        return {
            "ok": True,
            "save_id": sid,
            "path": target,
            "size": size,
            "sha256": digest.hexdigest(),
            "content_type": content_type,
        }

    async def delete_save(self, save_id: str) -> Dict[str, Any]:
        """删除云存档（服务端同时删除 zip 与 meta）。

        :return: 服务端响应 ``{ok, id, deleted}``
        :raises WebSyncError: 不存在时 ``CODE_NOT_FOUND``（status=404）
        """
        self._require_login()
        sid = _normalize_save_id(save_id)
        payload = await self._request_json(
            "DELETE",
            SAVE_VAULT_ITEM_PATH.format(save_id=quote(sid, safe="")),
            what="删除云存档失败",
        )
        if not isinstance(payload, dict) or payload.get("ok") is not True:
            raise WebSyncError(
                "删除云存档失败：服务端响应格式异常",
                code=CODE_INVALID_RESPONSE,
            )
        return dict(payload)

    # -- 内部 HTTP 层 -----------------------------------------------------

    def _url(self, path: str) -> str:
        suffix = str(path or "")
        if not suffix.startswith("/"):
            suffix = "/" + suffix
        return f"{self._base_url}{suffix}"

    def _headers(self, *, auth: bool, accept: str = "application/json") -> Dict[str, str]:
        headers = {"Accept": accept}
        if auth:
            if not self._token:
                raise WebSyncError("尚未登录 Web 账号", code=CODE_NOT_LOGGED_IN)
            headers["Authorization"] = f"Bearer {self._token}"
        return headers

    def _timeout_object(self) -> Any:
        return aiohttp.ClientTimeout(total=self._timeout)

    @staticmethod
    def _http_error(
        status: int,
        payload: Any,
        what: str,
        unauthorized_code: str = CODE_UNAUTHORIZED,
    ) -> WebSyncError:
        code = _http_error_code(status, unauthorized_code)
        detail = _payload_message(payload)
        message = f"{what}：{detail}" if detail else f"{what}：HTTP {status}"
        return WebSyncError(message, status=status, code=code)

    async def _read_error_payload(self, response: Any) -> Any:
        """尽力读取错误响应体（JSON；非 JSON 返回 None）。"""
        try:
            return await response.json(content_type=None)
        except asyncio.CancelledError:
            raise
        except Exception:
            return None

    async def _read_json(self, response: Any, what: str) -> Any:
        try:
            return await response.json(content_type=None)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            raise WebSyncError(
                f"{what}：服务端返回了无法解析的 JSON",
                code=CODE_INVALID_RESPONSE,
            ) from exc

    async def _request_json(
        self,
        method: str,
        path: str,
        *,
        params: Any = None,
        json_body: Any = None,
        data: Any = None,
        auth: bool = True,
        what: str,
        unauthorized_code: str = CODE_UNAUTHORIZED,
    ) -> Any:
        """发一次请求并返回解析后的 JSON（错误统一抛 WebSyncError）。"""
        url = self._url(path)
        headers = self._headers(auth=auth)
        request_kwargs: Dict[str, Any] = {"headers": headers, "params": params}
        if json_body is not None:
            request_kwargs["json"] = json_body
        if data is not None:
            request_kwargs["data"] = data
        try:
            async with aiohttp.ClientSession(timeout=self._timeout_object(), connector=_tls_connector()) as session:
                async with session.request(method, url, **request_kwargs) as response:
                    status = int(getattr(response, "status", 0) or 0)
                    if status < 200 or status >= 300:
                        payload = await self._read_error_payload(response)
                        raise self._http_error(status, payload, what, unauthorized_code)
                    return await self._read_json(response, what)
        except asyncio.CancelledError:
            raise
        except WebSyncError:
            raise
        except asyncio.TimeoutError as exc:
            raise WebSyncError(
                f"{what}：请求超时（{self._timeout:g} 秒）",
                code=CODE_TIMEOUT,
            ) from exc
        except Exception as exc:
            detail = _clean_text(exc).strip()
            raise WebSyncError(
                f"{what}：网络请求失败（{detail}）" if detail else f"{what}：网络请求失败",
                code=CODE_NETWORK_ERROR,
            ) from exc


__all__ = [
    "WebSyncClient",
    "WebSyncError",
    "DEFAULT_BASE_URL",
    "DEFAULT_TIMEOUT",
    "DEFAULT_DEVICE_NAME",
    "DEFAULT_PLATFORM",
    "MAX_SAVE_BYTES",
    "DOWNLOAD_CHUNK_BYTES",
    "MAX_TOKEN_LENGTH",
    "GAME_ID_PATTERN",
    "SAVE_ID_PATTERN",
    "LOGIN_PATH",
    "ACCOUNT_ME_PATH",
    "SAVE_VAULT_LIST_PATH",
    "SAVE_VAULT_UPLOAD_PATH",
    "SAVE_VAULT_DOWNLOAD_PATH",
    "SAVE_VAULT_ITEM_PATH",
]
