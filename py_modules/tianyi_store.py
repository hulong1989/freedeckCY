# tianyi_store.py - 天翼下载状态存储
#
# 该模块只负责本地状态读写，不处理网络请求。

from __future__ import annotations

import hashlib
import json
import os
import re
import threading
import time
from dataclasses import asdict, dataclass, field
from typing import Any, Dict, List, Optional

COMMUNITY_NICKNAME_MAX = 40
_CONTROL_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")

# 目录条目指纹字段：只包含影响“可下载内容是否变化”的字段，避免封面等展示字段
# 变动导致误报更新。
CATALOG_SIGNATURE_FIELDS: tuple[str, ...] = (
    "game_id",
    "title",
    "down_url",
    "pwd",
    "platform",
    "size_bytes",
    "openpath",
    "server",
    "steam_appid",
)
_CATALOG_SIGNATURE_INT_FIELDS = frozenset({"size_bytes", "steam_appid"})


def catalog_entry_signature(entry: Any) -> str:
    """计算目录条目的确定性指纹（已安装游戏更新检测用）。

    - 只取 :data:`CATALOG_SIGNATURE_FIELDS`，按排序后的 JSON 做 sha256；
    - 支持 ``GameCatalogEntry`` 对象与 dict，缺字段/脏值按空串/0 容错；
    - 条目不存在（None）返回空串，表示“无法判断是否有更新”。
    """
    if entry is None:
        return ""
    payload: Dict[str, Any] = {}
    for name in CATALOG_SIGNATURE_FIELDS:
        if isinstance(entry, dict):
            value = entry.get(name)
        else:
            value = getattr(entry, name, None)
        if name in _CATALOG_SIGNATURE_INT_FIELDS:
            payload[name] = max(0, _to_int(value, 0))
        else:
            payload[name] = str(value or "").strip()
    try:
        encoded = json.dumps(payload, ensure_ascii=False, sort_keys=True)
    except Exception:
        return ""
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


def normalize_community_nickname(value: Any) -> str:
    """归一化社区昵称：去控制字符、合并空白，不截断。"""
    raw = _CONTROL_RE.sub("", str(value or ""))
    return " ".join(raw.replace("\r", " ").replace("\n", " ").split())


def clean_community_nickname(value: Any, limit: int = COMMUNITY_NICKNAME_MAX) -> str:
    """归一化并截断社区昵称；空串表示匿名。"""
    return normalize_community_nickname(value)[: max(0, int(limit))]


def _now_ts() -> int:
    """返回当前秒级时间戳。"""
    return int(time.time())


def _to_int(value: Any, default: int) -> int:
    """安全转换整数，失败时回退默认值。"""
    try:
        return int(value)
    except Exception:
        return default


def _to_bool(value: Any, default: bool = False) -> bool:
    """安全转换布尔值。"""
    if isinstance(value, bool):
        return value
    if value is None:
        return default
    text = str(value).strip().lower()
    if text in {"1", "true", "yes", "on"}:
        return True
    if text in {"0", "false", "no", "off"}:
        return False
    return default


def _chmod_private(path: str, mode: int = 0o600) -> None:
    """状态文件里有登录 cookie，尽量收紧为仅属主可读写（失败不阻断）。"""
    try:
        os.chmod(path, mode)
    except Exception:
        pass


@dataclass
class TianyiLoginState:
    """天翼登录态。"""

    cookie: str = ""
    user_account: str = ""
    updated_at: int = 0


@dataclass
class BaiduLoginState:
    """百度网盘网页扫码登录（BDUSS/Cookie）。"""

    cookie: str = ""
    user_account: str = ""
    updated_at: int = 0

    @property
    def logged_in(self) -> bool:
        return has_baidu_bduss_cookie(self.cookie)


def has_baidu_bduss_cookie(cookie: str) -> bool:
    """按 cookie 名判断是否存在非空 BDUSS（兼容 BDUSS_BFESS）。

    - ``BDUSS=xxx`` / ``BDUSS_BFESS=xxx`` → True；
    - ``XBDUSS=xxx``（名字不以 BDUSS 开头）/ ``BDUSS=``（空值）→ False；
    - 不区分大小写地直接在整串里找 ``"BDUSS="`` 会误命中 ``XBDUSS=``，也可能被
      子串 ``bduss=`` 骗过；这里按 Cookie 名取值，与 baidu_client._has_bduss 一致。
    """
    text = re.sub(r"^\s*cookie\s*:\s*", "", str(cookie or "").strip(), flags=re.IGNORECASE)
    for part in text.split(";"):
        if "=" not in part:
            continue
        name, value = part.split("=", 1)
        if name.strip().startswith("BDUSS") and value.strip():
            return True
    return False


