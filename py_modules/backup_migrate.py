"""备份与迁移助手（纯后端，不依赖 Decky 运行时）。

把插件在本机的状态导出成一个自包含的 zip「状态包」，并支持在另一台设备
（或同机新路径）上安全恢复。核心目标：

- **可迁移**：设置、收藏/最近/隐藏、任务记录、云存档索引、启动配置、封面缓存
  元数据等本机状态都能带过去；
- **不含凭据**：登录 Cookie、百度 OpenAPI token/secret、账号密码等一律不导出，
  导出前对 JSON 结构做递归脱敏，并在计划/清单里给出脱敏提示；
- **路径可重映射**：状态里保存的绝对路径（下载/安装目录、已安装记录等）在恢复时
  可按 ``path_map`` 映射到新设备的新路径；
- **安全**：只读源文件、不跟随符号链接、拒绝 zip 路径穿越/绝对路径/符号链接条目、
  条目数与体积上限、失败时最小化回滚。

数据布局（与 ``config.DECKY_SEND_DIR`` 下实际文件对应）::

    <state_dir>/
      library_prefs.json          # 收藏/最近/隐藏（原样复制）
      game_profiles.json          # 启动配置（原样复制）
      tianyi/state.json           # 设置/任务/云存档索引（脱敏后导出）
      tianyi/cover_cache.json     # 封面缓存元数据（include_covers=True 时才导出）
      tianyi/catalog.csv          # 目录缓存（可重新下载，不导出，恢复后重建）
      community.json              # 含本机匿名设备 ID，不导出（恢复后重建）

zip 内部布局::

    manifest.json                 # 清单/版本/生成时间/来源设备/校验信息
    state/<相对路径>              # 实际状态文件

所有公开函数都通过 ``BackupError``（``ValueError`` 子类）报告可读错误，并带
``code`` 便于调用方分支处理。本模块只做本地文件/zip 操作，不联网、不执行包内内容。

典型用法::

    plan = build_export_plan(state_dir, include_cloud_index=True, include_covers=False)
    create_bundle(state_dir, "/tmp/freedeckcy-backup.zip", plan)

    info = inspect_bundle("/tmp/freedeckcy-backup.zip")
    restore_plan = build_restore_plan(
        info, new_state_dir,
        path_map={"/home/deck/Games": "/run/media/deck/SD/Games"},
        overwrite=False,
    )
    restore_bundle(info, new_state_dir, restore_plan, dry_run=True)
    restore_bundle(info, new_state_dir, restore_plan)
"""

from __future__ import annotations

import hashlib
import json
import os
import platform
import re
import stat
import tempfile
import time
import zipfile
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

__all__ = [
    "BackupError",
    "BUNDLE_FORMAT",
    "MANIFEST_NAME",
    "MANIFEST_VERSION",
    "SUPPORTED_MANIFEST_VERSIONS",
    "build_export_plan",
    "create_bundle",
    "inspect_bundle",
    "build_restore_plan",
    "restore_bundle",
]

# ---------------------------------------------------------------------------
# 公开常量
# ---------------------------------------------------------------------------

BUNDLE_FORMAT = "freedeckcy-backup"
MANIFEST_NAME = "manifest.json"
MANIFEST_VERSION = 1
SUPPORTED_MANIFEST_VERSIONS = (1,)
PAYLOAD_PREFIX = "state"
APP_NAME = "freedeckCY"

# 上限：防止误把整个状态目录/超大二进制打进包，也防止恶意 zip 撑爆内存。
MAX_ENTRIES = 500
MAX_ENTRY_BYTES = 8 * 1024 * 1024
MAX_TOTAL_BYTES = 32 * 1024 * 1024
MAX_MANIFEST_BYTES = 1024 * 1024
MAX_BUNDLE_BYTES = 256 * 1024 * 1024
MAX_SCAN_ENTRIES = 5000
MAX_SCAN_DEPTH = 4
MAX_PATH_LENGTH = 512

MAX_TASKS = 2000
MAX_INSTALLED_GAMES = 2000
MAX_PATH_HINTS = 200
MAX_REDACTIONS = 200
MAX_WARNINGS = 50
MAX_EXCLUDED_IN_MANIFEST = 100
MAX_ROLLBACK_BYTES = 64 * 1024 * 1024

_STATE_REL = "tianyi/state.json"
_COVER_CACHE_REL = "tianyi/cover_cache.json"
_COMMUNITY_REL = "community.json"

# 已知文件 -> (类别, 处理方式)。copy 原样复制；sanitize 递归脱敏后导出。
_KNOWN_FILES: Tuple[Tuple[str, str, str], ...] = (
    ("library_prefs.json", "library", "copy"),
    ("game_profiles.json", "profiles", "copy"),
    (_STATE_REL, "settings", "sanitize"),
)
_KNOWN_COPY_RELS = frozenset({"library_prefs.json", "game_profiles.json"})
_KNOWN_CATEGORIES: Dict[str, str] = {
    "library_prefs.json": "library",
    "game_profiles.json": "profiles",
    _COVER_CACHE_REL: "covers",
    _STATE_REL: "settings",
}

# 可重新生成/可重新下载、但默认不导出的文件。
_ALWAYS_REBUILD: Dict[str, str] = {
    "tianyi/catalog.csv": "目录缓存可重新下载",
    "tianyi/catalog.csv.meta.json": "目录更新元数据可重新生成",
    "catalog-remote-cache.json": "远程目录 JSON 缓存可重新获取",
}

# 这些目录属于大体积可重建内容（模拟器本体/BIOS/云存档备份等），整个跳过。
_EXCLUDED_DIR_NAMES = frozenset(
    {"backups", "emulators", "bios", ".git", "node_modules", "__pycache__", "dist", "logs"}
)

# 登录态整段丢弃（即使未来 state.json 增加了新的凭据字段也先按整段处理）。
_LOGIN_SECTIONS = ("login", "baidu_login", "baidu_openapi", "quark_login", "xunlei_login")

_TEXT_EXTENSIONS = frozenset(
    {".json", ".txt", ".ini", ".toml", ".yaml", ".yml", ".csv", ".conf", ".cfg", ".md"}
)
_SENSITIVE_EXTENSIONS = frozenset(
    {".pem", ".key", ".p12", ".pfx", ".kdbx", ".env", ".log", ".crt", ".csr", ".jks"}
)
# 文件名（按非字母数字切词后）命中这些词就视为敏感文件，直接不导出。
_SENSITIVE_NAME_TOKENS = frozenset(
    {
        "env",
        "token",
        "tokens",
        "secret",
        "secrets",
        "password",
        "passwords",
        "passwd",
        "pwd",
        "credential",
        "credentials",
        "cookie",
        "cookies",
        "auth",
        "authorization",
        "session",
        "account",
        "accounts",
        "login",
        "logins",
        "apikey",
        "accesskey",
        "secretkey",
        "privatekey",
        "bduss",
        "stoken",
        "ptoken",
        "sign",
        "signature",
    }
)

# 敏感 JSON 字段：紧凑小写形式（去掉下划线/连字符后）命中即丢弃。
_SENSITIVE_DATA_KEYS = frozenset(
    {
        "cookie",
        "cookies",
        "authorization",
        "token",
        "accesstoken",
        "refreshtoken",
        "clientsecret",
        "secret",
        "secretkey",
        "appkey",
        "password",
        "passwd",
        "pwd",
        "randsk",
        "sekey",
        "bdstoken",
        "bduss",
        "stoken",
        "ptoken",
        "sessionkey",
        "sessionid",
        "uid",
        "uk",
        "useraccount",
        "username",
        "account",
        "apikey",
        "accesskey",
        "privatekey",
        "sign",
        "signature",
        "dlink",
        "accesscode",
        "credential",
        "credentials",
        "auth",
        "session",
        "sessdata",
    }
)
# 复合字段（如 ``some_token``）按切词再兜底一次。
_SENSITIVE_DATA_TOKENS = frozenset(
    {
        "token",
        "secret",
        "password",
        "passwd",
        "pwd",
        "cookie",
        "cookies",
        "authorization",
        "credential",
        "credentials",
        "apikey",
        "accesskey",
        "secretkey",
        "privatekey",
        "session",
        "sessionkey",
        "bduss",
        "stoken",
        "ptoken",
        "bdstoken",
        "randsk",
        "sekey",
        "sign",
        "dlink",
        "account",
        "login",
    }
)

# 字符串值里出现这些凭据形态时整值丢弃（防止脱敏漏掉的字段把 Cookie/令牌带出去）。
_SECRET_VALUE_RE = re.compile(
    r"(?i)(?:"
    r"\b(?:bduss|stoken|ptoken|bdclnd|randsk|sekey|sessionkey|sessionid)\b\s*[=:]"
    r"|\b(?:access_token|refresh_token|client_secret|authorization)\b\s*[=:]"
    r"|\b(?:cookie|password|passwd|secret|pwd)\b\s*[=:]"
    r")"
)
_DRIVE_RE = re.compile(r"^[A-Za-z]:[\\/]")
_HEX64_RE = re.compile(r"^[0-9a-f]{64}$")
_WORD_RE = re.compile(r"[a-z0-9]+")


class BackupError(ValueError):
    """备份/恢复失败（``ValueError`` 子类，便于调用方统一兜底）。

    ``code`` 是稳定的机器可读错误码，例如 ``invalid_bundle`` / ``zip_symlink`` /
    ``manifest_invalid`` / ``hash_mismatch`` / ``unsafe_target`` 等。
    """

    def __init__(
        self,
        message: str,
        code: str = "backup_error",
        detail: Optional[Mapping[str, Any]] = None,
    ) -> None:
        text = str(message or "").strip() or "备份/恢复失败"
        super().__init__(text)
        self.message = text
        self.code = str(code or "backup_error")
        self.detail: Dict[str, Any] = dict(detail or {})

    def to_dict(self) -> Dict[str, Any]:
        """返回可直接 JSON 化的错误摘要。"""
        return {"ok": False, "error": self.message, "code": self.code, "detail": dict(self.detail)}


# ---------------------------------------------------------------------------
# 通用小工具
# ---------------------------------------------------------------------------


def _as_path_str(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, bytes):
        return value.decode("utf-8", "replace").strip()
    if isinstance(value, str):
        return value.strip()
    try:
        return os.fspath(value)  # type: ignore[arg-type]
    except TypeError:
        return str(value or "").strip()


def _now() -> int:
    return int(time.time())


def _safe_int(value: Any, default: int = 0) -> int:
    try:
        return int(value)
    except Exception:
        return default


def _iso_time(timestamp: int) -> str:
    try:
        return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(int(timestamp)))
    except Exception:
        return ""


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _display_path(path: Any) -> str:
    """把 HOME 下的绝对路径显示成 ``~/...``，避免日志/计划里出现完整家目录。"""
    text = str(path or "")
    home = os.path.expanduser("~")
    if not text or not home or home == "/":
        return text
    if text == home:
        return "~"
    prefix = home + os.sep
    if text.startswith(prefix):
        return "~" + text[len(home):]
    return text


def _warn(store: List[str], message: str) -> None:
    if len(store) < MAX_WARNINGS and message not in store:
        store.append(message)


def _json_bytes(data: Any) -> bytes:
    return json.dumps(data, ensure_ascii=False, indent=2, sort_keys=False).encode("utf-8")


def _is_within(path: str, root: str) -> bool:
    """``path`` 是否位于 ``root`` 内（按真实路径比较，兼容 macOS 的 /private）。"""
    if not path or not root:
        return False
    try:
        real_path = os.path.realpath(path)
        real_root = os.path.realpath(root)
        return os.path.commonpath([real_path, real_root]) == real_root
    except (OSError, ValueError):
        return False


