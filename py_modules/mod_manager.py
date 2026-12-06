"""本地游戏 Mod 管理核心（纯 stdlib、可单元测试）。

本模块负责「本地游戏 Mod 管理器」的纯文件系统核心逻辑：

- ``inspect_source``：扫描用户选择的 Mod 源目录，做路径/符号链接/数量/体积安全校验；
- ``install_from_directory``：把源目录复制进受管目录并生成 ``manifest.json``；
- 启停 / 优先级 / 冲突检测 / 原文件备份 / 还原；
- Profile（启用组合）的保存、应用、删除；
- 卸载与恢复原版。

存储全部由调用方传入的 ``mods_root`` 派生（生产为 ``<DECKY_SEND_DIR>/mod_manager``）::

    mods_root/<game_id>/
      mods/<mod_id>/manifest.json
      mods/<mod_id>/files/...     # 安装时复制的源文件（不会被修改）
      originals/<relative>        # 首次覆盖前的原文件备份（只备份一次）
      profiles.json               # 启用组合
      state.json                  # 上次部署的文件哈希（用于游戏更新冲突检测）

manifest::

    {
      "id": "...", "name": "...", "version": "...", "game_id": "...",
      "enabled": true, "priority": 100, "created_at": 1700000000.0,
      "files": [{"path": "a/b.txt", "size_bytes": 12, "sha256": "..."}],
      "source": "/path/to/source",
    }

profiles.json::

    {"version": 1, "active_profile": "默认可选", "profiles": {
        "name": {"mod_ids": ["..."], "updated_at": 1700000000.0}}}

state.json（实现细节，不是外部契约）::

    {"version": 1, "updated_at": ..., "files": {
        "a/b.txt": {"sha256": "...", "size_bytes": 12,
                    "mod_id": "...", "deployed_at": ...}}}

部署规则
--------
- 仅 ``enabled`` 的 Mod 参与部署，按 ``priority`` 降序（数值越大越优先），
  同优先级按 ``created_at`` 升序，再按 ``id`` 稳定排序；
- 同一目标文件被多个 Mod 覆盖时高优先级胜出（``detect_conflicts`` 报告 overlap 冲突）；
- 首次覆盖某个已存在的目标文件前，把原文件复制到 ``originals/<relative>``，只备份一次；
- 禁用 / 卸载 / 恢复原版时按「当前启用集合」重新计算：没有其它 Mod 接管的文件
  从 ``originals`` 还原（原本不存在于游戏目录的文件则删除），被其它 Mod 接管的
  则写入新的胜者内容；
- 目标文件内容与「上次部署哈希」不一致（例如游戏更新改写了文件）时，不静默覆盖，
  记为 ``game_updated`` 冲突并跳过写入，由调用方决定后续处理；
- 所有写入都走临时文件 + ``os.replace``；拒绝符号链接与越界路径；
- 不执行任何 Mod 文件、不下载、不调用外部工具，只做本地文件系统操作。

本模块不 import ``config`` / ``decky``，可在任意 Python 3.10+ 环境独立测试。
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import shutil
import stat
import tempfile
import threading
import time
import unicodedata
from typing import Any, Dict, Iterable, List, Optional, Tuple

logger = logging.getLogger("freedeckcy.mod_manager")
if not logger.handlers:  # 库代码不配置全局日志，避免污染 Decky 日志
    logger.addHandler(logging.NullHandler())

__all__ = [
    "inspect_source",
    "install_from_directory",
    "list_mods",
    "set_enabled",
    "set_priority",
    "uninstall_mod",
    "restore_vanilla",
    "list_profiles",
    "create_profile",
    "apply_profile",
    "delete_profile",
    "detect_conflicts",
]

# ---------------------------------------------------------------------------
# 常量
# ---------------------------------------------------------------------------

MAX_FILES = 5000
"""单次安装允许的最大文件数。"""

MAX_TOTAL_BYTES = 2 * 1024 ** 3
"""单次安装允许的最大总字节数（2 GiB）。"""

MAX_GAME_ID = 128
MAX_MOD_ID = 96
MAX_PROFILE_NAME = 64
MAX_NAME = 200
MAX_VERSION = 64
MAX_SOURCE = 4096
MAX_PRIORITY = 1_000_000
DEFAULT_PRIORITY = 100

MANIFEST_NAME = "manifest.json"
PROFILES_NAME = "profiles.json"
STATE_NAME = "state.json"
MODS_DIR = "mods"
FILES_DIR = "files"
ORIGINALS_DIR = "originals"

PROFILES_VERSION = 1
STATE_VERSION = 1

_CHUNK_SIZE = 1024 * 1024
_TMP_PREFIX = ".modtmp-"
_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
_CONTROL_RE = re.compile(r"[\x00-\x1f\x7f]")
_SLUG_STRIP_RE = re.compile(r"[^a-z0-9]+")

# 进程内可重入锁：保证同一进程里读-改-写 manifest/profiles/state 不会互相覆盖。
# 跨进程并发不在本模块职责内（Decky 插件为单进程）。
_LOCK = threading.RLock()


# ---------------------------------------------------------------------------
# 通用校验 / 小工具
# ---------------------------------------------------------------------------


def _as_text(value: Any) -> str:
    """把 PathLike / str 统一成 str；None 等非法输入返回空串。"""
    if isinstance(value, os.PathLike):
        try:
            value = os.fspath(value)
        except TypeError:
            return ""
    if not isinstance(value, str):
        return ""
    return value


def _short_text(value: Any, limit: int) -> str:
    """清理控制字符并截断的展示文本。"""
    text = _as_text(value)
    if not text:
        return ""
    text = _CONTROL_RE.sub(" ", text).strip()
    if len(text) > limit:
        text = text[:limit].rstrip()
    return text


def _validate_component(value: Any, label: str, max_length: int) -> str:
    """校验单一目录名（game_id / mod_id / profile name）。

    只允许单层名字：拒绝空串、``.``/``..``、路径分隔符、盘符冒号、控制字符。
    """
    text = _as_text(value).strip()
    if not text:
        raise ValueError(f"{label} 不能为空")
    if len(text) > max_length:
        raise ValueError(f"{label} 过长（最多 {max_length} 字符）")
    if text in (".", ".."):
        raise ValueError(f"{label} 非法: {text!r}")
    if "/" in text or "\\" in text or ":" in text:
        raise ValueError(f"{label} 不允许包含路径分隔符: {text!r}")
    if _CONTROL_RE.search(text):
        raise ValueError(f"{label} 包含控制字符")
    return text


def _validate_game_id(game_id: Any) -> str:
    return _validate_component(game_id, "game_id", MAX_GAME_ID)


def _validate_mod_id(mod_id: Any) -> str:
    return _validate_component(mod_id, "mod_id", MAX_MOD_ID)


def _validate_profile_name(name: Any) -> str:
    return _validate_component(name, "profile name", MAX_PROFILE_NAME)


def _normalize_relpath(value: Any) -> str:
    """校验并规范化 manifest / 源目录里的相对路径（统一用 ``/``）。

    拒绝：空路径、绝对路径、``..``、``.``、空段、反斜杠（Windows 分隔符 /
    转义风险）、NUL 与控制字符、Windows 盘符。
    """
    text = _as_text(value)
    if not text:
        raise ValueError("路径不能为空")
    if "\x00" in text:
        raise ValueError("路径包含 NUL")
    if "\\" in text:
        raise ValueError(f"路径不允许包含反斜杠: {text!r}")
    if text.startswith("/"):
        raise ValueError(f"不允许绝对路径: {text!r}")
    if len(text) >= 2 and text[1] == ":":
        raise ValueError(f"不允许盘符路径: {text!r}")
    parts = text.split("/")
    if any(part in ("", ".", "..") for part in parts):
        raise ValueError(f"不允许越界路径: {text!r}")
    if _CONTROL_RE.search(text):
        raise ValueError("路径包含控制字符")
    return "/".join(parts)


def _normalize_priority(value: Any) -> int:
    if isinstance(value, bool):
        value = int(value)
    try:
        priority = int(value)
    except (TypeError, ValueError):
        raise ValueError(f"priority 必须是整数: {value!r}")
    if priority < -MAX_PRIORITY or priority > MAX_PRIORITY:
        raise ValueError(f"priority 超出允许范围 [-{MAX_PRIORITY}, {MAX_PRIORITY}]")
    return priority


def _normalize_display_name(value: Any, fallback: str = "mod") -> str:
    text = _short_text(value, MAX_NAME)
    return text or fallback


def _normalize_version(value: Any) -> str:
    return _short_text(value, MAX_VERSION)


def _normalize_bool(value: Any, default: bool = True) -> bool:
    """容忍 UI 传来的 "true"/"false"/0/1，统一成 bool。"""
    if isinstance(value, bool):
        return value
    if value is None:
        return default
    if isinstance(value, (int, float)):
        return bool(value)
    if isinstance(value, str):
        text = value.strip().lower()
        if text in ("1", "true", "yes", "on", "enable", "enabled"):
            return True
        if text in ("0", "false", "no", "off", "disable", "disabled", ""):
            return False
    return default


def _validate_mods_root(mods_root: Any) -> str:
    """mods_root 必须是调用方可写的绝对化目录路径（可以尚未创建）。"""
    text = _as_text(mods_root)
    if not text.strip():
        raise ValueError("mods_root 不能为空")
    expanded = os.path.abspath(os.path.expanduser(text))
    return os.path.realpath(expanded)


def _require_game_root(game_root: Any) -> str:
    """game_root 必须是已存在的游戏目录；返回真实路径（解析符号链接）。"""
    text = _as_text(game_root)
    if not text.strip():
        raise ValueError("game_root 不能为空")
    real = os.path.realpath(os.path.abspath(os.path.expanduser(text)))
    if not os.path.isdir(real):
        raise ValueError(f"游戏目录不存在或不是目录: {text}")
    return real


def _game_dir(mods_root: str, game_id: str) -> str:
    return os.path.join(mods_root, game_id)


def _mods_dir(game_dir: str) -> str:
    return os.path.join(game_dir, MODS_DIR)


def _mod_dir(game_dir: str, mod_id: str) -> str:
    return os.path.join(_mods_dir(game_dir), mod_id)


def _mod_files_root(game_dir: str, mod_id: str) -> str:
    return os.path.join(_mod_dir(game_dir, mod_id), FILES_DIR)


def _original_backup_path(game_dir: str, relpath: str) -> str:
    """originals/<relative> 的安全路径；originals 目录被符号链接到外部时拒绝。"""
    return _target_path(game_dir, f"{ORIGINALS_DIR}/{relpath}")


def _join_relative(root: str, relpath: str) -> str:
    """把规范化相对路径拼到 root 下（调用方保证 relpath 已经过校验）。"""
    parts = relpath.split("/")
    return os.path.join(root, *parts)


def _target_path(root: str, relpath: str) -> str:
    """返回 root 内的安全目标路径；越界（含符号链接逃逸）抛 ValueError。"""
    rel = _normalize_relpath(relpath)
    root_real = os.path.realpath(root)
    candidate = _join_relative(root_real, rel)
    resolved = os.path.realpath(candidate)
    try:
        inside = os.path.commonpath([root_real, resolved]) == root_real
    except ValueError:  # 不同盘符等
        inside = False
    if not inside:
        raise ValueError(f"目标路径越界: {relpath!r}")
    return candidate


def _ensure_dir(path: str) -> None:
    os.makedirs(path, exist_ok=True)


# ---------------------------------------------------------------------------
# 文件 / JSON 原子读写
# ---------------------------------------------------------------------------


def _read_json(path: str) -> Any:
    try:
        with open(path, "r", encoding="utf-8") as handle:
            return json.load(handle)
    except (OSError, ValueError, UnicodeError):
        return None


def _atomic_write_bytes(path: str, data: bytes) -> None:
    """在同目录临时文件中写入并 os.replace，避免半截文件。"""
    parent = os.path.dirname(path) or "."
    _ensure_dir(parent)
    fd, tmp_path = tempfile.mkstemp(prefix=_TMP_PREFIX, dir=parent)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, path)
        tmp_path = ""
    finally:
        if tmp_path:
            try:
                os.unlink(tmp_path)
            except OSError:
                pass


def _atomic_write_json(path: str, payload: Any) -> None:
    text = json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True) + "\n"
    _atomic_write_bytes(path, text.encode("utf-8"))


def _open_regular_file(path: str):
    """以只读方式打开普通文件；符号链接 / 非普通文件 / 不存在 → ValueError。"""
    if os.path.islink(path):
        raise ValueError(f"拒绝符号链接: {path}")
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(path, flags)
    except OSError as exc:
        raise ValueError(f"无法打开文件: {path} ({exc})") from exc
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            raise ValueError(f"不是普通文件: {path}")
    except BaseException:
        os.close(fd)
        raise
    return os.fdopen(fd, "rb")


def _hash_regular_file(path: str) -> Tuple[str, int]:
    """返回 (sha256 hex, size)；符号链接/非普通文件/读取失败抛 ValueError。"""
    digest = hashlib.sha256()
    size = 0
    with _open_regular_file(path) as handle:
        while True:
            chunk = handle.read(_CHUNK_SIZE)
            if not chunk:
                break
            digest.update(chunk)
            size += len(chunk)
    return digest.hexdigest(), size


def _copy_file_atomic(src: str, dst: str) -> Tuple[str, int]:
    """把普通文件原子复制到 dst，同时返回 (sha256, size)。

    源文件必须是普通文件且不是符号链接；目标先写临时文件再 os.replace。
    """
    if os.path.islink(src):
        raise ValueError(f"拒绝符号链接: {src}")
    try:
        src_info = os.lstat(src)
    except OSError as exc:
        raise ValueError(f"源文件不存在: {src} ({exc})") from exc
    if not stat.S_ISREG(src_info.st_mode):
        raise ValueError(f"源不是普通文件: {src}")

    parent = os.path.dirname(dst) or "."
    _ensure_dir(parent)
    fd, tmp_path = tempfile.mkstemp(prefix=_TMP_PREFIX, dir=parent)
    digest = hashlib.sha256()
    size = 0
    try:
        with os.fdopen(fd, "wb") as out_handle:
            with _open_regular_file(src) as in_handle:
                while True:
                    chunk = in_handle.read(_CHUNK_SIZE)
                    if not chunk:
                        break
                    digest.update(chunk)
                    size += len(chunk)
                    out_handle.write(chunk)
            out_handle.flush()
            os.fsync(out_handle.fileno())
        try:
            os.chmod(tmp_path, stat.S_IMODE(src_info.st_mode))
        except OSError:
            pass
        os.replace(tmp_path, dst)
        tmp_path = ""
    finally:
        if tmp_path:
            try:
                os.unlink(tmp_path)
            except OSError:
                pass
    return digest.hexdigest(), size


# ---------------------------------------------------------------------------
# manifest / profiles / state 读写
# ---------------------------------------------------------------------------


def _manifest_path(game_dir: str, mod_id: str) -> str:
    return os.path.join(_mod_dir(game_dir, mod_id), MANIFEST_NAME)


def _read_manifest(game_dir: str, game_id: str, mod_id: str) -> Optional[Dict[str, Any]]:
    """读取并规范化 manifest；文件缺失/损坏/结构非法返回 None。

    非法文件路径（绝对路径、``..`` 等）不会丢弃整个 Mod，而是放进
    ``invalid_paths``，供 ``detect_conflicts`` 报告 ``unsafe_path`` 冲突。
    """
    raw = _read_json(_manifest_path(game_dir, mod_id))
    if not isinstance(raw, dict):
        return None
    raw_files = raw.get("files")
    if not isinstance(raw_files, list):
        return None

    files: List[Dict[str, Any]] = []
    invalid_paths: List[str] = []
    seen: set = set()
    for entry in raw_files:
        if not isinstance(entry, dict):
            invalid_paths.append(_short_text(entry, 200))
            continue
        try:
            relpath = _normalize_relpath(entry.get("path"))
        except ValueError:
            invalid_paths.append(_short_text(entry.get("path"), 200))
            continue
        if relpath in seen:
            continue
        seen.add(relpath)
        if len(files) >= MAX_FILES:
            invalid_paths.append("<too_many_files>")
            break
        try:
            size = int(entry.get("size_bytes") or 0)
        except (TypeError, ValueError):
            size = 0
        size = max(0, min(size, MAX_TOTAL_BYTES))
        digest = _as_text(entry.get("sha256")).strip().lower()
        if not _SHA256_RE.match(digest):
            digest = ""
        files.append({"path": relpath, "size_bytes": size, "sha256": digest})
    files.sort(key=lambda item: item["path"])

    try:
        created_at = float(raw.get("created_at") or 0.0)
    except (TypeError, ValueError):
        created_at = 0.0
    try:
        priority = _normalize_priority(raw.get("priority", DEFAULT_PRIORITY))
    except ValueError:
        priority = DEFAULT_PRIORITY

    enabled = raw.get("enabled", True)
    if isinstance(enabled, str):
        enabled = enabled.strip().lower() in ("1", "true", "yes", "on")
    else:
        enabled = bool(enabled)

    return {
        "id": mod_id,
        "name": _short_text(raw.get("name"), MAX_NAME) or mod_id,
        "version": _short_text(raw.get("version"), MAX_VERSION),
        "game_id": game_id,
        "enabled": enabled,
        "priority": priority,
        "created_at": created_at,
        "files": files,
        "source": _short_text(raw.get("source"), MAX_SOURCE),
        "invalid_paths": invalid_paths,
    }


def _manifest_payload(manifest: Dict[str, Any]) -> Dict[str, Any]:
    """返回可写入磁盘/可 JSON 序列化的 manifest 字段（不含内部字段）。"""
    return {
        "id": manifest["id"],
        "name": manifest["name"],
        "version": manifest["version"],
        "game_id": manifest["game_id"],
        "enabled": bool(manifest["enabled"]),
        "priority": int(manifest["priority"]),
        "created_at": float(manifest["created_at"]),
        "files": [
            {
                "path": item["path"],
                "size_bytes": int(item["size_bytes"]),
                "sha256": item["sha256"],
            }
            for item in manifest["files"]
        ],
        "source": manifest["source"],
    }


def _public_mod(manifest: Dict[str, Any]) -> Dict[str, Any]:
    """对外披露的 Mod 结构（深拷贝 + 附加只读派生信息）。"""
    result = _manifest_payload(manifest)
    invalid = list(manifest.get("invalid_paths") or [])
    if invalid:
        result["invalid_paths"] = invalid
    return result


def _write_manifest(game_dir: str, manifest: Dict[str, Any]) -> None:
    path = _manifest_path(game_dir, manifest["id"])
    _atomic_write_json(path, _manifest_payload(manifest))


def _list_manifests(game_dir: str, game_id: str) -> List[Dict[str, Any]]:
    mods_dir = _mods_dir(game_dir)
    if not os.path.isdir(mods_dir) or os.path.islink(mods_dir):
        return []
    result: List[Dict[str, Any]] = []
    try:
        names = sorted(os.listdir(mods_dir))
    except OSError:
        return []
    for name in names:
        if name.startswith("."):
            continue
        try:
            mod_id = _validate_mod_id(name)
        except ValueError:
            continue
        mod_dir = _mod_dir(game_dir, mod_id)
        if os.path.islink(mod_dir) or not os.path.isdir(mod_dir):
            continue
        manifest = _read_manifest(game_dir, game_id, mod_id)
        if manifest is not None:
            result.append(manifest)
    return result


def _deploy_order_key(manifest: Dict[str, Any]) -> Tuple[int, float, str]:
    """部署顺序：priority 降序 → created_at 升序（先装先赢）→ id 升序。"""
    return (-int(manifest["priority"]), float(manifest["created_at"]), str(manifest["id"]))


def _ordered_mods(manifests: Iterable[Dict[str, Any]]) -> List[Dict[str, Any]]:
    return sorted(manifests, key=_deploy_order_key)


# ----- profiles ------------------------------------------------------------


def _profiles_path(game_dir: str) -> str:
    return os.path.join(game_dir, PROFILES_NAME)


def _empty_profiles() -> Dict[str, Any]:
    return {"version": PROFILES_VERSION, "active_profile": None, "profiles": {}}


def _load_profiles(game_dir: str) -> Dict[str, Any]:
    raw = _read_json(_profiles_path(game_dir))
    if not isinstance(raw, dict):
        return _empty_profiles()
    profiles: Dict[str, Dict[str, Any]] = {}
    raw_profiles = raw.get("profiles")
    if isinstance(raw_profiles, dict):
        for raw_name, value in raw_profiles.items():
            try:
                name = _validate_profile_name(raw_name)
            except ValueError:
                continue
            if isinstance(value, dict):
                raw_ids = value.get("mod_ids")
                try:
                    updated_at = float(value.get("updated_at") or 0.0)
                except (TypeError, ValueError):
                    updated_at = 0.0
            elif isinstance(value, list):
                raw_ids = value
                updated_at = 0.0
            else:
                continue
            mod_ids: List[str] = []
            if isinstance(raw_ids, list):
                for raw_id in raw_ids:
                    try:
                        mod_id = _validate_mod_id(raw_id)
                    except ValueError:
                        continue
                    if mod_id not in mod_ids:
                        mod_ids.append(mod_id)
            profiles[name] = {"mod_ids": mod_ids, "updated_at": updated_at}
    active = raw.get("active_profile")
    if not isinstance(active, str) or active not in profiles:
        active = None
    return {"version": PROFILES_VERSION, "active_profile": active, "profiles": profiles}


def _save_profiles(game_dir: str, data: Dict[str, Any]) -> None:
    payload: Dict[str, Any] = {
        "version": PROFILES_VERSION,
        "profiles": {
            name: {
                "mod_ids": list(profile.get("mod_ids") or []),
                "updated_at": float(profile.get("updated_at") or 0.0),
            }
            for name, profile in (data.get("profiles") or {}).items()
        },
    }
    active = data.get("active_profile")
    if active:
        payload["active_profile"] = active
    _atomic_write_json(_profiles_path(game_dir), payload)


# ----- deployment state ----------------------------------------------------


def _state_path(game_dir: str) -> str:
    return os.path.join(game_dir, STATE_NAME)


def _load_state(game_dir: str) -> Dict[str, Any]:
    raw = _read_json(_state_path(game_dir))
    files: Dict[str, Dict[str, Any]] = {}
    if isinstance(raw, dict) and isinstance(raw.get("files"), dict):
        for raw_path, entry in raw["files"].items():
            if not isinstance(entry, dict):
                continue
            try:
                relpath = _normalize_relpath(raw_path)
            except ValueError:
                continue
            digest = _as_text(entry.get("sha256")).strip().lower()
            if not _SHA256_RE.match(digest):
                continue
            try:
                size = int(entry.get("size_bytes") or 0)
            except (TypeError, ValueError):
                size = 0
            try:
                deployed_at = float(entry.get("deployed_at") or 0.0)
            except (TypeError, ValueError):
                deployed_at = 0.0
            files[relpath] = {
                "sha256": digest,
                "size_bytes": max(0, size),
                "mod_id": _short_text(entry.get("mod_id"), MAX_MOD_ID),
                "deployed_at": deployed_at,
            }
    return {"version": STATE_VERSION, "files": files}


def _save_state(game_dir: str, state: Dict[str, Any]) -> None:
    path = _state_path(game_dir)
    files = state.get("files") or {}
    if not files:
        try:
            os.unlink(path)
        except OSError:
            pass
        return
    payload = {
        "version": STATE_VERSION,
        "updated_at": time.time(),
        "files": {
            path_key: dict(entry) for path_key, entry in sorted(files.items())
        },
    }
    _atomic_write_json(path, payload)


# ---------------------------------------------------------------------------
# 源目录扫描
# ---------------------------------------------------------------------------


def _name_hint_from_source(source_real: str) -> str:
    name = os.path.basename(os.path.normpath(source_real))
    if not name or name in (".", ".."):
        name = "mod"
    return _normalize_display_name(name, "mod")


def inspect_source(
    source_dir: Any,
    *,
    max_files: int = MAX_FILES,
    max_bytes: int = MAX_TOTAL_BYTES,
) -> Dict[str, Any]:
    """扫描 Mod 源目录，返回可安装文件列表。

    参数
    ----
    source_dir:
        用户选择的 Mod 源目录（目录本身不能是符号链接）。
    max_files / max_bytes:
        文件数 / 总字节数上限，超出直接 ``ValueError``，不做静默截断。

    返回
    ----
    ``{"files": [相对的 posix 路径...], "name_hint": str,
       "skipped": [{"path": str, "reason": str}, ...]}``

    跳过（skipped）的条目：符号链接、非普通文件（目录/设备等）、路径非法。
    目录为空（没有任何可用普通文件）时抛 ``ValueError``。
    """
    try:
        file_limit = int(max_files)
        byte_limit = int(max_bytes)
    except (TypeError, ValueError):
        raise ValueError("max_files / max_bytes 必须是整数")
    if file_limit <= 0 or byte_limit <= 0:
        raise ValueError("max_files / max_bytes 必须为正数")

    source_text = _as_text(source_dir)
    if not source_text.strip():
        raise ValueError("source_dir 不能为空")
    source = os.path.abspath(os.path.expanduser(source_text))
    if os.path.islink(source):
        raise ValueError(f"源目录不能是符号链接: {source_text}")
    if not os.path.exists(source):
        raise ValueError(f"源目录不存在: {source_text}")
    if not os.path.isdir(source):
        raise ValueError(f"源路径不是目录: {source_text}")
    source_real = os.path.realpath(source)

    files: List[str] = []
    skipped: List[Dict[str, str]] = []
    total_bytes = 0

    for dirpath, dirnames, filenames in os.walk(source_real, topdown=True, followlinks=False):
        dirnames.sort()
        for dirname in list(dirnames):
            full_path = os.path.join(dirpath, dirname)
            if os.path.islink(full_path):
                rel_raw = _relpath_from(source_real, full_path)
                skipped.append({"path": rel_raw, "reason": "symlink"})
                dirnames.remove(dirname)
        filenames.sort()
        for filename in filenames:
            full_path = os.path.join(dirpath, filename)
            rel_raw = _relpath_from(source_real, full_path)
            try:
                relpath = _normalize_relpath(rel_raw)
            except ValueError:
                skipped.append({"path": _short_text(rel_raw, 200), "reason": "unsafe_path"})
                continue
            try:
                info = os.lstat(full_path)
            except OSError:
                skipped.append({"path": relpath, "reason": "unreadable"})
                continue
            if stat.S_ISLNK(info.st_mode):
                skipped.append({"path": relpath, "reason": "symlink"})
                continue
            if not stat.S_ISREG(info.st_mode):
                skipped.append({"path": relpath, "reason": "not_regular"})
                continue
            total_bytes += int(info.st_size)
            files.append(relpath)
            if len(files) > file_limit:
                raise ValueError(f"源目录文件数超过上限 {file_limit}")
            if total_bytes > byte_limit:
                raise ValueError(f"源目录总大小超过上限 {byte_limit} 字节")

    if not files:
        raise ValueError("源目录为空或不包含可安装的普通文件")

    files.sort()
    skipped.sort(key=lambda item: item["path"])
    return {
        "files": files,
        "name_hint": _name_hint_from_source(source_real),
        "skipped": skipped,
    }


def _relpath_from(root: str, wanted: str) -> str:
    try:
        rel = os.path.relpath(wanted, root)
    except ValueError:
        return wanted
    return rel.replace(os.sep, "/")


# ---------------------------------------------------------------------------
# 冲突检测
# ---------------------------------------------------------------------------


def _winner_map(
    manifests: Iterable[Dict[str, Any]],
) -> Tuple[List[Dict[str, Any]], Dict[str, Dict[str, Any]], Dict[str, List[str]]]:
    """计算每个相对路径的胜者。

    返回 ``(ordered_enabled_mods, winners: path -> manifest, candidates: path -> [mod_id])``。
    """
    ordered = _ordered_mods([item for item in manifests if item.get("enabled")])
    winners: Dict[str, Dict[str, Any]] = {}
    candidates: Dict[str, List[str]] = {}
    for manifest in ordered:
        for entry in manifest["files"]:
            path = entry["path"]
            candidates.setdefault(path, []).append(manifest["id"])
            winners.setdefault(path, manifest)
    return ordered, winners, candidates


def _static_conflicts(game_dir: str, manifests: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """不依赖 game_root 的冲突：路径非法、源文件丢失、多 Mod 覆盖同一文件。"""
    conflicts: List[Dict[str, Any]] = []

    for manifest in manifests:
        for bad_path in manifest.get("invalid_paths") or []:
            conflicts.append(
                {
                    "path": bad_path or "<invalid>",
                    "winner": None,
                    "mods": [manifest["id"]],
                    "kind": "unsafe_path",
                }
            )

    ordered, winners, candidates = _winner_map(manifests)
    for path in sorted(candidates):
        mod_ids = candidates[path]
        if len(mod_ids) > 1:
            conflicts.append(
                {
                    "path": path,
                    "winner": winners[path]["id"],
                    "mods": list(mod_ids),
                    "kind": "overlap",
                }
            )

    for path in sorted(candidates):
        for mod_id in candidates[path]:
            source = _join_relative(_mod_files_root(game_dir, mod_id), path)
            if os.path.islink(source) or not os.path.isfile(source):
                conflicts.append(
                    {
                        "path": path,
                        "winner": winners[path]["id"],
                        "mods": list(candidates[path]),
                        "kind": "missing_source",
                    }
                )
                break

    return conflicts


def _external_conflicts(
    game_dir: str,
    manifests: List[Dict[str, Any]],
    game_root_real: str,
) -> List[Dict[str, Any]]:
    """游戏目录被外部改写（例如游戏更新）导致的冲突：与上次部署哈希不一致。"""
    state = _load_state(game_dir)
    if not state["files"]:
        return []
    _ordered, winners, candidates = _winner_map(manifests)
    conflicts: List[Dict[str, Any]] = []
    for path in sorted(state["files"]):
        expected = state["files"][path]["sha256"]
        try:
            target = _target_path(game_root_real, path)
        except ValueError:
            conflicts.append(
                {
                    "path": path,
                    "winner": None,
                    "mods": list(candidates.get(path, [])),
                    "kind": "unsafe_path",
                }
            )
            continue
        if os.path.islink(target) or not os.path.isfile(target):
            continue
        try:
            actual, _size = _hash_regular_file(target)
        except (ValueError, OSError):
            continue
        if actual == expected:
            continue
        winner = winners[path]["id"] if path in winners else None
        conflicts.append(
            {
                "path": path,
                "winner": winner,
                "mods": list(candidates.get(path, [])),
                "kind": "game_updated",
                "expected_sha256": expected,
                "actual_sha256": actual,
            }
        )
    return conflicts


def _sort_conflicts(conflicts: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    return sorted(conflicts, key=lambda item: (str(item.get("path") or ""), str(item.get("kind") or "")))


def _collect_conflicts(
    game_dir: str,
    game_id: str,
    game_root: Optional[Any],
    manifests: Optional[List[Dict[str, Any]]] = None,
) -> List[Dict[str, Any]]:
    if manifests is None:
        manifests = _list_manifests(game_dir, game_id)
    conflicts = _static_conflicts(game_dir, manifests)
    if game_root is not None:
        try:
            game_root_real = _require_game_root(game_root)
        except ValueError:
            game_root_real = ""
        if game_root_real:
            conflicts.extend(_external_conflicts(game_dir, manifests, game_root_real))
    return _sort_conflicts(conflicts)


def _merge_conflicts(
    base: List[Dict[str, Any]],
    extra: List[Dict[str, Any]],
) -> List[Dict[str, Any]]:
    """合并冲突列表并按 (path, kind) 去重（base 优先）。"""
    merged = list(base)
    seen = {(str(item.get("path") or ""), str(item.get("kind") or "")) for item in merged}
    for item in extra:
        key = (str(item.get("path") or ""), str(item.get("kind") or ""))
        if key in seen:
            continue
        seen.add(key)
        merged.append(item)
    return _sort_conflicts(merged)


def _collect_merged_conflicts(
    game_dir: str,
    game_id: str,
    game_root_real: str,
    sync: Dict[str, Any],
) -> List[Dict[str, Any]]:
    """部署响应里的 conflicts = 静态/外部冲突 ∪ 本次同步产生的冲突。"""
    base = _collect_conflicts(game_dir, game_id, game_root_real)
    return _merge_conflicts(base, sync.get("conflicts") or [])


def detect_conflicts(
    mods_root: Any,
    game_id: Any,
    game_root: Optional[Any] = None,
) -> List[Dict[str, Any]]:
    """返回冲突列表。

    每项固定包含 ``path`` / ``winner`` / ``mods``，并带 ``kind`` 说明类型：

    - ``overlap``：多个 enabled Mod 覆盖同一目标文件，``winner`` 为高优先级者；
    - ``game_updated``：目标文件与上次部署哈希不一致（游戏更新等外部修改），
      附带 ``expected_sha256`` / ``actual_sha256``；
    - ``missing_source``：manifest 记录的文件在 Mod 目录里丢失；
    - ``unsafe_path`` / ``unsafe_target``：路径越界或目标被符号链接占用。

    传 ``game_root`` 时才会做 ``game_updated`` 检测（纯只读，不写任何文件）。
    """
    root = _validate_mods_root(mods_root)
    gid = _validate_game_id(game_id)
    game_dir = _game_dir(root, gid)
    return _collect_conflicts(game_dir, gid, game_root)


# ---------------------------------------------------------------------------
# 部署 / 还原
# ---------------------------------------------------------------------------


def _sync_deployment(mods_root: str, game_id: str, game_root: Any) -> Dict[str, Any]:
    """按当前 enabled 集合把游戏目录同步到目标状态。

    返回 ``{"deployed": int, "conflicts": [...], "restored_files": [rel...],
    "warnings": [str...]}``。只读计算 + 必要的原子写入，不执行任何 Mod 内容。
    """
    game_root_real = _require_game_root(game_root)
    game_dir = _game_dir(mods_root, game_id)
    manifests = _list_manifests(game_dir, game_id)
    ordered, winners, candidates = _winner_map(manifests)
    state = _load_state(game_dir)
    state_files = state["files"]

    conflicts: List[Dict[str, Any]] = []
    restored_files: List[str] = []
    warnings: List[str] = []
    deployed = 0
    state_changed = False
    now = time.time()

    def _set_state(path: str, mod_id: str, sha256: str, size_bytes: int) -> None:
        nonlocal state_changed
        state_files[path] = {
            "sha256": sha256,
            "size_bytes": size_bytes,
            "mod_id": mod_id,
            "deployed_at": now,
        }
        state_changed = True

    # ---- 1. 部署 enabled Mod 的胜出文件 -----------------------------------
    for manifest in ordered:
        mod_id = manifest["id"]
        source_root = _mod_files_root(game_dir, mod_id)
        for entry in manifest["files"]:
            path = entry["path"]
            if winners.get(path) is not manifest:
                continue
            try:
                target = _target_path(game_root_real, path)
            except ValueError:
                conflicts.append(
                    {
                        "path": path,
                        "winner": mod_id,
                        "mods": list(candidates.get(path, [mod_id])),
                        "kind": "unsafe_path",
                    }
                )
                warnings.append(f"跳过越界目标路径：{path}")
                continue

            source = _join_relative(source_root, path)
            try:
                source_sha, source_size = _hash_regular_file(source)
            except (ValueError, OSError):
                conflicts.append(
                    {
                        "path": path,
                        "winner": mod_id,
                        "mods": list(candidates.get(path, [mod_id])),
                        "kind": "missing_source",
                    }
                )
                warnings.append(f"Mod 源文件缺失：{mod_id}/{path}")
                continue

            if os.path.islink(target):
                conflicts.append(
                    {
                        "path": path,
                        "winner": mod_id,
                        "mods": list(candidates.get(path, [mod_id])),
                        "kind": "unsafe_target",
                    }
                )
                warnings.append(f"目标文件是符号链接，拒绝写入：{path}")
                continue
            target_exists = os.path.exists(target)
            if target_exists and not os.path.isfile(target):
                conflicts.append(
                    {
                        "path": path,
                        "winner": mod_id,
                        "mods": list(candidates.get(path, [mod_id])),
                        "kind": "unsafe_target",
                    }
                )
                warnings.append(f"目标不是普通文件，拒绝写入：{path}")
                continue

            previous = state_files.get(path)
            current_sha = ""
            if target_exists:
                try:
                    current_sha, _current_size = _hash_regular_file(target)
                except (ValueError, OSError):
                    conflicts.append(
                        {
                            "path": path,
                            "winner": mod_id,
                            "mods": list(candidates.get(path, [mod_id])),
                            "kind": "unsafe_target",
                        }
                    )
                    warnings.append(f"目标文件读取失败，拒绝写入：{path}")
                    continue

                if current_sha == source_sha:
                    # 已经是目标内容（可能上次已部署，或被外部写成了同样内容）。
                    if previous is None:
                        # 首次接管：即使内容相同也要先备份原文件，否则禁用时会误删。
                        try:
                            backup = _original_backup_path(game_dir, path)
                        except ValueError:
                            conflicts.append(
                                {
                                    "path": path,
                                    "winner": mod_id,
                                    "mods": list(candidates.get(path, [mod_id])),
                                    "kind": "unsafe_path",
                                }
                            )
                            warnings.append(f"备份路径越界，跳过部署：{path}")
                            continue
                        if not os.path.lexists(backup):
                            try:
                                _copy_file_atomic(target, backup)
                            except (ValueError, OSError) as exc:
                                conflicts.append(
                                    {
                                        "path": path,
                                        "winner": mod_id,
                                        "mods": list(candidates.get(path, [mod_id])),
                                        "kind": "backup_failed",
                                    }
                                )
                                warnings.append(
                                    f"备份原文件失败，跳过部署：{path} ({exc})"
                                )
                                continue
                        _set_state(path, mod_id, source_sha, source_size)
                    elif previous["sha256"] != source_sha or previous["mod_id"] != mod_id:
                        _set_state(path, mod_id, source_sha, source_size)
                    deployed += 1
                    continue

                if previous is not None and previous["sha256"] != current_sha:
                    # 上次部署后目标被外部修改（游戏更新等）→ 标记冲突，不静默覆盖。
                    conflicts.append(
                        {
                            "path": path,
                            "winner": mod_id,
                            "mods": list(candidates.get(path, [mod_id])),
                            "kind": "game_updated",
                            "expected_sha256": previous["sha256"],
                            "actual_sha256": current_sha,
                        }
                    )
                    warnings.append(f"检测到游戏文件已被外部修改，跳过覆盖：{path}")
                    continue

                # 首次接管这个已有文件：只备份一次原文件。
                if previous is None:
                    try:
                        backup = _original_backup_path(game_dir, path)
                    except ValueError:
                        conflicts.append(
                            {
                                "path": path,
                                "winner": mod_id,
                                "mods": list(candidates.get(path, [mod_id])),
                                "kind": "unsafe_path",
                            }
                        )
                        warnings.append(f"备份路径越界，跳过部署：{path}")
                        continue
                    if not os.path.lexists(backup):
                        try:
                            _copy_file_atomic(target, backup)
                        except (ValueError, OSError) as exc:
                            conflicts.append(
                                {
                                    "path": path,
                                    "winner": mod_id,
                                    "mods": list(candidates.get(path, [mod_id])),
                                    "kind": "backup_failed",
                                }
                            )
                            warnings.append(f"备份原文件失败，跳过部署：{path} ({exc})")
                            continue

            # 写入 Mod 文件（临时文件 + os.replace）。
            try:
                copied_sha, copied_size = _copy_file_atomic(source, target)
            except (ValueError, OSError) as exc:
                conflicts.append(
                    {
                        "path": path,
                        "winner": mod_id,
                        "mods": list(candidates.get(path, [mod_id])),
                        "kind": "write_failed",
                    }
                )
                warnings.append(f"写入目标文件失败：{path} ({exc})")
                continue
            if copied_sha != source_sha:
                warnings.append(f"Mod 源文件在部署过程中发生变化：{mod_id}/{path}")
            _set_state(path, mod_id, copied_sha, copied_size)
            deployed += 1

    # ---- 2. 释放不再被任何 enabled Mod 接管的目标 --------------------------
    for path in sorted(list(state_files)):
        if path in winners:
            continue
        previous = state_files[path]
        try:
            target = _target_path(game_root_real, path)
        except ValueError:
            warnings.append(f"跳过越界还原路径：{path}")
            state_files.pop(path, None)
            state_changed = True
            continue
        if os.path.islink(target):
            warnings.append(f"目标已被符号链接替换，跳过还原：{path}")
            state_files.pop(path, None)
            state_changed = True
            continue
        if not os.path.lexists(target):
            state_files.pop(path, None)
            state_changed = True
            continue
        try:
            current_sha, _current_size = _hash_regular_file(target)
        except (ValueError, OSError):
            warnings.append(f"目标文件读取失败，跳过还原：{path}")
            state_files.pop(path, None)
            state_changed = True
            continue
        if current_sha != previous["sha256"]:
            # 禁用 / 卸载时也不覆盖被外部更新过的游戏文件。
            conflicts.append(
                {
                    "path": path,
                    "winner": None,
                    "mods": list(candidates.get(path, [])),
                    "kind": "game_updated",
                    "expected_sha256": previous["sha256"],
                    "actual_sha256": current_sha,
                }
            )
            warnings.append(f"游戏文件已被外部修改，跳过还原：{path}")
            state_files.pop(path, None)
            state_changed = True
            continue
        try:
            backup = _original_backup_path(game_dir, path)
        except ValueError:
            warnings.append(f"备份路径越界，跳过还原：{path}")
            state_files.pop(path, None)
            state_changed = True
            continue
        if os.path.isfile(backup) and not os.path.islink(backup):
            try:
                _copy_file_atomic(backup, target)
                restored_files.append(path)
            except (ValueError, OSError) as exc:
                warnings.append(f"还原原文件失败：{path} ({exc})")
        else:
            try:
                os.unlink(target)
                restored_files.append(path)
            except OSError as exc:
                warnings.append(f"删除文件失败：{path} ({exc})")
        state_files.pop(path, None)
        state_changed = True

    if state_changed:
        _save_state(game_dir, state)

    return {
        "deployed": deployed,
        "conflicts": _sort_conflicts(conflicts),
        "restored_files": sorted(restored_files),
        "warnings": warnings,
    }


# ---------------------------------------------------------------------------
# 安装
# ---------------------------------------------------------------------------


def _slugify(value: str) -> str:
    normalized = unicodedata.normalize("NFKD", value)
    ascii_text = normalized.encode("ascii", "ignore").decode("ascii").lower()
    slug = _SLUG_STRIP_RE.sub("-", ascii_text).strip("-")
    return slug[:32].strip("-") or "mod"


def _new_mod_id(mods_dir: str, name: str, source_real: str) -> str:
    seed = f"{source_real}|{time.time_ns()}|{os.getpid()}|{threading.get_ident()}"
    token = hashlib.sha256(seed.encode("utf-8", "replace")).hexdigest()[:8]
    candidate = f"{_slugify(name)}-{token}"
    attempt = 0
    while os.path.lexists(os.path.join(mods_dir, candidate)):
        attempt += 1
        token = hashlib.sha256(f"{seed}|{attempt}".encode("utf-8", "replace")).hexdigest()[:8]
        candidate = f"{_slugify(name)}-{token}"
    return candidate[:MAX_MOD_ID]


def _copy_source_tree(source_real: str, files: List[str], files_dir: str) -> List[Dict[str, Any]]:
    """把源目录中的文件复制进 ``files_dir``，返回 [{path,size_bytes,sha256}]。"""
    entries: List[Dict[str, Any]] = []
    total_bytes = 0
    for relpath in files:
        normalized = _normalize_relpath(relpath)
        source = _join_relative(source_real, normalized)
        destination = _target_path(files_dir, normalized)
        digest, size = _copy_file_atomic(source, destination)
        entries.append({"path": normalized, "size_bytes": size, "sha256": digest})
        total_bytes += size
        if len(entries) > MAX_FILES:
            raise ValueError(f"源目录文件数超过上限 {MAX_FILES}")
        if total_bytes > MAX_TOTAL_BYTES:
            raise ValueError(f"源目录总大小超过上限 {MAX_TOTAL_BYTES} 字节")
    entries.sort(key=lambda item: item["path"])
    return entries


def install_from_directory(
    mods_root: Any,
    game_id: Any,
    game_root: Any,
    source_dir: Any,
    *,
    name: str = "",
    version: str = "",
    priority: int = DEFAULT_PRIORITY,
    enabled: bool = True,
) -> Dict[str, Any]:
    """从本地目录安装 Mod（复制文件 + 生成 manifest，默认立即部署）。

    全部写入只发生在 ``mods_root/<game_id>/`` 与 ``game_root`` 内；源目录只读。
    返回 ``{"mod": manifest, "conflicts": [...], "message": str}``。
    """
    with _LOCK:
        root = _validate_mods_root(mods_root)
        gid = _validate_game_id(game_id)
        want_enabled = _normalize_bool(enabled)
        game_root_real = _require_game_root(game_root) if want_enabled else ""

        source_text = _as_text(source_dir)
        if not source_text.strip():
            raise ValueError("source_dir 不能为空")
        source_absolute = os.path.abspath(os.path.expanduser(source_text))
        if os.path.islink(source_absolute):
            raise ValueError(f"源目录不能是符号链接: {source_text}")
        source_real = os.path.realpath(source_absolute)

        info = inspect_source(source_real, max_files=MAX_FILES, max_bytes=MAX_TOTAL_BYTES)
        display_name = _normalize_display_name(name or info["name_hint"], "mod")
        mod_version = _normalize_version(version)
        mod_priority = _normalize_priority(priority)

        # 受管目录本身也做「不越界」校验：即使有人在 mods_root 下预埋
        # 指向外部的符号链接，也不会把 Mod 文件写出去。
        game_dir = _target_path(root, gid)
        _ensure_dir(game_dir)
        mods_dir = _target_path(root, f"{gid}/{MODS_DIR}")
        _ensure_dir(mods_dir)
        mod_id = _new_mod_id(mods_dir, display_name, source_real)
        mod_dir = _target_path(root, f"{gid}/{MODS_DIR}/{mod_id}")
        files_dir = _target_path(root, f"{gid}/{MODS_DIR}/{mod_id}/{FILES_DIR}")

        manifest: Dict[str, Any] = {
            "id": mod_id,
            "name": display_name,
            "version": mod_version,
            "game_id": gid,
            "enabled": want_enabled,
            "priority": mod_priority,
            "created_at": time.time(),
            "files": [],
            "source": source_real,
            "invalid_paths": [],
        }
        try:
            _ensure_dir(files_dir)
            manifest["files"] = _copy_source_tree(source_real, info["files"], files_dir)
            _write_manifest(game_dir, manifest)
        except BaseException:
            shutil.rmtree(mod_dir, ignore_errors=True)
            raise

        conflicts: List[Dict[str, Any]] = []
        warnings: List[str] = []
        deployed = 0
        if want_enabled:
            sync = _sync_deployment(root, gid, game_root_real)
            conflicts = _collect_merged_conflicts(game_dir, gid, game_root_real, sync)
            warnings = sync["warnings"]
            deployed = sync["deployed"]
            message = f"已安装并启用 Mod「{display_name}」，部署 {deployed} 个文件"
        else:
            message = f"已安装 Mod「{display_name}」，未启用"
        if conflicts:
            message += f"；{len(conflicts)} 个冲突待处理"
        if warnings:
            message += f"；警告 {len(warnings)} 条"

        return {"mod": _public_mod(manifest), "conflicts": conflicts, "message": message}


# ---------------------------------------------------------------------------
# 查询
# ---------------------------------------------------------------------------


def list_mods(
    mods_root: Any,
    game_id: Any,
    game_root: Optional[Any] = None,
) -> Dict[str, Any]:
    """列出某个游戏的 Mod、冲突与 Profile 状态（读操作，不写文件）。"""
    root = _validate_mods_root(mods_root)
    gid = _validate_game_id(game_id)
    game_dir = _game_dir(root, gid)
    manifests = _list_manifests(game_dir, gid)
    conflicts = _collect_conflicts(game_dir, gid, game_root, manifests=manifests)
    profiles_data = _load_profiles(game_dir)

    items: List[Dict[str, Any]] = []
    for manifest in _ordered_mods(manifests):
        mod_id = manifest["id"]
        size_bytes = sum(int(entry["size_bytes"]) for entry in manifest["files"])
        involved = {
            str(item.get("path") or "")
            for item in conflicts
            if mod_id in (item.get("mods") or []) or item.get("winner") == mod_id
        }
        involved.discard("")
        item = _public_mod(manifest)
        item.update(
            {
                "file_count": len(manifest["files"]),
                "size_bytes": size_bytes,
                "conflicts": sorted(involved),
            }
        )
        items.append(item)

    return {
        "items": items,
        "conflicts": conflicts,
        "profiles": {
            name: {
                "mod_ids": list(profile["mod_ids"]),
                "updated_at": float(profile["updated_at"]),
            }
            for name, profile in profiles_data["profiles"].items()
        },
        "active_profile": profiles_data["active_profile"],
    }


# ---------------------------------------------------------------------------
# 启停 / 优先级
# ---------------------------------------------------------------------------


def set_enabled(
    mods_root: Any,
    game_id: Any,
    game_root: Any,
    mod_id: Any,
    enabled: bool,
) -> Dict[str, Any]:
    """启用或禁用一个 Mod，并重新同步部署。"""
    with _LOCK:
        root = _validate_mods_root(mods_root)
        gid = _validate_game_id(game_id)
        mid = _validate_mod_id(mod_id)
        game_dir = _game_dir(root, gid)
        manifest = _read_manifest(game_dir, gid, mid)
        if manifest is None:
            raise ValueError(f"Mod 不存在: {mid}")
        want_enabled = _normalize_bool(enabled)
        game_root_real = _require_game_root(game_root)

        if manifest["enabled"] != want_enabled:
            manifest["enabled"] = want_enabled
            _write_manifest(game_dir, manifest)

        sync = _sync_deployment(root, gid, game_root_real)
        conflicts = _collect_merged_conflicts(game_dir, gid, game_root_real, sync)
        if want_enabled:
            message = f"已启用 Mod「{manifest['name']}」，部署 {sync['deployed']} 个文件"
        else:
            message = (
                f"已禁用 Mod「{manifest['name']}」，"
                f"还原 {len(sync['restored_files'])} 个文件"
            )
        if conflicts:
            message += f"；{len(conflicts)} 个冲突待处理"
        if sync["warnings"]:
            message += f"；警告 {len(sync['warnings'])} 条"

        return {
            "mod": _public_mod(manifest),
            "conflicts": conflicts,
            "message": message,
        }


def set_priority(
    mods_root: Any,
    game_id: Any,
    game_root: Any,
    mod_id: Any,
    priority: int,
) -> Dict[str, Any]:
    """修改 Mod 优先级（数值越大越优先）并重新部署。"""
    with _LOCK:
        root = _validate_mods_root(mods_root)
        gid = _validate_game_id(game_id)
        mid = _validate_mod_id(mod_id)
        new_priority = _normalize_priority(priority)
        game_dir = _game_dir(root, gid)
        manifest = _read_manifest(game_dir, gid, mid)
        if manifest is None:
            raise ValueError(f"Mod 不存在: {mid}")
        game_root_real = _require_game_root(game_root)

        if manifest["priority"] != new_priority:
            manifest["priority"] = new_priority
            _write_manifest(game_dir, manifest)

        sync = _sync_deployment(root, gid, game_root_real)
        conflicts = _collect_merged_conflicts(game_dir, gid, game_root_real, sync)
        return {"mod": _public_mod(manifest), "conflicts": conflicts}


# ---------------------------------------------------------------------------
# 卸载 / 恢复原版
# ---------------------------------------------------------------------------


def uninstall_mod(
    mods_root: Any,
    game_id: Any,
    game_root: Any,
    mod_id: Any,
) -> Dict[str, Any]:
    """卸载 Mod：删除受管文件并把游戏目录还原到「移除该 Mod 之后」的状态。"""
    with _LOCK:
        root = _validate_mods_root(mods_root)
        gid = _validate_game_id(game_id)
        mid = _validate_mod_id(mod_id)
        game_dir = _game_dir(root, gid)
        manifest = _read_manifest(game_dir, gid, mid)
        if manifest is None:
            raise ValueError(f"Mod 不存在: {mid}")

        mod_path = _mod_dir(game_dir, mid)
        game_root_real = ""
        if manifest["enabled"] or _load_state(game_dir)["files"]:
            game_root_real = _require_game_root(game_root)

        if os.path.islink(mod_path):
            try:
                os.unlink(mod_path)
            except OSError as exc:
                raise ValueError(f"删除 Mod 目录失败: {exc}") from exc
        elif os.path.isdir(mod_path):
            try:
                shutil.rmtree(mod_path)
            except OSError as exc:
                raise ValueError(f"删除 Mod 目录失败: {exc}") from exc

        restored: List[str] = []
        conflicts: List[Dict[str, Any]] = []
        warnings: List[str] = []
        if game_root_real:
            sync = _sync_deployment(root, gid, game_root_real)
            restored = sync["restored_files"]
            conflicts = _collect_merged_conflicts(game_dir, gid, game_root_real, sync)
            warnings = sync["warnings"]

        message = f"已卸载 Mod「{manifest['name']}」，还原 {len(restored)} 个文件"
        if conflicts:
            message += f"；{len(conflicts)} 个冲突待处理"
        if warnings:
            message += f"；警告 {len(warnings)} 条"
        return {"removed": True, "restored_files": restored, "message": message}


def restore_vanilla(
    mods_root: Any,
    game_id: Any,
    game_root: Any,
) -> Dict[str, Any]:
    """禁用全部 Mod 并恢复原版文件（备份过一次的文件从 originals 还原）。"""
    with _LOCK:
        root = _validate_mods_root(mods_root)
        gid = _validate_game_id(game_id)
        game_dir = _game_dir(root, gid)
        manifests = _list_manifests(game_dir, gid)
        state = _load_state(game_dir)
        enabled_mods = [manifest for manifest in manifests if manifest["enabled"]]
        if not manifests and not state["files"]:
            return {
                "disabled": [],
                "restored_files": [],
                "message": "没有可恢复的 Mod",
            }
        if not enabled_mods and not state["files"]:
            return {
                "disabled": [],
                "restored_files": [],
                "message": "没有已启用的 Mod",
            }

        game_root_real = _require_game_root(game_root)
        disabled: List[str] = []
        for manifest in _ordered_mods(enabled_mods):
            manifest["enabled"] = False
            _write_manifest(game_dir, manifest)
            disabled.append(manifest["id"])

        sync = _sync_deployment(root, gid, game_root_real)
        conflicts = _collect_merged_conflicts(game_dir, gid, game_root_real, sync)
        message = (
            f"已禁用 {len(disabled)} 个 Mod，"
            f"还原 {len(sync['restored_files'])} 个文件"
        )
        if conflicts:
            message += f"；{len(conflicts)} 个冲突待处理"
        if sync["warnings"]:
            message += f"；警告 {len(sync['warnings'])} 条"
        return {
            "disabled": disabled,
            "restored_files": sync["restored_files"],
            "message": message,
        }


# ---------------------------------------------------------------------------
# Profiles
# ---------------------------------------------------------------------------


def list_profiles(mods_root: Any, game_id: Any) -> Dict[str, Any]:
    """返回 ``{version, active_profile, profiles}``。"""
    root = _validate_mods_root(mods_root)
    gid = _validate_game_id(game_id)
    game_dir = _game_dir(root, gid)
    data = _load_profiles(game_dir)
    return {
        "version": PROFILES_VERSION,
        "active_profile": data["active_profile"],
        "profiles": {
            name: {
                "mod_ids": list(profile["mod_ids"]),
                "updated_at": float(profile["updated_at"]),
            }
            for name, profile in data["profiles"].items()
        },
    }


def create_profile(mods_root: Any, game_id: Any, name: Any) -> Dict[str, Any]:
    """把「当前 enabled 的 Mod 集合」保存为同名 Profile（已存在则覆盖更新）。"""
    with _LOCK:
        root = _validate_mods_root(mods_root)
        gid = _validate_game_id(game_id)
        profile_name = _validate_profile_name(name)
        game_dir = _game_dir(root, gid)
        data = _load_profiles(game_dir)
        manifests = _list_manifests(game_dir, gid)
        mod_ids = [manifest["id"] for manifest in _ordered_mods(manifests) if manifest["enabled"]]
        replaced = profile_name in data["profiles"]
        updated_at = time.time()
        data["profiles"][profile_name] = {
            "mod_ids": mod_ids,
            "updated_at": updated_at,
        }
        _ensure_dir(game_dir)
        _save_profiles(game_dir, data)
        return {
            "name": profile_name,
            "mod_ids": list(mod_ids),
            "updated_at": updated_at,
            "replaced": replaced,
        }


def apply_profile(mods_root: Any, game_id: Any, game_root: Any, name: Any) -> Dict[str, Any]:
    """应用 Profile：按保存的 mod_ids 重设 enabled 集合，并重新部署。"""
    with _LOCK:
        root = _validate_mods_root(mods_root)
        gid = _validate_game_id(game_id)
        profile_name = _validate_profile_name(name)
        game_dir = _game_dir(root, gid)
        data = _load_profiles(game_dir)
        profile = data["profiles"].get(profile_name)
        if profile is None:
            raise ValueError(f"Profile 不存在: {profile_name}")

        game_root_real = _require_game_root(game_root)
        manifests = _list_manifests(game_dir, gid)
        wanted = set(profile["mod_ids"])
        existing = {manifest["id"] for manifest in manifests}
        missing = [mod_id for mod_id in profile["mod_ids"] if mod_id not in existing]

        enabled_ids: List[str] = []
        for manifest in _ordered_mods(manifests):
            should_enable = manifest["id"] in wanted
            if manifest["enabled"] != should_enable:
                manifest["enabled"] = should_enable
                _write_manifest(game_dir, manifest)
            if should_enable:
                enabled_ids.append(manifest["id"])

        data["active_profile"] = profile_name
        _save_profiles(game_dir, data)
        sync = _sync_deployment(root, gid, game_root_real)
        conflicts = _collect_merged_conflicts(game_dir, gid, game_root_real, sync)

        message = f"已应用 Profile「{profile_name}」，启用 {len(enabled_ids)} 个 Mod"
        if missing:
            message += f"；{len(missing)} 个 Mod 已不存在"
        if conflicts:
            message += f"；{len(conflicts)} 个冲突待处理"
        if sync["warnings"]:
            message += f"；警告 {len(sync['warnings'])} 条"
        return {
            "name": profile_name,
            "profile": {
                "mod_ids": list(profile["mod_ids"]),
                "updated_at": float(profile["updated_at"]),
            },
            "enabled": enabled_ids,
            "missing": missing,
            "active_profile": profile_name,
            "conflicts": conflicts,
            "restored_files": sync["restored_files"],
            "message": message,
        }


def delete_profile(mods_root: Any, game_id: Any, name: Any) -> Dict[str, Any]:
    """删除 Profile；若删除的是当前 active Profile，同时清空 active 标记。"""
    with _LOCK:
        root = _validate_mods_root(mods_root)
        gid = _validate_game_id(game_id)
        profile_name = _validate_profile_name(name)
        game_dir = _game_dir(root, gid)
        data = _load_profiles(game_dir)
        if profile_name not in data["profiles"]:
            return {
                "deleted": False,
                "name": profile_name,
                "message": f"Profile 不存在: {profile_name}",
            }
        del data["profiles"][profile_name]
        if data["active_profile"] == profile_name:
            data["active_profile"] = None
        _save_profiles(game_dir, data)
        return {
            "deleted": True,
            "name": profile_name,
            "message": f"已删除 Profile「{profile_name}」",
        }