@dataclass
class BaiduOpenApiLoginState:
    """百度网盘官方 OpenAPI 授权状态。"""

    app_key: str = ""
    secret_key: str = ""
    access_token: str = ""
    refresh_token: str = ""
    expires_at: int = 0
    user_account: str = ""
    updated_at: int = 0

    @property
    def configured(self) -> bool:
        return bool(self.app_key.strip() and self.secret_key.strip())

    @property
    def logged_in(self) -> bool:
        return bool(self.access_token.strip() and self.refresh_token.strip())


# 夸克网页登录 Cookie 关键字段：__pus / __puus（可能被服务端轮换）。
_QUARK_LOGIN_COOKIE_RE = re.compile(r"(?i)__pu{1,2}s\s*=")


@dataclass
class QuarkLoginState:
    """夸克网盘网页登录（Cookie）。"""

    cookie: str = ""
    user_account: str = ""
    updated_at: int = 0

    @property
    def logged_in(self) -> bool:
        return bool(_QUARK_LOGIN_COOKIE_RE.search(str(self.cookie or "")))


@dataclass
class XunleiLoginState:
    """迅雷网盘登录凭据（Authorization + Cookie + 扫码得到的 refresh_token，均可选）。

    迅雷公开分享不登录即可解析；Authorization/Cookie 只在 401/403 或需要登录的
    普通分享时使用，因此 logged_in 只表示“已配置凭据”。
    refresh_token 来自原生扫码登录（OAuth device code），用于后续刷新 access_token。
    """

    authorization: str = ""
    cookie: str = ""
    refresh_token: str = ""
    # 最近一次刷新得到的 access_token 过期时间（Unix 秒；0=未知）。仅作刷新/排障元数据，
    # 不参与 logged_in 判定。
    expires_at: int = 0
    user_account: str = ""
    updated_at: int = 0

    @property
    def logged_in(self) -> bool:
        return bool(str(self.authorization or "").strip() or str(self.cookie or "").strip())


@dataclass
class TianyiSettings:
    """下载相关设置。"""

    download_dir: str = ""
    install_dir: str = ""
    split_count: int = 16
    page_size: int = 30
    auto_delete_package: bool = False
    auto_install: bool = True
    # 安装成功且写入 Steam 快捷方式后，自动重启 Steam 使条目立即出现（默认关闭，避免打断游戏）
    auto_restart_steam: bool = False
    # Proton 兼容工具：auto=按环境自动判断（DroidDeck 用 ARM 工具），none=不写映射
    proton_tool: str = "auto"
    # 定期在后台检查已安装游戏是否有目录更新（默认开启）
    auto_check_updates: bool = True
    # 游戏退出后自动上传云存档
    cloud_save_auto_upload: bool = True
    # 云存档上传时是否包含模拟器存档（GBA/PSP/NDS/PS1/FC/MD/3DS/PS2/PS3/Switch）
    cloud_save_include_emulators: bool = True
    # 自定义目录服务器 CSV 地址（留空使用默认 GitHub raw）
    catalog_url: str = ""
    # 全局下载限速（字节/秒，0=不限）
    download_speed_limit: int = 0
    # 共享社区昵称（空=匿名玩家；长度上限 40）
    community_nickname: str = ""

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "TianyiSettings":
        """从 state.json 的 settings 字典构造，缺省/脏值按默认值容错。"""
        raw = data if isinstance(data, dict) else {}
        return cls(
            download_dir=str(raw.get("download_dir", "") or ""),
            install_dir=str(raw.get("install_dir", "") or ""),
            split_count=max(1, min(64, _to_int(raw.get("split_count", 16), 16))),
            page_size=max(10, min(100, _to_int(raw.get("page_size", 30), 30))),
            auto_delete_package=_to_bool(raw.get("auto_delete_package", False), False),
            auto_install=_to_bool(raw.get("auto_install", True), True),
            auto_restart_steam=_to_bool(raw.get("auto_restart_steam", False), False),
            proton_tool=str(raw.get("proton_tool", "auto") or "auto").strip() or "auto",
            auto_check_updates=_to_bool(raw.get("auto_check_updates", True), True),
            cloud_save_auto_upload=_to_bool(raw.get("cloud_save_auto_upload", True), True),
            cloud_save_include_emulators=_to_bool(raw.get("cloud_save_include_emulators", True), True),
            catalog_url=str(raw.get("catalog_url", "") or "").strip(),
            download_speed_limit=max(0, _to_int(raw.get("download_speed_limit", 0), 0)),
            community_nickname=clean_community_nickname(raw.get("community_nickname", "")),
        )