def _read_regular_file(path: str, max_bytes: int, *, what: str = "文件") -> bytes:
    """以不跟随符号链接的方式读取普通文件，并强制大小上限。"""
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0)
    try:
        fd = os.open(path, flags)
    except OSError as exc:
        raise BackupError(f"读取{what}失败: {_display_path(path)} ({exc})", "read_failed") from exc
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise BackupError(f"{what}不是普通文件: {_display_path(path)}", "unsupported_file")
        if st.st_size > max_bytes:
            raise BackupError(
                f"{what}超过单文件上限（{st.st_size} > {max_bytes} 字节）: {_display_path(path)}",
                "too_large",
            )
        with os.fdopen(fd, "rb") as fh:
            fd = -1
            data = fh.read(max_bytes + 1)
    finally:
        if fd >= 0:
            try:
                os.close(fd)
            except OSError:
                pass
    if len(data) > max_bytes:
        raise BackupError(f"{what}超过单文件上限: {_display_path(path)}", "too_large")
    return data


# ---------------------------------------------------------------------------
# 路径安全
# ---------------------------------------------------------------------------


def _safe_rel_path(value: Any) -> str:
    """校验并归一化 zip/状态目录内的相对路径；拒绝绝对路径、``..``、反斜杠。"""
    raw = str(value or "")
    if not raw:
        raise BackupError("相对路径为空", "unsafe_path")
    if "\x00" in raw:
        raise BackupError("路径包含 NUL 字符", "unsafe_path")
    if len(raw) > MAX_PATH_LENGTH:
        raise BackupError(f"路径过长: {raw[:80]!r}", "unsafe_path")
    if raw.startswith(("/", "\\")) or _DRIVE_RE.match(raw):
        raise BackupError(f"不允许绝对路径: {raw!r}", "unsafe_path")
    if "\\" in raw:
        raise BackupError(f"路径不允许包含反斜杠: {raw!r}", "unsafe_path")
    parts = raw.split("/")
    if any(part in ("", ".", "..", "~") for part in parts):
        raise BackupError(f"路径包含非法片段: {raw!r}", "unsafe_path")
    return "/".join(parts)


def _validate_zip_name(name: Any) -> str:
    """校验 zip 条目名：只允许普通相对路径，目录条目允许结尾 ``/``。"""
    raw = str(name or "")
    if not raw:
        raise BackupError("zip 条目名为空", "unsafe_zip_entry")
    if "\x00" in raw:
        raise BackupError("zip 条目名包含 NUL 字符", "unsafe_zip_entry")
    body = raw[:-1] if raw.endswith("/") else raw
    if not body:
        raise BackupError("zip 条目名非法", "unsafe_zip_entry")
    if len(body) > MAX_PATH_LENGTH:
        raise BackupError(f"zip 条目名过长: {body[:80]!r}", "unsafe_zip_entry")
    if body.startswith(("/", "\\")) or _DRIVE_RE.match(body):
        raise BackupError(f"zip 条目使用绝对路径: {body!r}", "unsafe_zip_entry")
    if "\\" in body:
        raise BackupError(f"zip 条目包含反斜杠: {body!r}", "unsafe_zip_entry")
    parts = body.split("/")
    if any(part in ("", ".", "..", "~") for part in parts):
        raise BackupError(f"zip 条目包含路径穿越: {body!r}", "unsafe_zip_entry")
    return "/".join(parts)


def _zip_entry_mode(info: zipfile.ZipInfo) -> int:
    return (int(info.external_attr) >> 16) & 0xFFFF


def _entry_is_symlink(info: zipfile.ZipInfo) -> bool:
    mode = _zip_entry_mode(info)
    return bool(mode) and stat.S_ISLNK(mode)


def _entry_is_special(info: zipfile.ZipInfo) -> bool:
    """拒绝 FIFO/设备等特殊文件类型（符号链接由 ``_entry_is_symlink`` 单独报错）。"""
    mode = _zip_entry_mode(info)
    if not mode:
        return False
    file_type = stat.S_IFMT(mode)
    return bool(file_type) and file_type not in (stat.S_IFREG, stat.S_IFDIR)


def _resolve_state_dir(state_dir: Any) -> str:
    raw = _as_path_str(state_dir)
    if not raw:
        raise BackupError("state_dir 不能为空", "invalid_state_dir")
    expanded = os.path.abspath(os.path.expanduser(raw))
    if os.path.islink(expanded):
        raise BackupError("state_dir 不能是符号链接", "unsafe_state_dir")
    if not os.path.exists(expanded):
        raise BackupError(f"状态目录不存在: {_display_path(expanded)}", "invalid_state_dir")
    if not os.path.isdir(expanded):
        raise BackupError(f"状态目录不是目录: {_display_path(expanded)}", "invalid_state_dir")
    return os.path.realpath(expanded)


def _resolve_bundle_path(zip_path: Any) -> str:
    raw = _as_path_str(zip_path)
    if not raw:
        raise BackupError("备份包路径不能为空", "invalid_bundle")
    return os.path.abspath(os.path.expanduser(raw))


def _resolve_target_dir(target_state_dir: Any) -> str:
    raw = _as_path_str(target_state_dir)
    if not raw:
        raise BackupError("target_state_dir 不能为空", "invalid_target")
    target = os.path.abspath(os.path.expanduser(raw))
    if os.path.islink(target):
        raise BackupError("目标状态目录不能是符号链接", "unsafe_target")
    if os.path.lexists(target) and not os.path.isdir(target):
        raise BackupError(f"目标状态目录不是目录: {_display_path(target)}", "invalid_target")
    return os.path.normpath(target)


# ---------------------------------------------------------------------------
# 脱敏：state.json -> 可迁移的净化数据
# ---------------------------------------------------------------------------


def _compact_key(value: Any) -> str:
    return re.sub(r"[^a-z0-9]+", "", str(value or "").lower())


def _key_tokens(value: Any) -> List[str]:
    return [token for token in _WORD_RE.findall(str(value or "").lower()) if token]


def _is_sensitive_key(key: Any) -> bool:
    compact = _compact_key(key)
    if compact in _SENSITIVE_DATA_KEYS:
        return True
    return any(token in _SENSITIVE_DATA_TOKENS for token in _key_tokens(key))


def _looks_like_secret_value(value: str) -> bool:
    return bool(value) and bool(_SECRET_VALUE_RE.search(value))


def _record_redaction(
    redactions: List[Dict[str, str]],
    counter: Dict[str, int],
    json_path: str,
    reason: str,
) -> None:
    counter["count"] = int(counter.get("count", 0)) + 1
    if len(redactions) < MAX_REDACTIONS:
        item = {"json_path": str(json_path), "reason": str(reason)}
        if item not in redactions:
            redactions.append(item)


def _sanitize_node(
    node: Any,
    *,
    json_path: str,
    redactions: List[Dict[str, str]],
    counter: Dict[str, int],
) -> Any:
    """递归脱敏：丢弃敏感键、丢弃凭据形态的字符串值，其余原样保留。"""
    if isinstance(node, Mapping):
        out: Dict[str, Any] = {}
        for raw_key, raw_value in node.items():
            key = str(raw_key)
            child_path = f"{json_path}.{key}" if json_path else key
            if _is_sensitive_key(key):
                _record_redaction(redactions, counter, child_path, "凭据/令牌字段")
                continue
            out[key] = _sanitize_node(
                raw_value,
                json_path=child_path,
                redactions=redactions,
                counter=counter,
            )
        return out
    if isinstance(node, (list, tuple)):
        return [
            _sanitize_node(
                item,
                json_path=f"{json_path}[{index}]",
                redactions=redactions,
                counter=counter,
            )
            for index, item in enumerate(node)
        ]
    if isinstance(node, str):
        if _looks_like_secret_value(node):
            _record_redaction(redactions, counter, json_path, "疑似凭据/令牌值")
            return ""
        return node
    if node is None or isinstance(node, (bool, int, float)):
        return node
    return str(node)


def _looks_like_absolute_path(value: str) -> bool:
    """判断字符串是否像本机绝对路径（POSIX / ``~`` / Windows 盘符）。"""
    if not value:
        return False
    if value.startswith("~"):
        return len(value) > 1 and value[1] in ("/", os.sep)
    if value.startswith("/"):
        return True
    return bool(_DRIVE_RE.match(value))


def _collect_path_hints(data: Any, *, limit: int = MAX_PATH_HINTS) -> List[Dict[str, str]]:
    """收集状态数据里的绝对路径，供恢复时做路径重映射提示。"""
    hints: List[Dict[str, str]] = []
    seen: set = set()

    def walk(node: Any, json_path: str) -> None:
        if len(hints) >= limit:
            return
        if isinstance(node, Mapping):
            for key, value in node.items():
                walk(value, f"{json_path}.{key}" if json_path else str(key))
            return
        if isinstance(node, (list, tuple)):
            for index, value in enumerate(node):
                if len(hints) >= limit:
                    return
                walk(value, f"{json_path}[{index}]")
            return
        if isinstance(node, str):
            text = node.strip()
            if not _looks_like_absolute_path(text):
                return
            key = (json_path, text)
            if key in seen:
                return
            seen.add(key)
            hints.append(
                {
                    "json_path": json_path,
                    "path": text,
                    "display_path": _display_path(text),
                }
            )

    walk(data, "")
    return hints


def _sanitize_state_bytes(raw: bytes, *, include_cloud_index: bool) -> Dict[str, Any]:
    """把原始 ``state.json`` 脱敏成可导出的 JSON 字节与元信息。

    返回字段：

    - ``payload``：净化后的 JSON 字节（UTF-8）；
    - ``redactions`` / ``redaction_count``：被丢弃的敏感字段路径；
    - ``path_hints``：数据里的绝对路径（供恢复计划做重映射）；
    - ``cloud_index_included``：是否真的带上了云存档索引数据；
    - ``warnings``：脱敏过程中的提示（如任务记录过多被截断）。
    """
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise BackupError("state.json 不是 UTF-8 文本", "state_invalid") from exc
    try:
        data = json.loads(text)
    except json.JSONDecodeError as exc:
        raise BackupError(f"state.json 不是合法 JSON: {exc}", "state_invalid") from exc
    if not isinstance(data, Mapping):
        raise BackupError("state.json 顶层不是 JSON 对象", "state_invalid")

    redactions: List[Dict[str, str]] = []
    counter: Dict[str, int] = {"count": 0}
    warnings: List[str] = []
    sanitized: Dict[str, Any] = {}

    for raw_key, raw_value in data.items():
        key = str(raw_key)
        if key in _LOGIN_SECTIONS:
            _record_redaction(redactions, counter, key, "登录凭据不导出")
            continue
        if key.startswith("cloud_save_") and not include_cloud_index:
            _record_redaction(
                redactions, counter, key, "云存档索引未包含（include_cloud_index=False）"
            )
            continue
        if key == "tasks" and isinstance(raw_value, list) and len(raw_value) > MAX_TASKS:
            warnings.append(f"任务记录共 {len(raw_value)} 条，仅导出前 {MAX_TASKS} 条")
            raw_value = raw_value[:MAX_TASKS]
        elif (
            key == "installed_games"
            and isinstance(raw_value, list)
            and len(raw_value) > MAX_INSTALLED_GAMES
        ):
            warnings.append(
                f"已安装记录共 {len(raw_value)} 条，仅导出前 {MAX_INSTALLED_GAMES} 条"
            )
            raw_value = raw_value[:MAX_INSTALLED_GAMES]
        sanitized[key] = _sanitize_node(
            raw_value,
            json_path=key,
            redactions=redactions,
            counter=counter,
        )

    cloud_index_included = include_cloud_index and any(
        key.startswith("cloud_save_") for key in sanitized
    )
    if include_cloud_index and not cloud_index_included:
        warnings.append("state.json 中没有云存档索引数据")
    if counter["count"]:
        warnings.append(f"已脱敏 {counter['count']} 处凭据/令牌字段（不会写入备份包）")

    payload = _json_bytes(sanitized)
    if len(payload) > MAX_ENTRY_BYTES:
        raise BackupError("state.json 脱敏后仍超过单文件上限，无法导出", "too_large")
    return {
        "payload": payload,
        "sanitized": sanitized,
        "redactions": redactions,
        "redaction_count": counter["count"],
        "path_hints": _collect_path_hints(sanitized),
        "warnings": warnings,
        "cloud_index_included": cloud_index_included,
    }


# ---------------------------------------------------------------------------
# 导出计划
# ---------------------------------------------------------------------------


def _is_sensitive_file_name(name: str) -> Tuple[bool, str]:
    """按文件名判断是否属于敏感文件（凭据/环境变量/私钥等）。"""
    lowered = str(name or "").strip().lower()
    if not lowered:
        return True, "文件名为空"
    stem, ext = os.path.splitext(lowered)
    if lowered.startswith("."):
        return True, "隐藏文件/环境文件不导出"
    if ext in _SENSITIVE_EXTENSIONS:
        return True, f"敏感扩展名 {ext}"
    for token in _key_tokens(stem):
        if token in _SENSITIVE_NAME_TOKENS:
            return True, f"文件名包含敏感词 {token}"
    if stem in {"id_rsa", "id_dsa", "id_ed25519", "known_hosts"}:
        return True, "SSH 凭据文件不导出"
    return False, ""


def _contains_secret_text(data: bytes) -> bool:
    """扫描未知文本文件内容里是否出现凭据形态的键值。"""
    try:
        text = data[: 256 * 1024].decode("utf-8", errors="ignore")
    except Exception:
        return False
    return bool(_SECRET_VALUE_RE.search(text))


def _entry_from_file(
    *,
    state_root: str,
    rel_path: str,
    category: str,
    mode: str,
) -> Optional[Dict[str, Any]]:
    """为单个已知文件构造计划条目；文件不存在时返回 ``None``。"""
    target = os.path.join(state_root, *rel_path.split("/"))
    if not os.path.lexists(target):
        return None
    if os.path.islink(target):
        raise BackupError(f"跳过符号链接: {_display_path(target)}", "symlink_source")
    try:
        st = os.stat(target, follow_symlinks=False)
    except OSError as exc:
        raise BackupError(f"读取文件信息失败: {_display_path(target)} ({exc})", "read_failed") from exc
    if not stat.S_ISREG(st.st_mode):
        raise BackupError(f"不是普通文件: {_display_path(target)}", "unsupported_file")
    if st.st_size > MAX_ENTRY_BYTES:
        raise BackupError(
            f"文件超过单文件上限（{st.st_size} > {MAX_ENTRY_BYTES} 字节）: {_display_path(target)}",
            "too_large",
        )
    raw = _read_regular_file(target, MAX_ENTRY_BYTES)
    if len(raw) != st.st_size:
        raise BackupError(f"文件在读取过程中发生变化: {_display_path(target)}", "read_failed")
    return {
        "rel_path": rel_path,
        "source": target,
        "display_path": _display_path(target),
        "category": category,
        "mode": mode,
        "size": len(raw),
        "sha256": _sha256_bytes(raw),
        "mtime": int(st.st_mtime),
        "_raw": raw,
    }


def _plan_entry_allowed(rel_path: str, mode: str, include_covers: bool) -> bool:
    """判断相对路径是否允许进入导出计划（用于校验调用方传入的计划）。

    允许：已知文件、``include_covers=True`` 时的封面缓存、以及符合安全策略的
    额外小文本文件；拒绝：敏感文件名、可重建缓存、大体积目录内容。
    """
    if rel_path in _KNOWN_COPY_RELS:
        return mode == "copy"
    if rel_path == _STATE_REL:
        return mode == "sanitize"
    if rel_path == _COVER_CACHE_REL:
        return include_covers and mode == "copy"
    if rel_path == _COMMUNITY_REL or rel_path in _ALWAYS_REBUILD:
        return False
    parts = rel_path.split("/")
    if any(part in _EXCLUDED_DIR_NAMES for part in parts[:-1]):
        return False
    name = parts[-1]
    sensitive, _reason = _is_sensitive_file_name(name)
    if sensitive:
        return False
    if os.path.splitext(name)[1].lower() not in _TEXT_EXTENSIONS:
        return False
    return mode == "copy"


def build_export_plan(
    state_dir: Any,
    *,
    include_cloud_index: bool = True,
    include_covers: bool = False,
) -> Dict[str, Any]:
    """扫描状态目录，返回导出计划（文件清单/大小/脱敏提示/排除项/重建项）。

    - 只读扫描，不修改任何源文件；
    - 不跟随符号链接，只导出 ``state_dir`` 内的普通文件；
    - ``.env``/token/账号密码类文件与隐藏文件不导出（记录在 ``excluded``）；
    - ``state.json`` 会递归脱敏（登录 Cookie/OpenAPI token/账号等字段丢弃），
      并收集绝对路径提示（``path_hints``）供恢复时重映射；
    - ``include_cloud_index=False`` 时剔除 ``cloud_save_*`` 云存档索引；
    - ``include_covers=False`` 时封面缓存元数据不导出，列入 ``rebuild``。

    返回的 ``plan`` 可直接传给 :func:`create_bundle`。
    """
    include_cloud_index = bool(include_cloud_index)
    include_covers = bool(include_covers)

    state_root = _resolve_state_dir(state_dir)
    warnings: List[str] = []
    files: List[Dict[str, Any]] = []
    excluded: List[Dict[str, str]] = []
    rebuild: List[Dict[str, str]] = []
    redactions: List[Dict[str, str]] = []
    path_hints: List[Dict[str, str]] = []
    handled: set = set()
    cloud_index_included = False
    total_bytes = 0

    def add_rebuild(rel_path: str, reason: str) -> None:
        item = {"rel_path": rel_path, "reason": reason}
        if item not in rebuild:
            rebuild.append(item)

    def add_excluded(rel_path: str, reason: str, category: str) -> None:
        item = {"rel_path": rel_path, "reason": reason, "category": category}
        if item not in excluded and len(excluded) < MAX_SCAN_ENTRIES:
            excluded.append(item)

    # 1) 已知文件：结构清楚的按固定策略处理。
    known_specs: List[Tuple[str, str, str]] = [
        ("library_prefs.json", "library", "copy"),
        ("game_profiles.json", "profiles", "copy"),
        (_COVER_CACHE_REL, "covers", "copy"),
        (_STATE_REL, "settings", "sanitize"),
    ]
    for rel_path, category, mode in known_specs:
        handled.add(rel_path)
        full = os.path.join(state_root, *rel_path.split("/"))
        if rel_path == _COVER_CACHE_REL and not include_covers:
            if os.path.lexists(full):
                add_excluded(rel_path, "封面缓存元数据未包含（include_covers=False）", "rebuildable")
                add_rebuild(rel_path, "封面缓存元数据未导出，恢复后按需重新生成")
            continue
        try:
            entry = _entry_from_file(
                state_root=state_root, rel_path=rel_path, category=category, mode=mode
            )
        except BackupError as exc:
            if exc.code == "symlink_source":
                add_excluded(rel_path, "符号链接不导出", "unsafe")
            elif exc.code in {"too_large", "unsupported_file", "read_failed"}:
                add_excluded(rel_path, exc.message, exc.code)
            else:
                add_excluded(rel_path, exc.message, "unsupported")
            _warn(warnings, f"{rel_path}: {exc.message}")
            continue
        if entry is None:
            continue

        if mode == "sanitize":
            try:
                sanitized = _sanitize_state_bytes(
                    entry["_raw"], include_cloud_index=include_cloud_index
                )
            except BackupError as exc:
                add_excluded(rel_path, f"无法脱敏导出: {exc.message}", "unsupported")
                _warn(warnings, f"{rel_path} 无法脱敏导出：{exc.message}")
                continue
            entry["sanitized_size"] = len(sanitized["payload"])
            entry["sanitized_sha256"] = _sha256_bytes(sanitized["payload"])
            entry["redactions"] = list(sanitized["redactions"])
            entry["redaction_count"] = int(sanitized["redaction_count"])
            for item in sanitized["redactions"]:
                if item not in redactions and len(redactions) < MAX_REDACTIONS:
                    redactions.append(item)
            for hint in sanitized["path_hints"]:
                if hint not in path_hints and len(path_hints) < MAX_PATH_HINTS:
                    path_hints.append(hint)
            for message in sanitized["warnings"]:
                _warn(warnings, f"{rel_path}: {message}")
            cloud_index_included = bool(sanitized["cloud_index_included"])
        elif mode == "copy" and rel_path.lower().endswith(".json"):
            try:
                json.loads(entry["_raw"].decode("utf-8"))
            except Exception as exc:
                add_excluded(rel_path, f"JSON 无法解析: {exc}", "unsupported")
                _warn(warnings, f"{rel_path} 不是合法 JSON，已跳过")
                continue

        files.append(entry)
        total_bytes += int(entry["size"])

    # 2) 通用扫描：目录里其余小文本文件（黑名单+白名单双重过滤）。
    aborted_scan = False
    for dirpath, dirnames, filenames in os.walk(state_root, followlinks=False):
        if aborted_scan:
            break
        rel_dir = os.path.relpath(dirpath, state_root)
        rel_dir = "" if rel_dir == "." else rel_dir.replace(os.sep, "/")
        depth = 0 if not rel_dir else rel_dir.count("/") + 1
        if depth >= MAX_SCAN_DEPTH:
            dirnames[:] = []
        kept_dirs: List[str] = []
        for name in sorted(dirnames):
            child_rel = f"{rel_dir}/{name}" if rel_dir else name
            full = os.path.join(dirpath, name)
            if os.path.islink(full):
                add_excluded(child_rel, "目录符号链接不导出", "unsafe")
                continue
            if name in _EXCLUDED_DIR_NAMES:
                add_excluded(child_rel, "大体积可重建目录不导出", "excluded_dir")
                continue
            if name.startswith("."):
                add_excluded(child_rel, "隐藏目录不导出", "sensitive")
                continue
            kept_dirs.append(name)
        dirnames[:] = kept_dirs

        for name in sorted(filenames):
            rel_path = f"{rel_dir}/{name}" if rel_dir else name
            if rel_path in handled:
                continue
            full = os.path.join(dirpath, name)
            if os.path.islink(full):
                add_excluded(rel_path, "符号链接不导出", "unsafe")
                continue
            try:
                st = os.stat(full, follow_symlinks=False)
            except OSError:
                continue
            if not stat.S_ISREG(st.st_mode):
                add_excluded(rel_path, "不是普通文件", "unsupported")
                continue
            if name.startswith("."):
                add_excluded(rel_path, "隐藏文件不导出", "sensitive")
                continue
            if ".corrupt-" in name or name.endswith((".tmp", ".part", ".download")):
                add_excluded(rel_path, "临时/损坏文件不导出", "unsupported")
                continue
            if rel_path == _COMMUNITY_REL:
                add_excluded(rel_path, "含本机匿名设备 ID，恢复后自动重建", "rebuildable")
                add_rebuild(rel_path, "本机匿名设备 ID 不迁移；恢复后首次使用会生成新 ID")
                continue
            sensitive, reason = _is_sensitive_file_name(name)
            if sensitive:
                add_excluded(rel_path, reason, "sensitive")
                continue
            rebuild_reason = _ALWAYS_REBUILD.get(rel_path)
            if rebuild_reason:
                add_excluded(rel_path, f"可重建文件不导出：{rebuild_reason}", "rebuildable")
                add_rebuild(rel_path, rebuild_reason)
                continue
            ext = os.path.splitext(name)[1].lower()
            if ext not in _TEXT_EXTENSIONS:
                add_excluded(rel_path, "非文本状态文件不导出", "unsupported")
                continue
            if st.st_size > MAX_ENTRY_BYTES:
                add_excluded(rel_path, f"超过单文件上限（>{MAX_ENTRY_BYTES} 字节）", "too_large")
                continue
            if len(files) >= MAX_ENTRIES:
                _warn(warnings, f"文件条目达到上限 {MAX_ENTRIES}，其余文件未导出")
                aborted_scan = True
                break
            if total_bytes + st.st_size > MAX_TOTAL_BYTES:
                add_excluded(rel_path, f"超过总体积上限（>{MAX_TOTAL_BYTES} 字节）", "too_large")
                continue
            try:
                raw = _read_regular_file(full, MAX_ENTRY_BYTES)
            except BackupError as exc:
                add_excluded(rel_path, exc.message, "read_failed")
                continue
            if _contains_secret_text(raw):
                add_excluded(rel_path, "检测到疑似凭据/令牌内容不导出", "sensitive")
                continue
            files.append(
                {
                    "rel_path": rel_path,
                    "source": full,
                    "display_path": _display_path(full),
                    "category": "extra",
                    "mode": "copy",
                    "size": len(raw),
                    "sha256": _sha256_bytes(raw),
                    "mtime": int(st.st_mtime),
                    "_raw": raw,
                }
            )
            total_bytes += len(raw)

    # 3) 无条件重建项（目录缓存等）只在实际存在时提示。
    for rel_path, reason in _ALWAYS_REBUILD.items():
        if os.path.lexists(os.path.join(state_root, *rel_path.split("/"))):
            add_rebuild(rel_path, reason)

    files.sort(key=lambda item: item["rel_path"])
    public_files: List[Dict[str, Any]] = []
    for entry in files:
        public = {key: value for key, value in entry.items() if key != "_raw"}
        public["path"] = str(public.get("source") or "")
        public["name"] = str(public["rel_path"]).split("/")[-1]
        public["source_size"] = int(public["size"])
        public["sha256"] = str(public.get("sha256") or "")
        public["export_size"] = int(public.get("sanitized_size", public["size"]))
        if "sanitized_size" in public:
            public["size"] = int(public.pop("sanitized_size"))
            public["export_sha256"] = str(public.pop("sanitized_sha256", ""))
        else:
            public["export_sha256"] = public["sha256"]
        public_files.append(public)

    categories: Dict[str, Dict[str, int]] = {}
    for entry in public_files:
        payload_size = int(entry.get("sanitized_size", entry["size"]))
        bucket = categories.setdefault(entry["category"], {"count": 0, "bytes": 0})
        bucket["count"] += 1
        bucket["bytes"] += payload_size

    if not public_files:
        _warn(warnings, "没有发现可导出的状态文件（状态目录为空或都不可导出）")
    sensitive_count = sum(1 for item in excluded if item["category"] == "sensitive")
    if sensitive_count:
        _warn(
            warnings,
            f"已跳过 {sensitive_count} 个敏感文件（.env/token/账号密码等不会进入备份）",
        )
    unsafe_count = sum(1 for item in excluded if item["category"] == "unsafe")
    if unsafe_count:
        _warn(warnings, f"已跳过 {unsafe_count} 个符号链接/不安全路径")
    if redactions:
        _warn(warnings, f"state.json 已脱敏 {len(redactions)} 处（登录凭据/令牌不会导出）")
    if not include_cloud_index:
        _warn(warnings, "云存档索引未包含在备份中（include_cloud_index=False）")
    if not include_covers:
        _warn(warnings, "封面缓存元数据未包含在备份中（include_covers=False）")

    now = _now()
    plan: Dict[str, Any] = {
        "ok": True,
        "format": BUNDLE_FORMAT,
        "manifest_version": MANIFEST_VERSION,
        "bundle_version": MANIFEST_VERSION,
        "app": APP_NAME,
        "state_dir": state_root,
        "display_state_dir": _display_path(state_root),
        "created_at": now,
        "created_at_text": _iso_time(now),
        "include_cloud_index": bool(include_cloud_index),
        "cloud_index_included": bool(cloud_index_included),
        "include_covers": bool(include_covers),
        "files": public_files,
        "entries": public_files,
        "file_count": len(public_files),
        "total_files": len(public_files),
        "total_bytes": sum(int(entry.get("sanitized_size", entry["size"])) for entry in public_files),
        "categories": categories,
        "excluded": excluded,
        "excluded_paths": [item["rel_path"] for item in excluded],
        "rebuild": rebuild,
        "rebuild_paths": [item["rel_path"] for item in rebuild],
        "redactions": redactions,
        "redaction_count": sum(int(entry.get("redaction_count", 0)) for entry in files),
        "path_hints": path_hints,
        "warnings": warnings,
    }
    return plan