@dataclass
class TianyiTaskRecord:
    """下载任务记录。"""

    task_id: str
    gid: str
    game_id: str
    game_title: str
    share_code: str
    share_id: str
    file_id: str
    file_name: str
    download_dir: str
    local_path: str
    status: str
    progress: float
    speed: int
    openpath: str = ""
    executable_name: str = ""
    install_status: str = "pending"
    install_message: str = ""
    installed_path: str = ""
    post_processed: bool = False
    error_reason: str = ""
    # 文件预期大小（来自资源清单/分享解析），用于下载完整性校验与会话恢复
    file_size: int = 0
    # 同一安装计划的多个文件共用 group_id：必须全部下载完成后才一起安装
    group_id: str = ""
    group_total: int = 0
    # 目录平台（PC / gba / ...），安装完成后据此选择模拟器注册方式
    platform: str = "pc"
    # 下载来源：tianyi / baidu / baidu_openapi / quark / xunlei
    provider: str = "tianyi"
    share_url: str = ""
    share_ctx: Dict[str, Any] = field(default_factory=dict)
    created_at: int = field(default_factory=_now_ts)
    updated_at: int = field(default_factory=_now_ts)

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "TianyiTaskRecord":
        """从字典恢复任务对象。"""
        return cls(
            task_id=str(data.get("task_id", "")),
            gid=str(data.get("gid", "")),
            game_id=str(data.get("game_id", "")),
            game_title=str(data.get("game_title", "")),
            share_code=str(data.get("share_code", "")),
            share_id=str(data.get("share_id", "")),
            file_id=str(data.get("file_id", "")),
            file_name=str(data.get("file_name", "")),
            download_dir=str(data.get("download_dir", "")),
            local_path=str(data.get("local_path", "")),
            status=str(data.get("status", "waiting") or "waiting"),
            progress=float(data.get("progress", 0.0) or 0.0),
            speed=_to_int(data.get("speed", 0), 0),
            openpath=str(data.get("openpath", "") or ""),
            executable_name=str(data.get("executable_name", "") or ""),
            install_status=str(data.get("install_status", "pending") or "pending"),
            install_message=str(data.get("install_message", "") or ""),
            installed_path=str(data.get("installed_path", "") or ""),
            post_processed=_to_bool(data.get("post_processed", False), False),
            error_reason=str(data.get("error_reason", "") or ""),
            file_size=max(0, _to_int(data.get("file_size", 0), 0)),
            group_id=str(data.get("group_id", "") or ""),
            group_total=max(0, _to_int(data.get("group_total", 0), 0)),
            platform=str(data.get("platform", "pc") or "pc"),
            provider=str(data.get("provider", "tianyi") or "tianyi"),
            share_url=str(data.get("share_url", "") or ""),
            share_ctx=dict(data.get("share_ctx", {}) or {}) if isinstance(data.get("share_ctx"), dict) else {},
            created_at=_to_int(data.get("created_at", _now_ts()), _now_ts()),
            updated_at=_to_int(data.get("updated_at", _now_ts()), _now_ts()),
        )