# ---------------------------------------------------------------------------
# 生成 zip
# ---------------------------------------------------------------------------


def _zip_info(name: str, *, date_time: Tuple[int, int, int, int, int, int]) -> zipfile.ZipInfo:
    info = zipfile.ZipInfo(filename=name, date_time=date_time)
    info.compress_type = zipfile.ZIP_DEFLATED
    info.external_attr = (stat.S_IFREG | 0o600) << 16
    return info


def _source_device_info(state_root: str) -> Dict[str, Any]:
    """来源设备信息：不含 device_id 明文（只放不可逆摘要）。"""
    info: Dict[str, Any] = {
        "platform": (platform.system() or "").strip().lower() or "unknown",
        "arch": (platform.machine() or "").strip(),
        "python": platform.python_version(),
        "state_dir_name": os.path.basename(state_root) or "",
        "device_id_included": False,
    }
    community_path = os.path.join(state_root, _COMMUNITY_REL)
    try:
        if os.path.isfile(community_path) and not os.path.islink(community_path):
            st = os.stat(community_path, follow_symlinks=False)
            if st.st_size <= 256 * 1024:
                raw = _read_regular_file(community_path, 256 * 1024, what="设备信息")
                data = json.loads(raw.decode("utf-8"))
                if isinstance(data, Mapping):
                    device_id = str(data.get("device_id") or "").strip()
                    if device_id:
                        info["device_id_hash"] = _sha256_bytes(device_id.encode("utf-8"))[:16]
    except Exception:
        pass
    return info


def _validate_plan_for_create(
    plan: Mapping[str, Any],
    state_root: str,
    *,
    include_covers: bool,
) -> List[Dict[str, Any]]:
    """校验导出计划：路径必须在状态目录内，且只允许可导出文件。"""
    if plan.get("ok") is False:
        raise BackupError(
            str(plan.get("error") or "导出计划不可用"),
            str(plan.get("code") or "invalid_plan"),
        )
    plan_state_dir = _as_path_str(plan.get("state_dir"))
    if plan_state_dir:
        normalized = os.path.realpath(os.path.abspath(os.path.expanduser(plan_state_dir)))
        if normalized != state_root:
            raise BackupError("导出计划不属于当前状态目录，请重新生成", "plan_mismatch")
    raw_files = plan.get("files", plan.get("entries"))
    if not isinstance(raw_files, (list, tuple)):
        raise BackupError("导出计划缺少文件清单", "invalid_plan")
    entries: List[Dict[str, Any]] = []
    seen: set = set()
    for raw in raw_files:
        if not isinstance(raw, Mapping):
            raise BackupError("导出计划包含非法文件条目", "invalid_plan")
        rel_path = _safe_rel_path(raw.get("rel_path"))
        if rel_path in seen:
            raise BackupError(f"导出计划包含重复文件: {rel_path}", "invalid_plan")
        seen.add(rel_path)
        mode = str(raw.get("mode") or "copy")
        if not _plan_entry_allowed(rel_path, mode, include_covers):
            raise BackupError(
                f"导出计划包含不允许导出的文件: {rel_path}",
                "invalid_plan",
            )
        expected = os.path.join(state_root, *rel_path.split("/"))
        source = _as_path_str(raw.get("source")) or expected
        if os.path.realpath(os.path.expanduser(source)) != os.path.realpath(expected):
            raise BackupError(f"导出计划文件路径越界: {rel_path}", "invalid_plan")
        entries.append(
            {
                "rel_path": rel_path,
                "source": expected,
                "category": str(raw.get("category") or "extra"),
                "mode": mode,
                "source_size": max(
                    0, _safe_int(raw.get("source_size"), _safe_int(raw.get("size"), 0))
                ),
                "sha256": str(raw.get("sha256") or "").lower(),
            }
        )
    if len(entries) > MAX_ENTRIES:
        raise BackupError(f"文件条目数超过上限（{len(entries)} > {MAX_ENTRIES}）", "too_many_entries")
    if sum(entry["source_size"] for entry in entries) > MAX_TOTAL_BYTES:
        raise BackupError(f"导出内容总大小超过上限（>{MAX_TOTAL_BYTES} 字节）", "too_large")
    return entries


def _prepare_output_path(output_zip: Any, state_root: str) -> Tuple[str, List[str]]:
    """校验输出路径并按需以 0700 创建父目录，返回 (绝对路径, 新建目录列表)。"""
    output = _as_path_str(output_zip)
    if not output:
        raise BackupError("output_zip 不能为空", "invalid_output")
    output_abs = os.path.abspath(os.path.expanduser(output))
    if os.path.isdir(output_abs):
        raise BackupError(
            f"输出路径是目录，需要 zip 文件路径: {_display_path(output_abs)}", "invalid_output"
        )
    if os.path.islink(output_abs):
        raise BackupError("输出路径不能是符号链接", "unsafe_output")
    if _is_within(output_abs, state_root):
        raise BackupError("输出文件不能位于状态目录内（避免备份包含自身）", "invalid_output")
    parent = os.path.dirname(output_abs) or "."
    created: List[str] = []
    if not os.path.isdir(parent):
        if os.path.exists(parent):
            raise BackupError(f"输出目录不可用: {_display_path(parent)}", "invalid_output")
        missing: List[str] = []
        cursor = parent
        while cursor and not os.path.exists(cursor):
            missing.append(cursor)
            next_cursor = os.path.dirname(cursor)
            if next_cursor == cursor:
                break
            cursor = next_cursor
        try:
            os.makedirs(parent, mode=0o700, exist_ok=True)
        except OSError as exc:
            raise BackupError(
                f"创建输出目录失败: {_display_path(parent)} ({exc})", "invalid_output"
            ) from exc
        created = [path for path in missing if os.path.isdir(path)]
    return output_abs, created


def create_bundle(
    state_dir: Any,
    output_zip: Any,
    plan: Optional[Mapping[str, Any]] = None,
) -> Dict[str, Any]:
    """按导出计划生成 zip 状态包（只读源文件，原子落盘）。

    - ``plan`` 为空时按默认参数现算一份（云存档索引包含、封面缓存不包含）；
    - 每个源文件重新读取并校验大小/sha256，防止计划生成后文件被改动；
    - 先写临时文件再 ``os.replace``，失败不会留下半个 zip 或破坏旧输出；
    - 输出 0600 权限；拒绝把输出写进状态目录（避免备份包被下一次扫描包含）。
    """
    state_root = _resolve_state_dir(state_dir)
    if plan is None:
        plan = build_export_plan(state_root)
    if not isinstance(plan, Mapping):
        raise BackupError("plan 必须是 build_export_plan() 的返回值", "invalid_plan")
    include_covers = bool(plan.get("include_covers", False))
    entries = _validate_plan_for_create(plan, state_root, include_covers=include_covers)
    include_cloud_index = bool(plan.get("include_cloud_index", True))
    output_abs, created_parents = _prepare_output_path(output_zip, state_root)

    warnings: List[str] = [
        str(item)
        for item in list(plan.get("warnings") or [])[:MAX_WARNINGS]
        if str(item).strip()
    ]
    redactions: List[Dict[str, str]] = []
    path_hints: List[Dict[str, str]] = []
    cloud_index_included = False
    tmp_path = ""
    success = False
    try:
        payload_entries: List[Dict[str, Any]] = []
        payloads: List[Tuple[str, bytes]] = []
        total_payload = 0
        for entry in entries:
            raw = _read_regular_file(entry["source"], MAX_ENTRY_BYTES, what="状态文件")
            if entry["source_size"] and len(raw) != entry["source_size"]:
                raise BackupError(
                    f"文件在计划生成后发生变化，请重新生成导出计划: {entry['rel_path']}",
                    "source_changed",
                )
            if entry["sha256"] and _sha256_bytes(raw) != entry["sha256"]:
                raise BackupError(
                    f"文件在计划生成后发生变化，请重新生成导出计划: {entry['rel_path']}",
                    "source_changed",
                )
            if entry["category"] == "extra" and _contains_secret_text(raw):
                raise BackupError(
                    f"导出计划中的文件包含疑似凭据/令牌，拒绝导出: {entry['rel_path']}",
                    "sensitive_content",
                )
            payload = raw
            if entry["mode"] == "sanitize":
                sanitized = _sanitize_state_bytes(
                    raw, include_cloud_index=include_cloud_index
                )
                payload = sanitized["payload"]
                for item in sanitized["redactions"]:
                    if item not in redactions and len(redactions) < MAX_REDACTIONS:
                        redactions.append(item)
                for hint in sanitized["path_hints"]:
                    if hint not in path_hints and len(path_hints) < MAX_PATH_HINTS:
                        path_hints.append(hint)
                for message in sanitized["warnings"]:
                    _warn(warnings, f"{entry['rel_path']}: {message}")
                if sanitized["cloud_index_included"]:
                    cloud_index_included = True
            total_payload += len(payload)
            if total_payload > MAX_TOTAL_BYTES:
                raise BackupError(f"导出内容总大小超过上限（>{MAX_TOTAL_BYTES} 字节）", "too_large")
            zip_name = f"{PAYLOAD_PREFIX}/{entry['rel_path']}"
            payloads.append((zip_name, payload))
            payload_entries.append(
                {
                    "path": zip_name,
                    "rel_path": entry["rel_path"],
                    "category": entry["category"],
                    "mode": entry["mode"],
                    "size": len(payload),
                    "sha256": _sha256_bytes(payload),
                    "source_size": len(raw),
                    "source_sha256": _sha256_bytes(raw),
                }
            )

        now = _now()
        manifest: Dict[str, Any] = {
            "format": BUNDLE_FORMAT,
            "bundle_version": MANIFEST_VERSION,
            "version": MANIFEST_VERSION,
            "app": APP_NAME,
            "created_at": now,
            "generated_at": now,
            "created_at_text": _iso_time(now),
            "source": _source_device_info(state_root),
            "state_dir_name": os.path.basename(state_root) or "",
            "include_cloud_index": bool(include_cloud_index and cloud_index_included),
            "include_covers": include_covers,
            "file_count": len(payload_entries),
            "total_bytes": sum(int(item["size"]) for item in payload_entries),
            "entries": payload_entries,
            "redactions": redactions,
            "redaction_count": max(
                len(redactions), _safe_int(plan.get("redaction_count"), 0)
            ),
            "path_hints": path_hints,
            "rebuild": [
                {
                    "rel_path": str(item.get("rel_path") or ""),
                    "reason": str(item.get("reason") or ""),
                }
                for item in list(plan.get("rebuild") or [])
                if isinstance(item, Mapping) and str(item.get("rel_path") or "").strip()
            ][:MAX_EXCLUDED_IN_MANIFEST],
            "excluded": [
                {
                    "rel_path": str(item.get("rel_path") or ""),
                    "reason": str(item.get("reason") or ""),
                }
                for item in list(plan.get("excluded") or [])
                if isinstance(item, Mapping) and str(item.get("rel_path") or "").strip()
            ][:MAX_EXCLUDED_IN_MANIFEST],
            "warnings": warnings[:MAX_WARNINGS],
        }
        manifest_bytes = _json_bytes(manifest)
        if len(manifest_bytes) > MAX_MANIFEST_BYTES:
            raise BackupError("manifest.json 超过大小上限", "too_large")

        fd, tmp_path = tempfile.mkstemp(
            prefix=".freedeckcy-backup-",
            suffix=".zip.tmp",
            dir=os.path.dirname(output_abs) or ".",
        )
        os.close(fd)
        date_time = tuple(time.localtime()[:6])
        with zipfile.ZipFile(tmp_path, "w", zipfile.ZIP_DEFLATED) as archive:
            archive.writestr(_zip_info(MANIFEST_NAME, date_time=date_time), manifest_bytes)
            for zip_name, payload in payloads:
                archive.writestr(_zip_info(zip_name, date_time=date_time), payload)
        try:
            os.chmod(tmp_path, 0o600)
        except OSError:
            pass
        os.replace(tmp_path, output_abs)
        tmp_path = ""
        success = True
    except BackupError:
        raise
    except (OSError, zipfile.BadZipFile, zipfile.LargeZipFile, ValueError) as exc:
        raise BackupError(f"生成备份包失败: {exc}", "write_failed") from exc
    finally:
        if tmp_path:
            try:
                if os.path.exists(tmp_path):
                    os.unlink(tmp_path)
            except OSError:
                pass
        if not success and created_parents:
            for path in sorted(created_parents, key=len, reverse=True):
                try:
                    os.rmdir(path)
                except OSError:
                    pass

    inspected = inspect_bundle(output_abs)
    result = dict(inspected)
    result["created"] = True
    merged_warnings = list(inspected.get("warnings") or [])
    for message in warnings:
        if message not in merged_warnings and len(merged_warnings) < MAX_WARNINGS:
            merged_warnings.append(message)
    result["warnings"] = merged_warnings
    return result


# ---------------------------------------------------------------------------
# 读取：inspect_bundle
# ---------------------------------------------------------------------------


def _coerce_str_list(value: Any, limit: int) -> List[str]:
    if not isinstance(value, (list, tuple)):
        return []
    result: List[str] = []
    for item in value:
        text = str(item or "").strip()
        if text and text not in result and len(result) < limit:
            result.append(text)
    return result


def _coerce_rebuild_list(value: Any) -> List[Dict[str, str]]:
    if not isinstance(value, (list, tuple)):
        return []
    result: List[Dict[str, str]] = []
    for item in list(value)[:MAX_EXCLUDED_IN_MANIFEST]:
        if not isinstance(item, Mapping):
            continue
        raw_rel = str(item.get("rel_path") or "").strip()
        if not raw_rel:
            continue
        try:
            rel_path = _safe_rel_path(raw_rel)
        except BackupError:
            continue
        reason = str(item.get("reason") or "").strip()
        row = {"rel_path": rel_path, "reason": reason}
        if row not in result:
            result.append(row)
    return result


def _coerce_redactions(value: Any) -> List[Dict[str, str]]:
    if not isinstance(value, (list, tuple)):
        return []
    result: List[Dict[str, str]] = []
    for item in list(value)[:MAX_REDACTIONS]:
        if not isinstance(item, Mapping):
            continue
        json_path = str(item.get("json_path") or "").strip()
        if not json_path:
            continue
        result.append({"json_path": json_path, "reason": str(item.get("reason") or "").strip()})
    return result


def _coerce_path_hints(value: Any) -> List[Dict[str, str]]:
    if not isinstance(value, (list, tuple)):
        return []
    result: List[Dict[str, str]] = []
    for item in list(value)[:MAX_PATH_HINTS]:
        if not isinstance(item, Mapping):
            continue
        path = str(item.get("path") or "").strip()
        if not path:
            continue
        result.append(
            {
                "json_path": str(item.get("json_path") or "").strip(),
                "path": path,
                "display_path": str(item.get("display_path") or _display_path(path)),
            }
        )
    return result


def _entry_rel_and_zip_path(raw_path: Any) -> Tuple[str, str]:
    """把 manifest 条目路径归一化为 (zip 内路径, 状态相对路径)。

    标准布局是 ``state/<rel>``；为兼容手写/第三方生成的极简包，也接受直接放在
    zip 根下的普通相对路径（仍然拒绝绝对路径/``..``/符号链接/反斜杠）。
    """
    zip_name = _validate_zip_name(raw_path)
    prefix = PAYLOAD_PREFIX + "/"
    if zip_name.startswith(prefix):
        rel_path = _safe_rel_path(zip_name[len(prefix):])
    else:
        rel_path = _safe_rel_path(zip_name)
    return zip_name, rel_path


def _validate_manifest(
    manifest: Any,
    payload_infos: Mapping[str, zipfile.ZipInfo],
) -> Dict[str, Any]:
    """校验 manifest 与 zip 实际内容的一致性，返回归一化字段。

    严格校验路径/大小/清单一致性；对缺少 ``format``/``created_at``/``entries``
    的极简包做兼容（用 zip 实际内容补全清单），但绝不接受不安全路径或版本过新。
    """
    warnings: List[str] = []
    if not isinstance(manifest, Mapping):
        raise BackupError("manifest.json 不是 JSON 对象", "manifest_invalid")
    declared_format = str(manifest.get("format") or "").strip()
    if declared_format and declared_format != BUNDLE_FORMAT:
        raise BackupError("不是 freedeckCY 备份包（format 不匹配）", "manifest_invalid")
    if not declared_format:
        warnings.append("manifest.json 缺少 format 字段，按 freedeckCY 备份包读取")
    version = _safe_int(manifest.get("bundle_version", manifest.get("version")), -1)
    if version < 0:
        raise BackupError("manifest.json 缺少 bundle_version", "manifest_invalid")
    if version > MANIFEST_VERSION:
        raise BackupError(
            f"备份包版本 {version} 高于当前支持的版本 {MANIFEST_VERSION}，请升级插件",
            "version_unsupported",
        )
    if version not in SUPPORTED_MANIFEST_VERSIONS:
        raise BackupError(f"不支持的备份包版本: {version}", "version_unsupported")

    created_at = _safe_int(manifest.get("created_at"), 0)
    if created_at <= 0:
        created_at = _safe_int(manifest.get("generated_at"), 0)
    if created_at <= 0:
        warnings.append("manifest.json 缺少生成时间，已按 0 处理")

    raw_entries = manifest.get("entries")
    if raw_entries is None:
        raw_entries = manifest.get("files")
    synthesized = False
    if raw_entries is None:
        # 兼容极简包：没有 entries 时按 zip 实际内容补全（路径仍逐条安全校验）。
        synthesized = True
        raw_entries = [
            {"path": name, "size": int(info.file_size)}
            for name, info in payload_infos.items()
        ]
        if raw_entries:
            warnings.append("manifest.json 缺少 entries，已按 zip 实际内容补全")
    if not isinstance(raw_entries, (list, tuple)):
        raise BackupError("manifest.json 文件清单格式非法", "manifest_invalid")
    if len(raw_entries) > MAX_ENTRIES:
        raise BackupError(
            f"备份包文件条目数超过上限（{len(raw_entries)} > {MAX_ENTRIES}）",
            "too_many_entries",
        )

    files: List[Dict[str, Any]] = []
    seen_paths: set = set()
    seen_rels: set = set()
    total_bytes = 0
    for raw in raw_entries:
        if not isinstance(raw, Mapping):
            raise BackupError("manifest.json 文件条目格式非法", "manifest_invalid")
        raw_path = raw.get("path")
        if raw_path in (None, ""):
            raw_path = raw.get("rel_path") or raw.get("zip_path")
        zip_name, rel_path = _entry_rel_and_zip_path(raw_path)
        if zip_name == MANIFEST_NAME:
            raise BackupError("manifest 条目不允许指向 manifest.json 自身", "manifest_invalid")
        if zip_name in seen_paths:
            raise BackupError(f"manifest 条目重复: {zip_name!r}", "manifest_invalid")
        if rel_path in seen_rels:
            raise BackupError(f"manifest 目标路径重复: {rel_path!r}", "manifest_invalid")
        seen_paths.add(zip_name)
        seen_rels.add(rel_path)
        mode = str(raw.get("mode") or ("sanitize" if rel_path == _STATE_REL else "copy"))
        if mode not in {"copy", "sanitize"}:
            raise BackupError(f"manifest 条目处理方式未知: {mode!r}", "manifest_invalid")
        info = payload_infos.get(zip_name)
        if info is None:
            raise BackupError(
                f"manifest 与 zip 内容不一致（缺少文件）: {zip_name!r}",
                "manifest_mismatch",
            )
        size = _safe_int(raw.get("size"), -1)
        if size < 0:
            size = int(info.file_size)
        if size > MAX_ENTRY_BYTES:
            raise BackupError(f"单个文件超过上限: {rel_path}", "too_large")
        total_bytes += size
        if total_bytes > MAX_TOTAL_BYTES:
            raise BackupError(f"备份内容总大小超过上限（>{MAX_TOTAL_BYTES} 字节）", "too_large")
        sha256 = str(raw.get("sha256") or "").strip().lower()
        if sha256 and not _HEX64_RE.match(sha256):
            raise BackupError(f"manifest 条目 sha256 格式非法: {rel_path}", "manifest_invalid")
        if int(info.file_size) != size:
            raise BackupError(
                f"manifest 与 zip 内容大小不一致: {zip_name!r}",
                "manifest_mismatch",
            )
        category = str(raw.get("category") or "").strip()
        if not category:
            category = _KNOWN_CATEGORIES.get(rel_path, "extra")
        files.append(
            {
                "path": zip_name,
                "rel_path": rel_path,
                "category": category,
                "mode": mode,
                "size": size,
                "sha256": sha256,
            }
        )

    extra = set(payload_infos) - seen_paths
    if extra:
        names = sorted(extra)[:3]
        raise BackupError(
            "zip 中存在清单未记录的文件: " + ", ".join(repr(name) for name in names),
            "manifest_mismatch",
        )
    declared_count = _safe_int(manifest.get("file_count"), -1)
    if declared_count >= 0 and declared_count != len(files):
        raise BackupError("manifest 文件数与实际内容不一致", "manifest_mismatch")
    declared_total = _safe_int(manifest.get("total_bytes"), -1)
    if declared_total >= 0 and declared_total != total_bytes:
        raise BackupError("manifest 总大小与实际内容不一致", "manifest_mismatch")

    return {
        "version": version,
        "created_at": created_at,
        "files": files,
        "total_bytes": total_bytes,
        "source": manifest.get("source") if isinstance(manifest.get("source"), Mapping) else {},
        "include_cloud_index": bool(manifest.get("include_cloud_index")),
        "include_covers": bool(manifest.get("include_covers")),
        "state_dir_name": str(manifest.get("state_dir_name") or "").strip(),
        "redactions": _coerce_redactions(manifest.get("redactions")),
        "path_hints": _coerce_path_hints(manifest.get("path_hints")),
        "rebuild": _coerce_rebuild_list(manifest.get("rebuild")),
        "excluded": [
            item
            for item in list(manifest.get("excluded") or [])[:MAX_EXCLUDED_IN_MANIFEST]
            if isinstance(item, Mapping)
        ],
        "warnings": warnings
        + _coerce_str_list(manifest.get("warnings"), max(0, MAX_WARNINGS - len(warnings))),
        "redaction_count": max(0, _safe_int(manifest.get("redaction_count"), 0)),
        "raw": dict(manifest),
    }