@dataclass
class TianyiInstalledGame:
    """已安装游戏记录。"""

    game_id: str
    game_title: str
    install_path: str
    source_path: str
    status: str = "installed"
    size_bytes: int = 0
    steam_app_id: int = 0
    playtime_seconds: int = 0
    playtime_sessions: int = 0
    playtime_last_played_at: int = 0
    playtime_active_started_at: int = 0
    playtime_active_app_id: int = 0
    # 平台与模拟器信息（PC 为空/默认）
    platform: str = "pc"
    emulator: str = ""
    rom_path: str = ""
    launcher_path: str = ""
    # 安装时对应目录条目的指纹（更新检测基线）；旧版 state.json 缺省为空串
    catalog_signature: str = ""
    created_at: int = field(default_factory=_now_ts)
    updated_at: int = field(default_factory=_now_ts)

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "TianyiInstalledGame":
        """从字典恢复已安装游戏对象。"""
        return cls(
            game_id=str(data.get("game_id", "")),
            game_title=str(data.get("game_title", "")),
            install_path=str(data.get("install_path", "")),
            source_path=str(data.get("source_path", "")),
            status=str(data.get("status", "installed") or "installed"),
            size_bytes=max(0, _to_int(data.get("size_bytes", 0), 0)),
            steam_app_id=max(0, _to_int(data.get("steam_app_id", 0), 0)),
            playtime_seconds=max(0, _to_int(data.get("playtime_seconds", 0), 0)),
            playtime_sessions=max(0, _to_int(data.get("playtime_sessions", 0), 0)),
            playtime_last_played_at=max(0, _to_int(data.get("playtime_last_played_at", 0), 0)),
            playtime_active_started_at=max(0, _to_int(data.get("playtime_active_started_at", 0), 0)),
            playtime_active_app_id=max(0, _to_int(data.get("playtime_active_app_id", 0), 0)),
            platform=str(data.get("platform", "pc") or "pc").strip().lower() or "pc",
            emulator=str(data.get("emulator", "") or "").strip(),
            rom_path=str(data.get("rom_path", "") or "").strip(),
            launcher_path=str(data.get("launcher_path", "") or "").strip(),
            catalog_signature=str(data.get("catalog_signature", "") or "").strip(),
            created_at=_to_int(data.get("created_at", _now_ts()), _now_ts()),
            updated_at=_to_int(data.get("updated_at", _now_ts()), _now_ts()),
        )


class TianyiStateStore:
    """天翼模块状态存储器。"""

    def __init__(self, state_file: str):
        self._state_file = state_file
        self._lock = threading.RLock()
        self.login = TianyiLoginState()
        self.baidu_login = BaiduLoginState()
        self.baidu_openapi = BaiduOpenApiLoginState()
        self.quark_login = QuarkLoginState()
        self.xunlei_login = XunleiLoginState()
        self.settings = TianyiSettings()
        self.tasks: List[TianyiTaskRecord] = []
        self.installed_games: List[TianyiInstalledGame] = []
        self.cloud_save_last_result: Dict[str, Any] = {}
        self.cloud_save_restore_last_result: Dict[str, Any] = {}
        # 每个游戏上次成功上传时的存档指纹，用于自动同步时跳过未变化的游戏
        self.cloud_save_fingerprints: Dict[str, str] = {}

    @property
    def state_file(self) -> str:
        """返回状态文件路径。"""
        return self._state_file

    def load(self) -> None:
        """从磁盘加载状态。"""
        with self._lock:
            if not os.path.exists(self._state_file):
                return
            try:
                with open(self._state_file, "r", encoding="utf-8") as f:
                    raw = json.load(f)
            except Exception as exc:
                # 坏状态不阻断插件启动：备份为 0600 后重新开始。
                backup = f"{self._state_file}.corrupt-{_now_ts()}"
                try:
                    os.replace(self._state_file, backup)
                    _chmod_private(backup)
                except Exception:
                    pass
                print(f"[FreedeckCY] state.json 损坏，已备份到 {backup}: {exc}", flush=True)
                return
            if not isinstance(raw, dict):
                return

            login_raw = raw.get("login") if isinstance(raw, dict) else {}
            baidu_raw = raw.get("baidu_openapi") if isinstance(raw, dict) else {}
            baidu_web_raw = raw.get("baidu_login") if isinstance(raw, dict) else {}
            quark_raw = raw.get("quark_login") if isinstance(raw, dict) else {}
            xunlei_raw = raw.get("xunlei_login") if isinstance(raw, dict) else {}
            settings_raw = raw.get("settings") if isinstance(raw, dict) else {}
            tasks_raw = raw.get("tasks") if isinstance(raw, dict) else []
            installed_raw = raw.get("installed_games") if isinstance(raw, dict) else []
            cloud_save_raw = raw.get("cloud_save_last_result") if isinstance(raw, dict) else {}
            cloud_restore_raw = raw.get("cloud_save_restore_last_result") if isinstance(raw, dict) else {}
            fingerprints_raw = raw.get("cloud_save_fingerprints") if isinstance(raw, dict) else {}

            if isinstance(login_raw, dict):
                self.login = TianyiLoginState(
                    cookie=str(login_raw.get("cookie", "")),
                    user_account=str(login_raw.get("user_account", "")),
                    updated_at=_to_int(login_raw.get("updated_at", 0), 0),
                )

            if isinstance(baidu_web_raw, dict):
                self.baidu_login = BaiduLoginState(
                    cookie=str(baidu_web_raw.get("cookie", "") or ""),
                    user_account=str(baidu_web_raw.get("user_account", "") or ""),
                    updated_at=_to_int(baidu_web_raw.get("updated_at", 0), 0),
                )

            if isinstance(baidu_raw, dict):
                self.baidu_openapi = BaiduOpenApiLoginState(
                    app_key=str(baidu_raw.get("app_key", "") or ""),
                    secret_key=str(baidu_raw.get("secret_key", "") or ""),
                    access_token=str(baidu_raw.get("access_token", "") or ""),
                    refresh_token=str(baidu_raw.get("refresh_token", "") or ""),
                    expires_at=_to_int(baidu_raw.get("expires_at", 0), 0),
                    user_account=str(baidu_raw.get("user_account", "") or ""),
                    updated_at=_to_int(baidu_raw.get("updated_at", 0), 0),
                )

            if isinstance(quark_raw, dict):
                self.quark_login = QuarkLoginState(
                    cookie=str(quark_raw.get("cookie", "") or ""),
                    user_account=str(quark_raw.get("user_account", "") or ""),
                    updated_at=_to_int(quark_raw.get("updated_at", 0), 0),
                )

            if isinstance(xunlei_raw, dict):
                self.xunlei_login = XunleiLoginState(
                    authorization=str(xunlei_raw.get("authorization", "") or ""),
                    cookie=str(xunlei_raw.get("cookie", "") or ""),
                    refresh_token=str(xunlei_raw.get("refresh_token", "") or ""),
                    expires_at=_to_int(xunlei_raw.get("expires_at", 0), 0),
                    user_account=str(xunlei_raw.get("user_account", "") or ""),
                    updated_at=_to_int(xunlei_raw.get("updated_at", 0), 0),
                )

            if isinstance(fingerprints_raw, dict):
                self.cloud_save_fingerprints = {
                    str(key): str(value)
                    for key, value in fingerprints_raw.items()
                    if str(key or "").strip() and str(value or "").strip()
                }

            if isinstance(settings_raw, dict):
                self.settings = TianyiSettings.from_dict(settings_raw)

            next_tasks: List[TianyiTaskRecord] = []
            if isinstance(tasks_raw, list):
                for item in tasks_raw:
                    if not isinstance(item, dict):
                        continue
                    try:
                        record = TianyiTaskRecord.from_dict(item)
                    except Exception:
                        continue
                    if not record.task_id or not record.file_name:
                        continue
                    next_tasks.append(record)
            self.tasks = next_tasks

            next_installed: List[TianyiInstalledGame] = []
            if isinstance(installed_raw, list):
                for item in installed_raw:
                    if not isinstance(item, dict):
                        continue
                    try:
                        record = TianyiInstalledGame.from_dict(item)
                    except Exception:
                        continue
                    if not record.game_title or not record.install_path:
                        continue
                    next_installed.append(record)
            self.installed_games = next_installed

            if isinstance(cloud_save_raw, dict):
                self.cloud_save_last_result = dict(cloud_save_raw)
            else:
                self.cloud_save_last_result = {}

            if isinstance(cloud_restore_raw, dict):
                self.cloud_save_restore_last_result = dict(cloud_restore_raw)
            else:
                self.cloud_save_restore_last_result = {}

    def save(self) -> None:
        """将状态写入磁盘。"""
        with self._lock:
            state_dir = os.path.dirname(self._state_file)
            os.makedirs(state_dir, exist_ok=True)
            _chmod_private(state_dir, 0o700)
            payload = {
                "login": asdict(self.login),
                "baidu_login": asdict(self.baidu_login),
                "baidu_openapi": asdict(self.baidu_openapi),
                "quark_login": asdict(self.quark_login),
                "xunlei_login": asdict(self.xunlei_login),
                "settings": asdict(self.settings),
                "tasks": [asdict(t) for t in self.tasks],
                "installed_games": [asdict(g) for g in self.installed_games],
                "cloud_save_last_result": dict(self.cloud_save_last_result or {}),
                "cloud_save_restore_last_result": dict(self.cloud_save_restore_last_result or {}),
                "cloud_save_fingerprints": dict(self.cloud_save_fingerprints or {}),
            }
            tmp_path = f"{self._state_file}.tmp"
            replace_error: Optional[BaseException] = None

            try:
                # 用 0600 创建临时文件，避免先按 umask 落盘再 chmod 的窗口。
                fd = os.open(tmp_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
                with os.fdopen(fd, "w", encoding="utf-8") as f:
                    json.dump(payload, f, ensure_ascii=False, indent=2)
                    f.flush()
                    os.fsync(f.fileno())
                _chmod_private(tmp_path)
            except Exception as exc:
                try:
                    os.remove(tmp_path)
                except Exception:
                    pass
                # 不回退为直写目标文件：避免中途崩溃留下截断的 state.json。
                raise RuntimeError(f"写入状态文件失败: {exc}") from exc

            for attempt in range(2):
                try:
                    os.replace(tmp_path, self._state_file)
                    replace_error = None
                    break
                except Exception as exc:
                    replace_error = exc
                    # 某些环境会瞬时返回 "User canceled"，短暂重试一次。
                    if attempt == 0:
                        time.sleep(0.05)
                        continue

            if replace_error is None:
                _chmod_private(self._state_file)
                return

            # rename 仍失败时回退为直接覆盖写入，避免调用链整体失败。
            with open(self._state_file, "w", encoding="utf-8") as f:
                json.dump(payload, f, ensure_ascii=False, indent=2)
            _chmod_private(self._state_file)
            try:
                if os.path.exists(tmp_path):
                    os.remove(tmp_path)
            except Exception:
                pass

    def set_login(self, cookie: str, user_account: str) -> None:
        """更新登录态。"""
        with self._lock:
            self.login = TianyiLoginState(
                cookie=cookie.strip(),
                user_account=user_account.strip(),
                updated_at=_now_ts(),
            )
            self.save()

    def clear_login(self) -> None:
        """清除登录态。"""
        with self._lock:
            self.login = TianyiLoginState()
            self.save()

    def set_settings(
        self,
        download_dir: Optional[str] = None,
        install_dir: Optional[str] = None,
        split_count: Optional[int] = None,
        page_size: Optional[int] = None,
        auto_delete_package: Optional[bool] = None,
        auto_install: Optional[bool] = None,
        auto_restart_steam: Optional[bool] = None,
        proton_tool: Optional[str] = None,
        auto_check_updates: Optional[bool] = None,
        cloud_save_auto_upload: Optional[bool] = None,
        cloud_save_include_emulators: Optional[bool] = None,
        catalog_url: Optional[str] = None,
        download_speed_limit: Optional[int] = None,
        community_nickname: Optional[str] = None,
    ) -> None:
        """更新设置。"""
        with self._lock:
            if download_dir is not None:
                self.settings.download_dir = str(download_dir).strip()
            if install_dir is not None:
                self.settings.install_dir = str(install_dir).strip()
            if split_count is not None:
                self.settings.split_count = max(1, min(64, int(split_count)))
            if page_size is not None:
                self.settings.page_size = max(10, min(100, int(page_size)))
            if auto_delete_package is not None:
                self.settings.auto_delete_package = bool(auto_delete_package)
            if auto_install is not None:
                self.settings.auto_install = bool(auto_install)
            if auto_restart_steam is not None:
                self.settings.auto_restart_steam = bool(auto_restart_steam)
            if proton_tool is not None:
                self.settings.proton_tool = str(proton_tool).strip() or "auto"
            if auto_check_updates is not None:
                self.settings.auto_check_updates = bool(auto_check_updates)
            if cloud_save_auto_upload is not None:
                self.settings.cloud_save_auto_upload = bool(cloud_save_auto_upload)
            if cloud_save_include_emulators is not None:
                self.settings.cloud_save_include_emulators = bool(cloud_save_include_emulators)
            if catalog_url is not None:
                self.settings.catalog_url = str(catalog_url).strip()
            if download_speed_limit is not None:
                self.settings.download_speed_limit = max(0, int(download_speed_limit))
            if community_nickname is not None:
                self.settings.community_nickname = clean_community_nickname(community_nickname)
            self.save()

    def upsert_tasks(self, records: List[TianyiTaskRecord]) -> None:
        """批量新增任务。"""
        with self._lock:
            self.tasks.extend(records)
            self.save()

    def replace_tasks(self, records: List[TianyiTaskRecord]) -> None:
        """整体替换任务列表。"""
        with self._lock:
            self.tasks = list(records)
            self.save()

    def upsert_installed_game(self, record: TianyiInstalledGame) -> None:
        """新增或更新已安装游戏。"""
        with self._lock:
            now = _now_ts()
            target_game_id = str(record.game_id or "").strip()
            target_path = str(record.install_path or "").strip()
            for idx, current in enumerate(self.installed_games):
                same_game = target_game_id and current.game_id == target_game_id
                same_path = target_path and current.install_path == target_path
                if not same_game and not same_path:
                    continue
                next_record = TianyiInstalledGame(
                    game_id=target_game_id or current.game_id,
                    game_title=str(record.game_title or current.game_title),
                    install_path=target_path or current.install_path,
                    source_path=str(record.source_path or current.source_path),
                    status=str(record.status or current.status),
                    size_bytes=max(0, int(record.size_bytes or current.size_bytes or 0)),
                    steam_app_id=max(0, int(record.steam_app_id or current.steam_app_id or 0)),
                    playtime_seconds=max(0, int(record.playtime_seconds or current.playtime_seconds or 0)),
                    playtime_sessions=max(0, int(record.playtime_sessions or current.playtime_sessions or 0)),
                    playtime_last_played_at=max(
                        0,
                        int(record.playtime_last_played_at or current.playtime_last_played_at or 0),
                    ),
                    playtime_active_started_at=max(
                        0,
                        int(record.playtime_active_started_at or current.playtime_active_started_at or 0),
                    ),
                    playtime_active_app_id=max(
                        0,
                        int(record.playtime_active_app_id or current.playtime_active_app_id or 0),
                    ),
                    platform=str(record.platform or current.platform or "pc"),
                    emulator=str(record.emulator or current.emulator or ""),
                    rom_path=str(record.rom_path or current.rom_path or ""),
                    launcher_path=str(record.launcher_path or current.launcher_path or ""),
                    catalog_signature=str(record.catalog_signature or current.catalog_signature or ""),
                    created_at=current.created_at or now,
                    updated_at=now,
                )
                self.installed_games[idx] = next_record
                self.save()
                return

            new_record = TianyiInstalledGame(
                game_id=target_game_id,
                game_title=str(record.game_title or "未命名游戏"),
                install_path=target_path,
                source_path=str(record.source_path or ""),
                status=str(record.status or "installed"),
                size_bytes=max(0, int(record.size_bytes or 0)),
                steam_app_id=max(0, int(record.steam_app_id or 0)),
                playtime_seconds=max(0, int(record.playtime_seconds or 0)),
                playtime_sessions=max(0, int(record.playtime_sessions or 0)),
                playtime_last_played_at=max(0, int(record.playtime_last_played_at or 0)),
                playtime_active_started_at=max(0, int(record.playtime_active_started_at or 0)),
                playtime_active_app_id=max(0, int(record.playtime_active_app_id or 0)),
                platform=str(record.platform or "pc"),
                emulator=str(record.emulator or ""),
                rom_path=str(record.rom_path or ""),
                launcher_path=str(record.launcher_path or ""),
                catalog_signature=str(record.catalog_signature or ""),
                created_at=now,
                updated_at=now,
            )
            self.installed_games.append(new_record)
            self.save()

    def remove_installed_game(
        self,
        *,
        game_id: str = "",
        install_path: str = "",
    ) -> Optional[TianyiInstalledGame]:
        """移除已安装游戏记录并返回被移除项。"""
        target_game_id = str(game_id or "").strip()
        target_install_path = str(install_path or "").strip()
        if not target_game_id and not target_install_path:
            return None

        with self._lock:
            for idx, current in enumerate(self.installed_games):
                same_game = bool(target_game_id and current.game_id == target_game_id)
                same_path = bool(target_install_path and current.install_path == target_install_path)
                if not same_game and not same_path:
                    continue
                removed = self.installed_games.pop(idx)
                self.save()
                return removed
        return None

    def set_cloud_save_last_result(self, result: Optional[Dict[str, Any]]) -> None:
        """更新最近一次云存档上传结果。"""
        with self._lock:
            self.cloud_save_last_result = dict(result or {})
            self.save()

    def set_cloud_save_restore_last_result(self, result: Optional[Dict[str, Any]]) -> None:
        """更新最近一次云存档恢复结果。"""
        with self._lock:
            self.cloud_save_restore_last_result = dict(result or {})
            self.save()