def _inspect_zip(path: str) -> Dict[str, Any]:
    try:
        zip_size = os.path.getsize(path)
    except OSError as exc:
        raise BackupError(
            f"读取备份包失败: {_display_path(path)} ({exc})", "bundle_not_found"
        ) from exc
    if zip_size > MAX_BUNDLE_BYTES:
        raise BackupError(f"备份包超过大小上限（>{MAX_BUNDLE_BYTES} 字节）", "too_large")
    try:
        archive = zipfile.ZipFile(path, "r")
    except (zipfile.BadZipFile, OSError) as exc:
        raise BackupError(f"不是有效的 zip 备份包: {exc}", "invalid_bundle") from exc
    try:
        try:
            infos = archive.infolist()
        except (zipfile.BadZipFile, OSError) as exc:
            raise BackupError(f"读取备份包目录失败: {exc}", "invalid_bundle") from exc
        if not infos:
            raise BackupError("备份包是空 zip", "invalid_bundle")
        if len(infos) > MAX_ENTRIES + 8:
            raise BackupError(f"备份包条目数超过上限（{len(infos)}）", "too_many_entries")

        payload_infos: Dict[str, zipfile.ZipInfo] = {}
        manifest_info: Optional[zipfile.ZipInfo] = None
        total_uncompressed = 0
        for info in infos:
            normalized = _validate_zip_name(info.filename)
            if _entry_is_symlink(info):
                raise BackupError(f"备份包含符号链接条目，已拒绝: {normalized!r}", "zip_symlink")
            if _entry_is_special(info):
                raise BackupError(
                    f"备份包含特殊文件类型条目: {normalized!r}", "unsupported_entry"
                )
            if int(info.flag_bits) & 0x1:
                raise BackupError("不支持加密的备份包", "zip_encrypted")
            if info.is_dir():
                continue
            if normalized == MANIFEST_NAME:
                if manifest_info is not None:
                    raise BackupError("备份包含重复的 manifest.json", "manifest_invalid")
                manifest_info = info
                continue
            if info.file_size > MAX_ENTRY_BYTES:
                raise BackupError(f"备份包内单文件超过上限: {normalized!r}", "too_large")
            total_uncompressed += int(info.file_size)
            if total_uncompressed > MAX_TOTAL_BYTES:
                raise BackupError("备份包解压后总大小超过上限", "too_large")
            if normalized in payload_infos:
                raise BackupError(f"备份包含重复条目: {normalized!r}", "invalid_bundle")
            payload_infos[normalized] = info

        if manifest_info is None:
            raise BackupError("备份包缺少 manifest.json", "manifest_missing")
        if int(manifest_info.file_size) > MAX_MANIFEST_BYTES:
            raise BackupError("manifest.json 超过大小上限", "too_large")
        try:
            manifest_bytes = archive.read(manifest_info)
        except (zipfile.BadZipFile, RuntimeError, OSError) as exc:
            raise BackupError(f"读取 manifest.json 失败: {exc}", "invalid_bundle") from exc
        try:
            manifest = json.loads(manifest_bytes.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise BackupError(f"manifest.json 无法解析: {exc}", "manifest_invalid") from exc

        validated = _validate_manifest(manifest, payload_infos)
        categories: Dict[str, Dict[str, int]] = {}
        for file in validated["files"]:
            bucket = categories.setdefault(file["category"], {"count": 0, "bytes": 0})
            bucket["count"] += 1
            bucket["bytes"] += int(file["size"])
        result: Dict[str, Any] = {
            "ok": True,
            "format": BUNDLE_FORMAT,
            "bundle_version": validated["version"],
            "manifest_version": validated["version"],
            "version": validated["version"],
            "created_at": validated["created_at"],
            "generated_at": validated["created_at"],
            "created_at_text": _iso_time(validated["created_at"]),
            "source": dict(validated["source"]),
            "source_device": dict(validated["source"]),
            "state_dir_name": validated["state_dir_name"],
            "include_cloud_index": validated["include_cloud_index"],
            "include_covers": validated["include_covers"],
            "files": validated["files"],
            "entries": validated["files"],
            "file_count": len(validated["files"]),
            "total_files": len(validated["files"]),
            "total_bytes": validated["total_bytes"],
            "total_size": validated["total_bytes"],
            "categories": categories,
            "redactions": validated["redactions"],
            "redaction_count": validated["redaction_count"],
            "path_hints": validated["path_hints"],
            "rebuild": validated["rebuild"],
            "rebuild_paths": [item["rel_path"] for item in validated["rebuild"]],
            "excluded": validated["excluded"],
            "excluded_paths": [
                str(item.get("rel_path") or "") for item in validated["excluded"]
            ],
            "warnings": validated["warnings"],
            "manifest": dict(manifest),
            "zip_path": path,
            "display_path": _display_path(path),
            "zip_size": zip_size,
        }
        return result
    finally:
        try:
            archive.close()
        except Exception:
            pass


def inspect_bundle(zip_path: Any) -> Dict[str, Any]:
    """读取备份包的 manifest/版本/文件清单/大小，不读取也不执行包内状态内容。

    损坏包、路径穿越/绝对路径/符号链接条目、版本过新、清单与实际内容不一致等
    情况都会抛 :class:`BackupError`。
    """
    path = _resolve_bundle_path(zip_path)
    if os.path.islink(path):
        raise BackupError("备份包路径不能是符号链接", "unsafe_bundle")
    if not os.path.exists(path):
        raise BackupError(f"备份包不存在: {_display_path(path)}", "bundle_not_found")
    if not os.path.isfile(path):
        raise BackupError(f"备份包不是普通文件: {_display_path(path)}", "invalid_bundle")
    return _inspect_zip(path)


def _coerce_inspect(bundle: Any) -> Dict[str, Any]:
    if isinstance(bundle, Mapping):
        if bundle.get("ok") is False:
            raise BackupError(
                str(bundle.get("error") or "备份包不可用"),
                str(bundle.get("code") or "invalid_bundle"),
            )
        candidate = (
            bundle.get("zip_path")
            or bundle.get("bundle_path")
            or bundle.get("bundle")
            or bundle.get("path")
        )
        if not candidate:
            raise BackupError(
                "bundle 参数无效：字典中缺少 zip_path/bundle_path", "invalid_bundle"
            )
        return inspect_bundle(candidate)
    if isinstance(bundle, (str, os.PathLike)):
        return inspect_bundle(bundle)
    raise BackupError("bundle 参数必须是 zip 路径或 inspect_bundle() 结果", "invalid_bundle")


# ---------------------------------------------------------------------------
# 路径重映射
# ---------------------------------------------------------------------------


def _normalize_mapping_path(value: Any, label: str) -> str:
    text = _as_path_str(value)
    if not text:
        raise BackupError(f"{label} 不能为空", "invalid_path_map")
    expanded = os.path.expanduser(text)
    if not os.path.isabs(expanded):
        raise BackupError(f"{label} 必须是绝对路径: {text!r}", "invalid_path_map")
    return os.path.normpath(expanded)


def _normalize_path_map(path_map: Any) -> Dict[str, str]:
    if path_map in (None, "", {}):
        return {}
    if not isinstance(path_map, Mapping):
        raise BackupError("path_map 必须是 旧路径 -> 新路径 的字典", "invalid_path_map")
    normalized: Dict[str, str] = {}
    for raw_old, raw_new in path_map.items():
        old = _normalize_mapping_path(raw_old, "path_map 旧路径")
        new = _normalize_mapping_path(raw_new, "path_map 新路径")
        if old in normalized:
            raise BackupError(f"path_map 存在重复旧路径: {old!r}", "invalid_path_map")
        normalized[old] = new
    return normalized


def _join_remapped(new_root: str, tail: str) -> str:
    if not tail:
        return new_root
    if new_root == "/":
        return "/" + tail
    return new_root.rstrip("/") + "/" + tail


def _apply_path_map(value: str, path_map: Mapping[str, str]) -> Optional[str]:
    """按最长前缀把旧绝对路径映射到新绝对路径；未命中返回 ``None``。"""
    if not path_map or not isinstance(value, str) or not value:
        return None
    for old in sorted(path_map, key=len, reverse=True):
        new_root = path_map[old]
        old_clean = old.rstrip("/") or "/"
        if value == old_clean:
            return new_root
        prefix = "/" if old_clean == "/" else old_clean + "/"
        if value.startswith(prefix):
            return _join_remapped(new_root, value[len(prefix):])
    return None


def _remap_state_data(
    data: Any,
    path_map: Mapping[str, str],
) -> Tuple[Any, List[Dict[str, str]]]:
    """递归重写状态数据里的绝对路径，返回 (新数据, 实际变化列表)。"""
    changes: List[Dict[str, str]] = []
    seen: set = set()

    def walk(node: Any) -> Any:
        if isinstance(node, str):
            mapped = _apply_path_map(node, path_map)
            if mapped is None or mapped == node:
                return node
            key = (node, mapped)
            if key not in seen and len(changes) < MAX_PATH_HINTS:
                seen.add(key)
                changes.append({"from": _display_path(node), "to": _display_path(mapped)})
            return mapped
        if isinstance(node, Mapping):
            return {key: walk(value) for key, value in node.items()}
        if isinstance(node, (list, tuple)):
            return [walk(item) for item in node]
        return node

    return walk(data), changes


def _mapping_overlaps(path_map: Mapping[str, str]) -> bool:
    keys = sorted(path_map, key=len)
    for index, short in enumerate(keys):
        short_clean = short.rstrip("/") or "/"
        for longer in keys[index + 1:]:
            if short_clean == "/" or longer.startswith(short_clean + "/"):
                return True
    return False


# ---------------------------------------------------------------------------
# 恢复计划
# ---------------------------------------------------------------------------


def _target_status(target_root: str, rel_path: str) -> Tuple[str, str]:
    """返回 ``(状态, 原因)``；状态为 ``new`` / ``existing`` / ``reject``。"""
    parts = rel_path.split("/")
    current = target_root
    for part in parts[:-1]:
        current = os.path.join(current, part)
        if os.path.islink(current):
            return "reject", f"目标目录包含符号链接: {_display_path(current)}"
        if os.path.lexists(current) and not os.path.isdir(current):
            return "reject", f"目标路径被非目录占用: {_display_path(current)}"
    final = os.path.join(current, parts[-1])
    if os.path.islink(final):
        return "reject", f"目标文件是符号链接，拒绝覆盖: {_display_path(final)}"
    if os.path.lexists(final):
        if not os.path.isfile(final):
            return "reject", f"目标路径不是普通文件: {_display_path(final)}"
        return "existing", ""
    return "new", ""


def _target_path(target_root: str, rel_path: str) -> str:
    return os.path.join(target_root, *rel_path.split("/"))


def build_restore_plan(
    bundle: Any,
    target_state_dir: Any,
    *,
    path_map: Optional[Mapping[str, Any]] = None,
    overwrite: bool = False,
) -> Dict[str, Any]:
    """根据备份包与目标目录生成恢复计划。

    - 校验包结构/清单（委托 :func:`inspect_bundle`），不读取包内状态内容；
    - ``path_map``：``{旧绝对路径: 新绝对路径}``，按最长前缀重写状态里的路径；
    - ``overwrite=False`` 时目标已存在的文件列为冲突并跳过，``True`` 时覆盖；
    - 目标目录里出现符号链接/非目录占用等不安全情况会标记 ``reject`` 动作，
      实际 :func:`restore_bundle` 会拒绝执行；
    - 返回 ``rebuild``（需要重建的文件，例如目录缓存/封面缓存/社区设备 ID）。
    """
    inspected = _coerce_inspect(bundle)
    target_root = _resolve_target_dir(target_state_dir)
    mapping = _normalize_path_map(path_map)
    overwrite = bool(overwrite)

    actions: List[Dict[str, Any]] = []
    conflicts: List[Dict[str, Any]] = []
    new_files = 0
    overwrite_files = 0
    skipped_files = 0
    rejected_files = 0

    for file in inspected["files"]:
        rel_path = _safe_rel_path(file["rel_path"])
        target_path = _target_path(target_root, rel_path)
        status, reason = _target_status(target_root, rel_path)
        action: Dict[str, Any] = {
            "rel_path": rel_path,
            "path": target_path,
            "display_path": _display_path(target_path),
            "category": file.get("category", "extra"),
            "mode": file.get("mode", "copy"),
            "size": int(file.get("size", 0)),
            "sha256": file.get("sha256", ""),
        }
        if status == "reject":
            action["action"] = "reject"
            action["reason"] = reason
            rejected_files += 1
            conflicts.append(
                {
                    "rel_path": rel_path,
                    "path": target_path,
                    "reason": reason,
                    "resolution": "reject",
                }
            )
        elif status == "existing":
            conflicts.append(
                {
                    "rel_path": rel_path,
                    "path": target_path,
                    "reason": "目标文件已存在",
                    "resolution": "overwrite" if overwrite else "skip",
                }
            )
            if overwrite:
                action["action"] = "write"
                action["status"] = "overwrite"
                overwrite_files += 1
            else:
                action["action"] = "skip"
                action["reason"] = "目标文件已存在且未开启覆盖"
                skipped_files += 1
        else:
            action["action"] = "write"
            action["status"] = "new"
            new_files += 1
        actions.append(action)

    path_changes: List[Dict[str, str]] = []
    unmapped_paths: List[Dict[str, str]] = []
    for hint in inspected.get("path_hints") or []:
        old_value = str(hint.get("path") or "")
        json_path = str(hint.get("json_path") or "")
        if not old_value:
            continue
        mapped = _apply_path_map(old_value, mapping)
        if mapped is not None and mapped != old_value:
            path_changes.append(
                {
                    "json_path": json_path,
                    "from": old_value,
                    "to": mapped,
                    "display_from": _display_path(old_value),
                    "display_to": _display_path(mapped),
                }
            )
        elif _looks_like_absolute_path(old_value):
            unmapped_paths.append(
                {
                    "json_path": json_path,
                    "path": old_value,
                    "display_path": _display_path(old_value),
                    "reason": "未在 path_map 中匹配",
                }
            )

    warnings: List[str] = []
    if rejected_files:
        _warn(
            warnings,
            f"目标目录有 {rejected_files} 个路径无法安全覆盖（符号链接/非目录占用），恢复会被拒绝",
        )
    if skipped_files:
        _warn(
            warnings,
            f"目标目录已有 {skipped_files} 个同名文件，默认不覆盖（可设置 overwrite=True）",
        )
    if unmapped_paths:
        _warn(
            warnings,
            f"{len(unmapped_paths)} 个绝对路径未映射到新设备路径（可用 path_map 指定）",
        )
    if _mapping_overlaps(mapping):
        _warn(warnings, "path_map 存在前缀重叠，已按最长前缀优先匹配")
    if not inspected.get("include_cloud_index"):
        _warn(warnings, "备份包不含云存档索引，恢复后需要重新上传/同步")
    if not inspected.get("include_covers"):
        _warn(warnings, "备份包不含封面缓存元数据，恢复后按需重建")

    rebuild_targets: List[Dict[str, str]] = []
    for item in inspected.get("rebuild") or []:
        rel_path = str(item.get("rel_path") or "").strip()
        reason = str(item.get("reason") or "").strip()
        target_path = _target_path(target_root, rel_path) if rel_path else ""
        rebuild_targets.append(
            {
                "rel_path": rel_path,
                "reason": reason,
                "path": target_path,
                "display_path": _display_path(target_path),
            }
        )

    plan: Dict[str, Any] = {
        "ok": True,
        "format": BUNDLE_FORMAT,
        "bundle_version": inspected.get("bundle_version", MANIFEST_VERSION),
        "manifest_version": inspected.get("manifest_version", MANIFEST_VERSION),
        "created_at": inspected.get("created_at", 0),
        "created_at_text": inspected.get("created_at_text", ""),
        "bundle_path": inspected.get("zip_path", ""),
        "display_bundle_path": inspected.get("display_path", ""),
        "target_state_dir": target_root,
        "display_target_dir": _display_path(target_root),
        "overwrite": overwrite,
        "path_map": dict(mapping),
        "actions": actions,
        "conflicts": conflicts,
        "conflict_paths": [item["rel_path"] for item in conflicts],
        "rebuild": rebuild_targets,
        "rebuild_required": rebuild_targets,
        "rebuild_paths": [item["rel_path"] for item in rebuild_targets],
        "path_changes": path_changes,
        "unmapped_paths": unmapped_paths,
        "file_count": len(actions),
        "new_files": new_files,
        "overwrite_files": overwrite_files,
        "skipped_files": skipped_files,
        "rejected_files": rejected_files,
        "total_bytes": sum(
            int(action.get("size", 0)) for action in actions if action.get("action") == "write"
        ),
        "warnings": warnings,
        "supported": not rejected_files,
    }
    return plan


# ---------------------------------------------------------------------------
# 恢复：安全写入
# ---------------------------------------------------------------------------


def _ensure_parent_dirs(
    target_root: str,
    rel_path: str,
    created_dirs: List[str],
) -> str:
    """逐级创建目标父目录（0700），拒绝符号链接/非目录占用。"""
    parts = rel_path.split("/")
    current = target_root
    for part in parts[:-1]:
        current = os.path.join(current, part)
        if os.path.islink(current):
            raise BackupError(f"目标目录包含符号链接: {_display_path(current)}", "unsafe_target")
        if os.path.lexists(current):
            if not os.path.isdir(current):
                raise BackupError(
                    f"目标路径被非目录占用: {_display_path(current)}", "unsafe_target"
                )
        else:
            try:
                os.mkdir(current, 0o700)
            except OSError as exc:
                raise BackupError(
                    f"创建目录失败: {_display_path(current)} ({exc})", "restore_failed"
                ) from exc
            created_dirs.append(current)
    return current


def _ensure_target_root(target_root: str, created_dirs: List[str]) -> None:
    if os.path.islink(target_root):
        raise BackupError("目标状态目录不能是符号链接", "unsafe_target")
    if os.path.isdir(target_root):
        return
    # 记录本次新创建的每一级目录（从上到下），失败回滚时反向清理空目录。
    missing: List[str] = []
    cursor = target_root
    while cursor and not os.path.exists(cursor):
        missing.append(cursor)
        next_cursor = os.path.dirname(cursor)
        if next_cursor == cursor:
            break
        cursor = next_cursor
    try:
        os.makedirs(target_root, mode=0o700, exist_ok=True)
    except OSError as exc:
        raise BackupError(
            f"创建目标状态目录失败: {_display_path(target_root)} ({exc})", "restore_failed"
        ) from exc
    created_dirs.extend(path for path in reversed(missing) if os.path.isdir(path))


def _atomic_write(path: str, data: bytes, *, mode: int = 0o600) -> None:
    directory = os.path.dirname(path) or "."
    fd, temp_path = tempfile.mkstemp(prefix=".freedeckcy-restore-", suffix=".tmp", dir=directory)
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        os.chmod(temp_path, mode)
        os.replace(temp_path, path)
    except BaseException:
        try:
            os.unlink(temp_path)
        except OSError:
            pass
        raise


def _rollback_writes(
    written: Sequence[Mapping[str, Any]],
    created_dirs: Sequence[str],
) -> int:
    """最小化回滚：恢复被覆盖文件、删除新建文件、清理新建空目录。"""
    rolled_back = 0
    for record in reversed(list(written)):
        path = str(record.get("path") or "")
        if not path:
            continue
        try:
            old = record.get("old")
            if isinstance(old, Mapping) and old.get("bytes") is not None:
                _atomic_write(path, bytes(old["bytes"]), mode=int(old.get("mode") or 0o600))
            else:
                try:
                    os.unlink(path)
                except FileNotFoundError:
                    pass
            rolled_back += 1
        except Exception:
            pass
    for directory in reversed(list(created_dirs)):
        try:
            os.rmdir(directory)
        except OSError:
            pass
    return rolled_back


def _restore_state_bytes(
    payload: bytes,
    mapping: Mapping[str, str],
) -> Tuple[bytes, List[Dict[str, str]]]:
    """恢复 state.json：解析净化后的 JSON，按 path_map 重写绝对路径后重新序列化。"""
    try:
        data = json.loads(payload.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise BackupError(f"备份包内 state.json 无法解析: {exc}", "manifest_mismatch") from exc
    if not isinstance(data, Mapping):
        raise BackupError("备份包内 state.json 顶层不是 JSON 对象", "manifest_mismatch")
    if not mapping:
        return payload, []
    remapped, changes = _remap_state_data(data, mapping)
    return _json_bytes(remapped), changes


def _prepare_restore_payloads(
    inspected: Mapping[str, Any],
    *,
    target_root: str,
    overwrite: bool,
    mapping: Mapping[str, str],
) -> Dict[str, Any]:
    """读取并校验包内所有待恢复内容，返回 ``to_write`` / ``skipped`` / 变化信息。"""
    zip_path = str(inspected.get("zip_path") or "")
    files_by_rel = {file["rel_path"]: file for file in inspected["files"]}
    to_write: List[Dict[str, Any]] = []
    skipped: List[Dict[str, Any]] = []
    remap_changes: List[Dict[str, str]] = []
    total_payload = 0

    try:
        archive = zipfile.ZipFile(zip_path, "r")
    except (zipfile.BadZipFile, OSError) as exc:
        raise BackupError(f"打开备份包失败: {exc}", "invalid_bundle") from exc
    try:
        infos = {info.filename: info for info in archive.infolist() if not info.is_dir()}
        for rel_path, file in files_by_rel.items():
            status, reason = _target_status(target_root, rel_path)
            if status == "reject":
                raise BackupError(reason, "unsafe_target")
            if status == "existing" and not overwrite:
                skipped.append(
                    {
                        "action": "skip",
                        "rel_path": rel_path,
                        "reason": "目标文件已存在且未开启覆盖",
                        "size": int(file.get("size", 0)),
                    }
                )
                continue
            zip_name = str(file["path"])
            info = infos.get(zip_name)
            if info is None:
                raise BackupError(f"zip 内容与清单不一致: {zip_name!r}", "manifest_mismatch")
            expected_size = int(file.get("size", 0))
            if int(info.file_size) != expected_size:
                raise BackupError(f"备份文件大小不一致: {rel_path}", "manifest_mismatch")
            try:
                payload = archive.read(info)
            except (zipfile.BadZipFile, RuntimeError, OSError) as exc:
                raise BackupError(f"读取备份文件失败: {rel_path} ({exc})", "invalid_bundle") from exc
            if len(payload) != expected_size:
                raise BackupError(f"备份文件大小不一致: {rel_path}", "manifest_mismatch")
            expected_sha = str(file.get("sha256") or "").strip().lower()
            if expected_sha and _sha256_bytes(payload) != expected_sha:
                raise BackupError(
                    f"备份文件校验失败（可能已损坏或被篡改）: {rel_path}",
                    "hash_mismatch",
                )
            data = payload
            if file.get("mode") == "sanitize":
                data, changes = _restore_state_bytes(payload, mapping)
                for change in changes:
                    if change not in remap_changes and len(remap_changes) < MAX_PATH_HINTS:
                        remap_changes.append(change)
            total_payload += len(data)
            if total_payload > MAX_TOTAL_BYTES:
                raise BackupError("恢复数据总大小超过上限", "too_large")
            to_write.append(
                {
                    "rel_path": rel_path,
                    "category": file.get("category", "extra"),
                    "mode": file.get("mode", "copy"),
                    "data": data,
                    "size": len(data),
                }
            )
    finally:
        try:
            archive.close()
        except Exception:
            pass
    return {
        "to_write": to_write,
        "skipped": skipped,
        "remap_changes": remap_changes,
        "total_bytes": total_payload,
    }


def restore_bundle(
    bundle: Any,
    target_state_dir: Any,
    plan: Mapping[str, Any],
    *,
    dry_run: bool = False,
) -> Dict[str, Any]:
    """按恢复计划安全写入目标状态目录。

    - 重新校验备份包（不信任旧计划里的路径），所有检查通过后才落盘；
    - 拒绝绝对路径/``..``/符号链接条目；目标侧出现符号链接或非目录占用直接拒绝；
    - 写入前先完整读取并校验 sha256，坏包不会造成“写了一半”；
    - 写入使用临时文件 + ``os.replace``；中途失败会回滚已写文件（最小化影响）；
    - ``dry_run=True`` 只返回将要执行的动作，不创建任何目录/文件。
    """
    inspected = _coerce_inspect(bundle)
    if not isinstance(plan, Mapping):
        raise BackupError("plan 必须是 build_restore_plan() 的返回值", "invalid_plan")
    target_root = _resolve_target_dir(target_state_dir)
    plan_target = _as_path_str(plan.get("target_state_dir"))
    if plan_target:
        normalized_plan_target = os.path.normpath(os.path.abspath(os.path.expanduser(plan_target)))
        if normalized_plan_target != target_root:
            raise BackupError("恢复计划的目标目录与参数不一致，请重新生成计划", "plan_mismatch")
    plan_bundle = _as_path_str(plan.get("bundle_path") or plan.get("zip_path"))
    if plan_bundle:
        if os.path.realpath(
            os.path.abspath(os.path.expanduser(plan_bundle))
        ) != os.path.realpath(inspected["zip_path"]):
            raise BackupError("恢复计划的备份包与参数不一致，请重新生成计划", "plan_mismatch")

    overwrite = bool(plan.get("overwrite"))
    mapping = _normalize_path_map(plan.get("path_map") or {})
    files_by_rel = {file["rel_path"]: file for file in inspected["files"]}
    raw_actions = plan.get("actions")
    if not isinstance(raw_actions, (list, tuple)):
        raise BackupError("恢复计划缺少 actions", "invalid_plan")
    seen: set = set()
    reject_reasons: List[str] = []
    for raw in raw_actions:
        if not isinstance(raw, Mapping):
            raise BackupError("恢复计划包含非法动作", "invalid_plan")
        rel_path = _safe_rel_path(raw.get("rel_path"))
        if rel_path in seen:
            raise BackupError(f"恢复计划动作重复: {rel_path}", "invalid_plan")
        if rel_path not in files_by_rel:
            raise BackupError(f"恢复计划包含备份包中不存在的文件: {rel_path}", "plan_mismatch")
        seen.add(rel_path)
        action = str(raw.get("action") or "write")
        if action not in {"write", "skip", "reject"}:
            raise BackupError(f"恢复计划动作未知: {action!r}", "invalid_plan")
        if action == "reject":
            reject_reasons.append(str(raw.get("reason") or f"目标路径不安全: {rel_path}"))
    missing = set(files_by_rel) - seen
    if missing:
        raise BackupError(f"恢复计划缺少 {len(missing)} 个文件动作，请重新生成", "plan_mismatch")
    if reject_reasons:
        raise BackupError(
            "目标目录存在无法安全覆盖的路径: " + "；".join(reject_reasons[:3]),
            "unsafe_target",
        )

    prepared = _prepare_restore_payloads(
        inspected,
        target_root=target_root,
        overwrite=overwrite,
        mapping=mapping,
    )
    to_write: List[Dict[str, Any]] = prepared["to_write"]
    skipped: List[Dict[str, Any]] = prepared["skipped"]

    if dry_run:
        actions = []
        for item in to_write:
            target_path = _target_path(target_root, item["rel_path"])
            exists = os.path.lexists(target_path)
            actions.append(
                {
                    "action": "write",
                    "status": "overwrite" if exists else "new",
                    "rel_path": item["rel_path"],
                    "path": target_path,
                    "display_path": _display_path(target_path),
                    "category": item["category"],
                    "mode": item["mode"],
                    "size": int(item["size"]),
                }
            )
        for item in skipped:
            actions.append(dict(item))
        return {
            "ok": True,
            "dry_run": True,
            "target_state_dir": target_root,
            "display_target_dir": _display_path(target_root),
            "bundle_path": inspected.get("zip_path", ""),
            "bundle_version": inspected.get("bundle_version", MANIFEST_VERSION),
            "created_at": inspected.get("created_at", 0),
            "overwrite": overwrite,
            "path_map": dict(mapping),
            "actions": actions,
            "would_restore_files": len(to_write),
            "would_write_bytes": prepared["total_bytes"],
            "skipped_files": len(skipped),
            "created_files": sum(1 for action in actions if action.get("status") == "new"),
            "overwritten_files": sum(
                1 for action in actions if action.get("status") == "overwrite"
            ),
            "restored_files": 0,
            "total_bytes": 0,
            "path_changes": list(prepared["remap_changes"]),
            "rebuild_required": list(
                plan.get("rebuild_required") or inspected.get("rebuild") or []
            ),
            "warnings": ["dry_run：未写入任何文件"] + list(inspected.get("warnings") or []),
        }

    written: List[Dict[str, Any]] = []
    created_dirs: List[str] = []
    rollback_bytes = 0
    try:
        _ensure_target_root(target_root, created_dirs)
        for item in to_write:
            rel_path = item["rel_path"]
            parent = _ensure_parent_dirs(target_root, rel_path, created_dirs)
            target_path = os.path.join(parent, rel_path.split("/")[-1])
            if os.path.islink(target_path):
                raise BackupError(
                    f"目标文件是符号链接，拒绝覆盖: {_display_path(target_path)}",
                    "unsafe_target",
                )
            old_record: Optional[Dict[str, Any]] = None
            if os.path.lexists(target_path):
                if not os.path.isfile(target_path):
                    raise BackupError(
                        f"目标路径不是普通文件: {_display_path(target_path)}",
                        "unsafe_target",
                    )
                old_raw = _read_regular_file(target_path, MAX_ENTRY_BYTES, what="目标文件")
                rollback_bytes += len(old_raw)
                if rollback_bytes > MAX_ROLLBACK_BYTES:
                    raise BackupError("目标已有文件过大，无法安全回滚，已中止", "restore_failed")
                try:
                    old_mode = stat.S_IMODE(os.stat(target_path, follow_symlinks=False).st_mode)
                except OSError:
                    old_mode = 0o600
                old_record = {"bytes": old_raw, "mode": old_mode}
            _atomic_write(target_path, item["data"], mode=0o600)
            written.append(
                {
                    "path": target_path,
                    "rel_path": rel_path,
                    "old": old_record,
                    "created": old_record is None,
                }
            )
    except BackupError as exc:
        rolled = _rollback_writes(written, created_dirs)
        raise BackupError(
            f"{exc.message}；已回滚 {rolled} 个文件",
            exc.code,
            {"rollback": rolled},
        ) from exc
    except BaseException as exc:  # noqa: BLE001 - 任何异常都要尽量回滚
        rolled = _rollback_writes(written, created_dirs)
        raise BackupError(
            f"恢复失败: {exc}；已回滚 {rolled} 个文件",
            "restore_failed",
            {"rollback": rolled},
        ) from exc

    actions_out: List[Dict[str, Any]] = []
    for record in written:
        path = str(record["path"])
        rel_path = str(record["rel_path"])
        actions_out.append(
            {
                "action": "write",
                "status": "new" if record.get("created") else "overwrite",
                "rel_path": rel_path,
                "path": path,
                "display_path": _display_path(path),
            }
        )
    for item in skipped:
        actions_out.append(dict(item))

    return {
        "ok": True,
        "dry_run": False,
        "target_state_dir": target_root,
        "display_target_dir": _display_path(target_root),
        "bundle_path": inspected.get("zip_path", ""),
        "bundle_version": inspected.get("bundle_version", MANIFEST_VERSION),
        "created_at": inspected.get("created_at", 0),
        "overwrite": overwrite,
        "path_map": dict(mapping),
        "actions": actions_out,
        "restored_files": len(written),
        "created_files": sum(1 for record in written if record.get("created")),
        "overwritten_files": sum(1 for record in written if not record.get("created")),
        "skipped_files": len(skipped),
        "total_bytes": sum(int(item["size"]) for item in to_write),
        "path_changes": list(prepared["remap_changes"]),
        "rebuild_required": list(plan.get("rebuild_required") or inspected.get("rebuild") or []),
        "warnings": list(inspected.get("warnings") or []),
    }
